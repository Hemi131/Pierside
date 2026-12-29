"""Stopped containers and images: their files and a debug shell, through a snapshot (idea 16).

A stopped container has no processes, so the debug helper (debughelper.py), which joins a running
container's PID namespace, can't reach it. Docker's archive API sees a stopped container exactly (its
tmpfs and own mounts are gone), but it can't delete, and to list a folder it sends that folder's whole
tree. So Pierside reads from a **snapshot**: `docker commit` of the stopped container, and a throwaway
container from that image that runs only Pierside's busybox (no network). The fsbrowse / fswrite
scripts run in it unchanged (`[BUSYBOX, "sh", "-c", …]`, PATH leading nowhere, so only applets run).

The one safety rule: a snapshot belongs to a **stopped generation** of the container: the State's
StartedAt, FinishedAt and Status from the inspect taken before the commit. It counts only while a
fresh inspect shows the container still stopped with the same values. Starting the container, even
if it stops again, changes StartedAt.
- The commit is taken with pause=false (a container started meanwhile is never frozen) and kept only
  when the inspect after it shows the same generation (`take`).
- Everything written into the real container (the Files tab, a shell's changes written back) is
  checked against the generation right before each archive PUT and again after the last one, under a
  lock per container (`_lock`). When the container started in between, Pierside stops and says what
  was written, and which of it may now be hidden under a tmpfs of the running container.

Files tab (`files_call`, `files_write`): one Files snapshot per container (`_files`), reused while the
generation holds, taken again when it doesn't; removed after HELPER_IDLE_S. It mounts the container's
volumes and binds as the container did (writes there are real), so a change is made in the snapshot
first, with the existing fswrite scripts (owners, modes, partial uploads), then copied as one entry into
the container with the archive API (`_copy_entry`). Delete and recursive chmod can't be done that way.

Shell (`open_shell`, `open_image_shell`): a snapshot of its own per session, its rootfs writable, the
container's volumes and binds read-only (nothing reaches real data), no network. Its changes
(`changes`: Docker's diff of the throwaway against the commit) can be written back (`apply`): each path
is first compared with a **pristine** container from the same commit (created, never started), so a
path that changed in the container since the snapshot (docker cp, the Files tab) is a conflict and
not written. Deletions can't be written through the archive API. A session that ends with changes is
kept for PENDING_S, so they can still be reviewed, or taken up again by a new session (`resume`).

Containers get `helper_labels` (removed with the other helpers on an engine switch and at startup);
the commits carry the image label `com.pierside.helper=snapshot` + owner (hidden in the Images list,
swept by `stale_images` / `sweep_images`). The image keeps the original's labels (a commit merges
labels); the throwaways override Compose's and Swarm's with "" so neither takes them as its own.
"""

import asyncio
import base64
import io
import json
import logging
import posixpath
import secrets
import tarfile
import time
from dataclasses import dataclass, field
from typing import NamedTuple

import aiodocker

from app.services import debughelper, helper
from app.services.docker_client import STREAM_TIMEOUT, get_docker
from app.services.helper import HELPER_IDLE_S, HELPER_LABEL, OWNER_LABEL, busy, helper_labels, install_id, lease

log = logging.getLogger("pierside.snapshot")

TOOLS = "/.pierside"  # an anonymous volume in each throwaway: Pierside's busybox and the shell's history
BUSYBOX = f"{TOOLS}/busybox"
NO_PATH = debughelper.NO_PATH
SNAPSHOT_LABEL = "snapshot"  # the commit's HELPER_LABEL value
STOPPED = ("exited", "created")
LARGE_BYTES = 1024**3  # above this the UI asks before a snapshot (the commit copies the container's changes)
PENDING_S = 600  # a shell snapshot with changes is kept this long after its session ended
FILES_SLEEP_S = 24 * 3600  # the backstop: the reaper removes it when idle, a new start of the backend otherwise
SHELL_SLEEP_S = 7 * 86400
_HIDDEN_LABELS = ("com.docker.compose.", "com.docker.swarm.", "com.docker.stack.")
# Read and change any file in the snapshot as root does (owners, modes); nothing else.
_FILES_CAPS = ["CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "FSETID"]
CANNOT = ["delete", "chmodRecursive"]  # what the Files tab can't do in a stopped container


class SnapshotError(Exception):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class Generation(NamedTuple):
    started_at: str
    finished_at: str
    status: str


def generation(info: dict) -> Generation:
    state = info.get("State") or {}
    return Generation(str(state.get("StartedAt") or ""), str(state.get("FinishedAt") or ""), str(state.get("Status") or ""))


def refusal(info: dict) -> str | None:
    """Why this container can't be snapshotted now (from its inspect), or None."""
    state = info.get("State") or {}
    if state.get("Paused"):
        return "The container is paused."
    if state.get("Running") or state.get("Restarting"):
        return "The container is running."
    if state.get("Status") not in STOPPED:
        return f"The container is {state.get('Status') or 'in an unknown state'}."
    if HELPER_LABEL in ((info.get("Config") or {}).get("Labels") or {}):
        return "This is one of Pierside's own helper containers."
    return None


def tmpfs_point(info: dict, path: str) -> str | None:
    """The tmpfs (--tmpfs, --mount type=tmpfs) that `path` is on in this container, if any. While it is
    stopped, the archive API and the snapshot see the folder that tmpfs hides when it runs."""
    host = info.get("HostConfig") or {}
    points = set((host.get("Tmpfs") or {}).keys())
    points |= {m.get("Target") for m in host.get("Mounts") or [] if m.get("Type") == "tmpfs"}
    points |= {m.get("Destination") for m in info.get("Mounts") or [] if m.get("Type") == "tmpfs"}
    for point in sorted((p.rstrip("/") or "/" for p in points if isinstance(p, str) and p), key=len, reverse=True):
        if path == point or path.startswith(point.rstrip("/") + "/"):
            return point
    return None


def mount_point(info: dict, path: str) -> str | None:
    """The volume or bind mount that `path` is on in this container, if any."""
    points = [m.get("Destination") for m in info.get("Mounts") or [] if m.get("Type") in ("volume", "bind")]
    for point in sorted((p.rstrip("/") or "/" for p in points if isinstance(p, str) and p), key=len, reverse=True):
        if path == point or path.startswith(point.rstrip("/") + "/"):
            return point
    return None


def _message(e: aiodocker.DockerError) -> str:
    return (e.message.get("message") if isinstance(e.message, dict) else str(e.message)) or f"error {e.status}"


async def inspect(docker: aiodocker.Docker, cid: str, size: bool = False) -> dict:
    try:
        return await docker._query_json(f"containers/{cid}/json", params={"size": "1"} if size else None)
    except aiodocker.DockerError as e:
        if e.status == 404:
            raise SnapshotError("No such container", 404) from e
        raise


# ---- taking a snapshot ------------------------------------------------------------------------------


@dataclass
class Snap:
    """A commit of a stopped container (or, for an image shell, the image itself: `commit` False)."""

    docker: aiodocker.Docker
    image: str
    info: dict  # the container's inspect before the commit (an image's: {"Config": …})
    gen: Generation | None
    commit: bool = True

    @property
    def cid(self) -> str:
        return self.info.get("Id") or ""


_after_inspect = None  # tests: awaited between the first inspect and the commit


async def take(docker: aiodocker.Docker, cid: str) -> Snap:
    """Commit the stopped container `cid`. Refused (SnapshotError 409) when it isn't stopped, and when it
    started while the commit was taken: then the commit is deleted and nothing is kept."""
    info = await inspect(docker, cid)
    if why := refusal(info):
        raise SnapshotError(f"{why} A snapshot is taken only of a stopped container.")
    gen = generation(info)
    if _after_inspect is not None:
        await _after_inspect()
    labels = [f"LABEL {HELPER_LABEL}={SNAPSHOT_LABEL}", f"LABEL {OWNER_LABEL}={install_id()}", f"LABEL {helper.RUN_LABEL}={helper._run}", f"LABEL {HELPER_LABEL}.snapshot={info['Id']}"]
    image = (await docker._query_json("commit", method="POST", params={"container": info["Id"], "pause": "false", "changes": "\n".join(labels)}, data={}))["Id"]
    try:
        after = await inspect(docker, info["Id"])
    except BaseException:
        await _remove_image(docker, image)
        raise
    if refusal(after) or generation(after) != gen:
        await _remove_image(docker, image)
        raise SnapshotError("The container started while Pierside took its snapshot, so nothing was kept. Try again once it has stopped.")
    return Snap(docker, image, info, gen)


async def current(snap: Snap) -> dict:
    """The container's inspect now; SnapshotError when it isn't in the snapshot's generation any more."""
    info = await inspect(snap.docker, snap.cid)
    if refusal(info) or generation(info) != snap.gen:
        raise SnapshotError("The container has run since this snapshot was taken, so its files may have changed. Take a new snapshot.")
    return info


def _mounts(info: dict, read_only: bool) -> list[dict]:
    """The container's volumes and binds for a throwaway: as the container had them, or all read-only.
    No tmpfs (empty once stopped) and nothing else (image mounts, named pipes)."""
    mounts = []
    for m in info.get("Mounts") or []:
        ro = read_only or not m.get("RW", True)
        if m.get("Type") == "volume" and m.get("Name"):
            mounts.append({"Type": "volume", "Source": m["Name"], "Target": m["Destination"], "ReadOnly": ro})
        elif m.get("Type") == "bind" and m.get("Source"):
            mounts.append({"Type": "bind", "Source": m["Source"], "Target": m["Destination"], "ReadOnly": ro})
    return mounts


def _tools_tar(arch: str) -> bytes:
    buf = io.BytesIO()
    data = debughelper.busybox_binary(arch)
    with tarfile.open(fileobj=buf, mode="w") as tar:
        entry = tarfile.TarInfo("busybox")
        entry.size, entry.mode = len(data), 0o755
        tar.addfile(entry, io.BytesIO(data))
    return buf.getvalue()


async def _run(docker: aiodocker.Docker, image: str, *, shell: bool, mounts: list[dict], extra_labels: dict, dropped: list[str] | None = None) -> str:
    """Start a throwaway container from `image` that runs only Pierside's busybox. `dropped` gets the places
    of the binds it had to leave out."""
    tar = _tools_tar(await debughelper.engine_arch(docker))
    image_labels = ((await docker._query_json(f"images/{image}/json")).get("Config") or {}).get("Labels") or {}
    labels = {k: "" for k in image_labels if k.startswith(_HIDDEN_LABELS)}
    labels.update(helper_labels(**extra_labels))
    host: dict = {"AutoRemove": True, "NetworkMode": "none", "Mounts": mounts}
    if not shell:
        host["CapDrop"] = ["ALL"]
        host["CapAdd"] = _FILES_CAPS
        host["SecurityOpt"] = ["no-new-privileges"]
    config = {
        "Image": image,
        "Entrypoint": [BUSYBOX],
        "Cmd": ["sleep", str(SHELL_SLEEP_S if shell else FILES_SLEEP_S)],  # AutoRemove + this: gone even if the backend dies
        "User": "0",
        "WorkingDir": "/",
        "Healthcheck": {"Test": ["NONE"]},
        "Labels": labels,
        "NetworkDisabled": True,
        "Volumes": {TOOLS: {}},
        "HostConfig": host,
    }
    name = f"pierside-snapshot-{secrets.token_hex(4)}"
    while True:
        try:
            sid = (await docker._query_json("containers/create", method="POST", data=config, params={"name": name}))["Id"]
            break
        except aiodocker.DockerError as e:
            # A bind whose folder is gone from the host (the container itself couldn't start either): without it.
            text = _message(e)
            gone = [m for m in host["Mounts"] if m["Type"] == "bind" and m["Source"] in text]
            if "bind source path does not exist" not in text or not gone:
                raise
            host["Mounts"] = [m for m in host["Mounts"] if m not in gone]
            if dropped is not None:
                dropped += [m["Target"] for m in gone]
    try:
        async with docker._query(f"containers/{sid}/archive", method="PUT", params={"path": TOOLS}, data=tar, headers={"Content-Type": "application/x-tar"}):
            pass
        await docker._query_json(f"containers/{sid}/start", method="POST")
    except BaseException:
        await _remove_container(docker, sid)
        raise
    return sid


async def run_in(docker: aiodocker.Docker, sid: str, cmd: list[str], stdin=None, env: list[str] | None = None):
    """`cmd` in a throwaway as root, as busybox's applet (`["sh", "-c", …]`, `["stat", …]`)."""
    from app.services.fsbrowse import exec_with

    return await exec_with(docker, sid, [BUSYBOX, *cmd], user="0", stdin=stdin, env=[NO_PATH, *(env or [])])


async def _remove_container(docker: aiodocker.Docker, cid: str | None) -> None:
    if cid:
        await helper.discard(docker, cid, [_container(cid)])


def _container(cid: str) -> helper.Step:
    return f"containers/{cid}", {"force": "true", "v": "true"}  # with its anonymous volume (TOOLS)


async def _remove_image(docker: aiodocker.Docker, image: str) -> None:
    """Delete a commit of ours (never forced: one still in use stays, and goes with the next sweep)."""
    await helper.discard(docker, image, [(f"images/{image}", {})])


async def discard(snap: Snap, *containers: str | None) -> None:
    """The throwaways, then the commit they are made from; tried again later when the engine can't be reached."""
    steps = [_container(cid) for cid in containers if cid]
    if snap.commit:
        steps.append((f"images/{snap.image}", {}))
    if steps:
        await helper.discard(snap.docker, snap.image, steps)


# ---- archive API: stat, and one entry from a throwaway into the container -----------------------------

_DIR, _LINK = 1 << 31, 1 << 27


async def head(docker: aiodocker.Docker, cid: str, path: str) -> dict | None:
    """The archive API's lstat of `path` (name, size, mode as Go's FileMode, mtime, linkTarget); None if missing."""
    try:
        async with docker._query(f"containers/{cid}/archive", method="HEAD", params={"path": path}) as resp:
            header = resp.headers.get("X-Docker-Container-Path-Stat")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise
    except ValueError:  # a HEAD answer has no body: aiodocker fails to parse a 404's missing message
        return None
    return json.loads(base64.b64decode(header)) if header else None


def same(a: dict | None, b: dict | None) -> bool:
    """Whether two stats describe the same entry (mtime to the second: a layer may keep no more)."""
    if a is None or b is None:
        return a is b
    return (a.get("size"), a.get("mode"), a.get("linkTarget") or "", str(a.get("mtime") or "")[:19]) == (
        b.get("size"),
        b.get("mode"),
        b.get("linkTarget") or "",
        str(b.get("mtime") or "")[:19],
    )


def _unix_perm(go_mode: int) -> int:
    perm = go_mode & 0o777
    for go, bit in ((1 << 23, 0o4000), (1 << 22, 0o2000), (1 << 20, 0o1000)):
        if go_mode & go:
            perm |= bit
    return perm


async def _copy_entry(docker: aiodocker.Docker, src: str, dst: str, path: str) -> None:
    """Put entry `path` of throwaway `src` (running) into container `dst` at the same place, owners kept.
    A file or link goes whole (the archive API's GET of it is that one entry); a folder goes as its
    entry alone (its mode, owner and time), never its contents."""
    parent = posixpath.dirname(path) or "/"
    stat = await head(docker, src, path)
    if stat is None:
        raise SnapshotError(f"{path} isn't in the snapshot any more", 404)
    if stat["mode"] & _DIR:
        code, out, err = await run_in(docker, src, ["stat", "-c", "%u %g %Y", "--", path])
        parts = out.split()
        if code not in (0, None) or len(parts) != 3:
            raise SnapshotError(f"Couldn't look at {path}: {err.decode('utf-8', 'replace').strip() or 'no answer'}", 502)
        entry = tarfile.TarInfo(posixpath.basename(path))
        entry.type, entry.mode = tarfile.DIRTYPE, _unix_perm(stat["mode"])
        entry.uid, entry.gid, entry.mtime = int(parts[0]), int(parts[1]), int(parts[2])
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
            tar.addfile(entry)
        data = buf.getvalue()
        async with docker._query(f"containers/{dst}/archive", method="PUT", params={"path": parent}, data=data, headers={"Content-Type": "application/x-tar"}) as resp:
            await resp.read()
        return
    async with docker._query(f"containers/{src}/archive", params={"path": path}, timeout=STREAM_TIMEOUT) as got:

        async def chunks():
            async for chunk in got.content.iter_chunked(256 * 1024):
                yield chunk

        async with docker._query(
            f"containers/{dst}/archive", method="PUT", params={"path": parent}, data=chunks(), headers={"Content-Type": "application/x-tar"}, timeout=STREAM_TIMEOUT
        ) as resp:
            await resp.read()


_locks: dict[str, asyncio.Lock] = {}


def _lock(full: str) -> asyncio.Lock:
    """One writer at a time per container (the Files tab and a shell's write-back)."""
    return _locks.setdefault(full, asyncio.Lock())


async def _write_through(snap: Snap, src: str, path: str) -> dict:
    """Copy `path` from throwaway `src` into the container, checking the generation before and after.
    Raises SnapshotError when the container isn't stopped in that generation (nothing written), or when
    it started during the write (the message says so)."""
    info = await current(snap)
    if point := tmpfs_point(info, path):
        raise SnapshotError(f"{path} is on a tmpfs ({point}) in this container: anything written there is hidden while it runs.")
    await _copy_entry(snap.docker, src, snap.cid, path)
    try:
        await current(snap)
    except SnapshotError as e:
        raise SnapshotError(f"The container started while Pierside wrote {path}; check that it arrived.") from e
    return info


# ---- the Files tab ----------------------------------------------------------------------------------


@dataclass
class _Files:
    snap: Snap
    sid: str
    last: float
    dropped: list[str]  # binds whose folder is gone from the host: not in the snapshot


_routed: dict[str, str] = {}  # id as the UI sends it -> full id
_files: dict[str, _Files] = {}
_files_locks: dict[str, asyncio.Lock] = {}
_reaper: asyncio.Task | None = None


def routed(cid: str) -> bool:
    return cid in _routed


def unroute(cid: str) -> None:
    """The container runs again: the Files tab reaches it directly (its snapshot goes with the reaper)."""
    full = _routed.pop(cid, None)
    if full:
        _routed.pop(full, None)


async def _files_entry(cid: str, info: dict | None = None) -> _Files:
    """The Files snapshot of stopped container `cid` in its current generation (taken now if needed)."""
    docker = get_docker()
    info = info or await inspect(docker, cid)
    full = info["Id"]
    async with _files_locks.setdefault(full, asyncio.Lock()):
        if why := refusal(info):
            raise SnapshotError(why)
        entry = _files.get(full)
        if entry and entry.snap.gen == generation(info) and entry.snap.docker is docker:
            entry.last = time.monotonic()
            return entry
        if entry:
            _files.pop(full, None)
            await discard(entry.snap, entry.sid)
        snap = await take(docker, full)
        dropped: list[str] = []
        try:
            sid = await _run(docker, snap.image, shell=False, mounts=_mounts(snap.info, read_only=False), extra_labels={f"{HELPER_LABEL}.snapshot": full}, dropped=dropped)
        except BaseException:
            await discard(snap)
            raise
        entry = _files[full] = _Files(snap, sid, time.monotonic(), dropped)
        _routed[cid] = _routed[full] = full
        _start_reaper()  # only now: it ends when there is nothing to look after
        return entry


async def files_call(cid: str, call, info: dict | None = None):
    """A Files read on stopped container `cid`, through its snapshot (fsbrowse routes there by `routed`)."""
    await _files_entry(cid, info)
    return await call()


async def files_write(cid: str, change, path: str, info: dict | None = None):
    """A Files change on stopped container `cid`: made in the snapshot by `change` (fswrite, routed there),
    then copied into the container (`path`: the entry changed). Under the container's lock,
    with the generation checked before the change and around the copy. A path on one of its volumes or
    binds is changed by the snapshot itself (they are mounted as the container has them); one on a bind
    that couldn't be mounted is refused, or the change would go with the snapshot."""
    entry = await _files_entry(cid, info)
    snap = entry.snap
    path = posixpath.normpath("/" + path.lstrip("/"))
    point = mount_point(snap.info, path)
    if point and point in {p.rstrip("/") or "/" for p in entry.dropped}:
        raise SnapshotError(f"{point} is a folder of the engine's computer that isn't there any more, so nothing can be written to it. The container can't start without it either.")
    async with _lock(snap.cid):
        info = await current(snap)
        try:
            result = await change()
        except BaseException:
            await _drop_files(snap.cid)  # it may have changed the snapshot halfway
            raise
        if mount_point(info, path):
            return result
        try:
            await _write_through(snap, entry.sid, path)
        except BaseException:
            await _drop_files(snap.cid)  # the snapshot now differs from the container
            raise
        entry.last = time.monotonic()
        return result


async def _drop_files(full: str) -> None:
    entry = _files.pop(full, None)
    if entry:
        await discard(entry.snap, entry.sid)


def files_sid(cid: str) -> str | None:
    entry = _files.get(_routed.get(cid, ""))
    return entry.sid if entry else None


async def run_files(cid: str, cmd: list[str], stdin=None):
    """fsbrowse._exec for a routed container: in its Files snapshot, as root."""
    full = _routed[cid]
    entry = _files.get(full) or await _files_entry(full)
    try:
        async with lease(entry.sid):
            return await run_in(entry.snap.docker, entry.sid, cmd, stdin)
    finally:
        entry.last = time.monotonic()


async def files_owner(cid: str) -> tuple[int, int] | None:
    """Who new files belong to: the container's own user (Config.User), as its /etc/passwd and /etc/group
    in the snapshot name them; root when it has none."""
    entry = _files.get(_routed.get(cid, ""))
    if entry is None:
        return None
    user = str((entry.snap.info.get("Config") or {}).get("User") or "")
    if not user:
        return 0, 0
    name, _, group = user.partition(":")
    script = (
        'U="$1"; G="$2"; case "$U" in *[!0-9]*) u=$(id -u "$U") || exit 1;; *) u="$U";; esac; '
        'if [ -z "$G" ]; then g=$(id -g "$U" 2>/dev/null || echo 0); '
        'else case "$G" in *[!0-9]*) g=$(awk -F: -v n="$G" \'$1==n{print $3; exit}\' /etc/group); [ -n "$g" ] || exit 1;; *) g="$G";; esac; fi; '
        'echo "$u $g"'
    )
    _code, out, _err = await run_in(entry.snap.docker, entry.sid, ["sh", "-c", script, "sh", name, group])
    try:
        uid, gid = (int(x) for x in out.split())
    except ValueError:
        return None
    return uid, gid


def _start_reaper() -> None:
    global _reaper
    if _reaper is None or _reaper.done():
        _reaper = asyncio.create_task(_reap_loop(), name="snapshot-reaper")


async def _reap_loop() -> None:
    while _files or _shells:
        await asyncio.sleep(10)
        now = time.monotonic()
        for full, entry in list(_files.items()):
            if busy(entry.sid) or _lock(full).locked():
                entry.last = now
            elif now - entry.last > HELPER_IDLE_S:
                _files.pop(full, None)
                for k in [k for k, v in _routed.items() if v == full]:
                    _routed.pop(k, None)
                await discard(entry.snap, entry.sid)
        for shell in list(_shells.values()):
            if shell.closed_at is not None and now - shell.closed_at > PENDING_S:
                await close(shell.id)


# ---- the shell --------------------------------------------------------------------------------------


@dataclass
class Shell:
    id: str
    snap: Snap
    sid: str
    pristine: str | None = None
    applied: dict = field(default_factory=dict)  # path -> the container's stat after Pierside wrote it
    applied_src: dict = field(default_factory=dict)  # path -> the snapshot's stat then (changed again since?)
    closed_at: float | None = None
    attached: bool = True  # a shell's socket is using it (only one at a time)

    def describe(self) -> dict:
        return {
            "id": self.id,
            "container": self.snap.cid if self.snap.commit else None,
            "open": self.attached,
            "generation": list(self.snap.gen) if self.snap.gen else None,
        }


_shells: dict[str, Shell] = {}


async def open_shell(docker: aiodocker.Docker, cid: str) -> Shell:
    """A snapshot shell of stopped container `cid`: its own commit and throwaway."""
    snap = await take(docker, cid)
    try:
        sid = await _run(docker, snap.image, shell=True, mounts=_mounts(snap.info, read_only=True), extra_labels={f"{HELPER_LABEL}.snapshot": snap.cid})
    except BaseException:
        await discard(snap)
        raise
    key = secrets.token_hex(8)
    shell = _shells[key] = Shell(key, snap, sid)
    _start_reaper()
    return shell


async def open_image_shell(docker: aiodocker.Docker, image: str) -> Shell:
    """A debug shell in a throwaway from `image` (no commit, nothing to write back)."""
    try:
        img = await docker._query_json(f"images/{image}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            raise SnapshotError("No such image", 404) from e
        raise
    snap = Snap(docker, img["Id"], {"Config": img.get("Config") or {}}, None, commit=False)
    sid = await _run(docker, img["Id"], shell=True, mounts=[], extra_labels={f"{HELPER_LABEL}.snapshot": "image"})
    key = secrets.token_hex(8)
    shell = _shells[key] = Shell(key, snap, sid)
    _start_reaper()
    return shell


def get(sid: str, full: str) -> Shell:
    """Shell snapshot `sid` of container `full` (its full id)."""
    shell = _shells.get(sid)
    if shell is None or not shell.snap.commit or shell.snap.cid != full:
        raise SnapshotError("This snapshot has gone (it is kept for 10 minutes after its shell ended).", 404)
    return shell


async def resume(sid: str, full: str) -> Shell | None:
    """The kept snapshot `sid` of container `full`, for a new shell session; None when it has gone
    (removed at its session's end because it had no changes, or after PENDING_S). A session whose socket
    is still ending (a reconnect right after) is waited for a moment."""
    for _ in range(30):
        shell = _shells.get(sid)
        if shell is None or not shell.snap.commit or shell.snap.cid != full:
            return None
        if not shell.attached:
            break
        await asyncio.sleep(0.1)
    if shell.attached:
        raise SnapshotError("This snapshot shell is open in another window.", 409)
    shell.attached, shell.closed_at = True, None
    return shell


def of_container(full: str) -> list[Shell]:
    return [s for s in _shells.values() if s.snap.commit and s.snap.cid == full]


async def session_ended(shell: Shell) -> None:
    """Its shell's socket closed: keep it for PENDING_S if it has changes to write back, else remove it."""
    shell.attached = False
    if shell.snap.commit:
        try:
            if any(not c["applied"] for c in await changes(shell)):
                if not shell.attached:  # else a new session took it up meanwhile
                    shell.closed_at = time.monotonic()
                    _start_reaper()
                return
        except Exception as e:  # the engine went away (or the snapshot was discarded): nothing to keep
            log.debug("can't list a snapshot's changes: %s", e)
    if not shell.attached:
        await close(shell.id)


async def close(sid: str) -> None:
    shell = _shells.pop(sid, None)
    if shell:
        await discard(shell.snap, shell.sid, shell.pristine)


async def unwritten(seconds: float = 3) -> list[dict]:
    """The snapshot shells, open or kept, with changes nobody wrote back: what an engine switch would delete.
    `files` None: the engine didn't say in time."""

    async def one(shell: Shell) -> dict:
        try:
            async with asyncio.timeout(seconds):
                files = sum(not c["applied"] for c in await changes(shell))
        except aiodocker.DockerError as e:
            files = 0 if e.status == 404 else None
        except Exception:
            files = None
        return {"kind": "snapshot", "name": (shell.snap.info.get("Name") or shell.snap.cid[:12]).lstrip("/"), "files": files}

    return [x for x in await asyncio.gather(*(one(s) for s in _shells.values() if s.snap.commit)) if x["files"] != 0]


_KINDS = {0: "modified", 1: "added", 2: "deleted"}


async def changes(shell: Shell) -> list[dict]:
    """What changed in the shell's throwaway since the commit (Docker's diff), without Pierside's tools
    folder, and without a folder listed only because something inside it changed."""
    if not shell.snap.commit:
        return []
    found = await shell.snap.docker._query_json(f"containers/{shell.sid}/changes") or []
    items = [(c["Path"], _KINDS.get(c.get("Kind"), "modified")) for c in found if c["Path"] != TOOLS and not c["Path"].startswith(TOOLS + "/")]
    paths = {p for p, _ in items}
    out = []
    for path, kind in sorted(items):
        if kind == "modified" and any(p.startswith(path.rstrip("/") + "/") for p in paths):
            continue  # its contents changed: those are listed themselves
        applied = False
        if path in shell.applied_src:
            applied = same(await head(shell.snap.docker, shell.sid, path), shell.applied_src[path])
        out.append({"path": path, "kind": kind, "applied": applied, "tmpfs": tmpfs_point(shell.snap.info, path)})
    return out


async def _pristine(shell: Shell) -> str:
    """A container from the commit, never started: the container's files as they were at the snapshot."""
    if shell.pristine is None:
        labels = helper_labels(**{f"{HELPER_LABEL}.snapshot": shell.snap.cid})
        config = {"Image": shell.snap.image, "Entrypoint": [BUSYBOX], "Cmd": ["true"], "Labels": labels, "NetworkDisabled": True, "HostConfig": {"NetworkMode": "none"}}
        shell.pristine = (await shell.snap.docker._query_json("containers/create", method="POST", data=config, params={"name": f"pierside-snapshot-{secrets.token_hex(4)}"}))["Id"]
    return shell.pristine


async def apply(shell: Shell, paths: list[str]) -> dict:
    """Write the chosen changes of a snapshot shell into the stopped container (see the module's docstring).
    Refused as a whole when the container has run since the snapshot."""
    snap, docker = shell.snap, shell.snap.docker
    if not snap.commit:
        raise SnapshotError("An image's debug shell has no container to write into.")
    async with _lock(snap.cid):
        info = await current(snap)  # SnapshotError: it has run since
        listed = {c["path"]: c for c in await changes(shell)}
        wanted = {p for p in paths if p in listed}
        unknown = sorted(set(paths) - wanted)
        # A new folder comes before what is in it, also when only its contents were chosen.
        for p in list(wanted):
            parent = posixpath.dirname(p)
            while parent not in ("/", ""):
                if listed.get(parent, {}).get("kind") == "added":
                    wanted.add(parent)
                parent = posixpath.dirname(parent)
        result: dict = {"applied": [], "conflicts": [], "notApplied": [], "failed": [], "startedDuring": False, "hiddenByTmpfs": []}
        result["notApplied"] += [{"path": p, "reason": "It isn't among this snapshot's changes."} for p in unknown]
        pristine = await _pristine(shell)
        for path in sorted(wanted, key=lambda p: (p.count("/"), p)):
            change = listed[path]
            if change["kind"] == "deleted":
                result["notApplied"].append({"path": path, "reason": "Docker can't delete files in a stopped container. Start it and delete it there."})
                continue
            if point := tmpfs_point(info, path):
                result["notApplied"].append({"path": path, "reason": f"It is on a tmpfs ({point}): hidden while the container runs."})
                continue
            now = await head(docker, snap.cid, path)
            base = shell.applied[path] if path in shell.applied else await head(docker, pristine, path)
            if not same(now, base):
                result["conflicts"].append(path)
                continue
            try:
                await current(snap)
            except SnapshotError:
                result["startedDuring"] = True
                break
            try:
                await _copy_entry(docker, shell.sid, snap.cid, path)
            except (aiodocker.DockerError, SnapshotError) as e:
                result["failed"].append({"path": path, "reason": _message(e) if isinstance(e, aiodocker.DockerError) else str(e)})
                continue
            result["applied"].append(path)
            shell.applied[path] = await head(docker, snap.cid, path)
            shell.applied_src[path] = await head(docker, shell.sid, path)
            parent = posixpath.dirname(path)
            if parent and parent != "/":  # its time changed by this write: Pierside's doing, not a conflict
                shell.applied[parent] = await head(docker, snap.cid, parent)
        if not result["startedDuring"]:
            try:
                await current(snap)
            except SnapshotError:
                result["startedDuring"] = True
        if result["startedDuring"]:
            fresh = await inspect(docker, snap.cid)
            result["hiddenByTmpfs"] = [p for p in result["applied"] if tmpfs_point(fresh, p)]
        return result


# ---- clean-up ---------------------------------------------------------------------------------------


async def drop_all() -> None:
    """Before an engine switch and at shutdown: every snapshot on the engine left (best effort)."""
    for full in list(_files):
        await _drop_files(full)
    for sid in list(_shells):
        await close(sid)
    forget()


def forget() -> None:
    _routed.clear()
    _files.clear()
    _shells.clear()


async def stale_images(docker: aiodocker.Docker | None = None, before: bool = False) -> list[str]:
    """Commits of this install on the active engine (a previous run's, at startup). `before`: as in
    helper.stale_helpers."""
    docker = docker or get_docker()
    filters = json.dumps({"label": [f"{HELPER_LABEL}={SNAPSHOT_LABEL}", f"{OWNER_LABEL}={install_id()}"]})
    return [i["Id"] for i in await docker._query_json("images/json", params={"filters": filters}) or [] if not before or helper.from_before(i.get("Labels"))]


async def sweep_images(only: list[str] | None = None, docker: aiodocker.Docker | None = None) -> None:
    """Delete those commits (after their throwaways went with the helpers); one still in use stays."""
    docker = docker or get_docker()
    if only is None:
        try:
            only = await stale_images(docker)
        except Exception:
            return
    for image in only:
        await _remove_image(docker, image)


def lease_files(cid: str):
    """Keep the Files snapshot while a download streams from it."""
    sid = files_sid(cid)
    if sid is None:
        raise SnapshotError("Pierside's snapshot of this container has gone; try again")
    return lease(sid, "download")
