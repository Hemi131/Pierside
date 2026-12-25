"""The debug helper: reaching into a running container that has no shell (distroless, scratch).

A helper container (alpine) joins the target's PID namespace, so the target's main process is pid 1
there and `/proc/1/root` is the target's filesystem as the target sees it: its tmpfs and volumes
included, which Docker's archive API can't see. Our own static busybox (Debian's busybox-static, in the
image at BUSYBOX_DIR/<arch>) is copied into the helper and run as

    busybox chroot /proc/1/root sh -c '<script>'

Debian's build has the standalone shell and prefers its applets: after the chroot `sh`, `find`,
`stat`, `cat`… run from /proc/self/exe (the target's /proc is mounted, and its pid namespace is ours),
never from the container. So inside, `/` is the container: absolute links resolve in it, owner names
come from its /etc/passwd, `pwd -P` and /proc/self/fd checks work, and the scripts written for a
container with a shell (fsbrowse, fswrite, MCP's) run unchanged. PATH points at a folder that doesn't
exist, so a command that isn't an applet fails instead of running a program of the container as root.
Verified in dev/notes/api-compat.md "Containers without `sh`".

Reading /proc/1/root of a process of another user needs SYS_PTRACE; SELinux / AppArmor would keep one
container from reading another's /proc, so the helper runs without them (as MCP's _stop_exec helper).
Only a target with its own PID namespace: with `--pid host` (or another container's), pid 1 would be
the engine host's (or the other container's) init.

Who uses it: the Files tab (`route` + `run_files`, one helper per container, reused, removed after
HELPER_IDLE_S; fsbrowse._exec sends a routed container's commands here), the debug shell (ws/exec.py,
`create(shell=True)`, one per session) and MCP (its own client and labels).
"""

import asyncio
import io
import logging
import secrets
import tarfile
import time

import aiodocker

from app.services.docker_client import get_docker
from app.services.helper import HELPER_IDLE_S, HELPER_IMAGE, HELPER_LABEL, KEEP_CMD, busy, helper_labels, lease, renew

log = logging.getLogger("pierside.debughelper")

BUSYBOX_DIR = "/opt/pierside/busybox"  # <arch>/busybox in the image (Dockerfile)
BUSYBOX = "/pierside/busybox"  # in the helper; must be named busybox ("applet not found" otherwise)
TARGET_ROOT = "/proc/1/root"
NO_PATH = "PATH=/.pierside-none"  # nothing there: only applets run
# What the scripts need: reach the target's files (SYS_PTRACE: another user's /proc/1/root), chroot,
# change any file as root does (owners, modes), and become the container's user (`as_user`). Nothing else.
FILE_CAPS = ["SYS_PTRACE", "SYS_CHROOT", "CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "FSETID", "SETUID", "SETGID"]
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


class Unavailable(Exception):
    """The helper can't reach this container (why, for the user)."""

    def __init__(self, message: str, status: int = 501) -> None:
        super().__init__(message)
        self.status = status


def chrooted(cmd: list[str]) -> list[str]:
    """`cmd` (e.g. ["sh", "-c", script, …]) as run in the helper, inside the target's filesystem, as root."""
    return [BUSYBOX, "chroot", TARGET_ROOT, *cmd]


def as_user(cmd: list[str], uid: int, gid: int) -> list[str]:
    """`cmd` inside the target's filesystem as uid:gid, with no supplementary groups and no capabilities
    (a non-root uid loses them): what that user could do in the container, never more. Busybox's
    nsenter enters the target's root (-r) and working folder (-w), then sets the ids; Debian's build
    has no chpst / setuidgid, and its setpriv no --reuid. -F: no fork, so the exit code is cmd's."""
    if uid == 0:
        return chrooted(cmd)
    return [BUSYBOX, "nsenter", "-t", "1", "-r", "-w", "-F", "-S", str(int(uid)), "-G", str(int(gid)), *cmd]


_tars: dict[str, bytes] = {}
_binaries: dict[str, bytes] = {}


def busybox_binary(arch: str) -> bytes:
    """Pierside's static busybox for the engine's CPU kind (also used by services/snapshot.py)."""
    if arch not in _binaries:
        try:
            with open(f"{BUSYBOX_DIR}/{arch}/busybox", "rb") as f:
                _binaries[arch] = f.read()
        except OSError as e:
            raise Unavailable(f"Pierside's own tools for this engine's CPU ({arch}) aren't in this image: {e}") from e
    return _binaries[arch]


async def engine_arch(docker: aiodocker.Docker) -> str:
    """amd64 / arm64 for the engine's CPU; Unavailable for any other."""
    arch = _ARCH.get(str((await docker._query_json("info")).get("Architecture") or "").lower())
    if arch is None:
        raise Unavailable("Pierside's own tools aren't available for this engine's CPU.")
    return arch


def _busybox_tar(arch: str) -> bytes:
    """A tar with pierside/busybox (mode 755) for the engine's CPU kind."""
    if arch not in _tars:
        data = busybox_binary(arch)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            d = tarfile.TarInfo("pierside")
            d.type, d.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(d)
            info = tarfile.TarInfo(BUSYBOX.lstrip("/"))
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
        _tars[arch] = buf.getvalue()
    return _tars[arch]


SHELL_SLEEP_S = 24 * 3600  # an interactive shell's helper: at most this long (removed when the shell closes)


def refusal(info: dict) -> str | None:
    """Why the helper can't be used for this container (from its inspect), or None."""
    state = info.get("State") or {}
    if not state.get("Running"):
        return "The container isn't running."
    pid_mode = (info.get("HostConfig") or {}).get("PidMode") or ""
    if pid_mode not in ("", "private"):
        return f"The container shares another process namespace (--pid {pid_mode}), so Pierside's helper can't tell its files apart."
    return None


async def _ensure_image(docker: aiodocker.Docker) -> None:
    try:
        await docker._query_json(f"images/{HELPER_IMAGE}/json")
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
        log.info("pulling %s", HELPER_IMAGE)
        await docker.images.pull(HELPER_IMAGE)


async def create(docker: aiodocker.Docker, target: str, *, shell: bool = False, labels: dict | None = None) -> tuple[str, dict]:
    """Start a helper for `target` on `docker`: (helper id, the target's inspect). Raises Unavailable.

    `shell`: for the interactive debug shell, which also gets the target's network and the default
    capabilities (ping and the like); file helpers get no network and FILE_CAPS only.
    `labels`: defaults to a Files helper of this install (removed by helper clean-up)."""
    try:
        info = await docker._query_json(f"containers/{target}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            raise Unavailable("No such container", 404) from e
        raise
    if why := refusal(info):
        raise Unavailable(why, 409)
    tar = _busybox_tar(await engine_arch(docker))
    await _ensure_image(docker)
    tid = info["Id"]
    host = {
        "AutoRemove": True,
        "PidMode": f"container:{tid}",
        # SELinux / AppArmor keep one container from reading another's /proc (other label, or an
        # unconfined target); no mounts, so nothing is relabelled.
        "SecurityOpt": ["label=disable", "apparmor=unconfined"],
    }
    if shell:
        host["NetworkMode"] = f"container:{tid}"
        host["CapAdd"] = ["SYS_PTRACE"]
    else:
        host["NetworkMode"] = "none"
        host["CapDrop"] = ["ALL"]
        host["CapAdd"] = FILE_CAPS
        host["SecurityOpt"].append("no-new-privileges")
    config = {
        "Image": HELPER_IMAGE,
        "Cmd": ["sleep", str(SHELL_SLEEP_S)] if shell else KEEP_CMD,  # AutoRemove + this: gone even if the backend dies
        "Labels": labels if labels is not None else helper_labels(**{f"{HELPER_LABEL}.debug": tid}),
        "HostConfig": host,
    }
    if not shell:
        config["NetworkDisabled"] = True
    hid = (await docker._query_json("containers/create", method="POST", data=config, params={"name": f"pierside-debug-{secrets.token_hex(4)}"}))["Id"]
    try:
        async with docker._query(f"containers/{hid}/archive", method="PUT", params={"path": "/"}, data=tar, headers={"Content-Type": "application/x-tar"}):
            pass
        await docker._query_json(f"containers/{hid}/start", method="POST")
        await _check_reach(docker, hid)
    except BaseException:
        await remove(docker, hid)
        raise
    return hid, info


async def _check_reach(docker: aiodocker.Docker, hid: str) -> None:
    code, _out, err = await _run(docker, hid, [BUSYBOX, "ls", "-d", TARGET_ROOT + "/."])
    if code == 0:
        return
    text = err.decode("utf-8", "replace").strip()
    if "denied" in text.lower() or "not permitted" in text.lower():
        raise Unavailable(
            "Pierside's helper isn't allowed to reach this container's files (the engine's security settings, "
            f"or a container in another user namespace): {text}"
        )
    raise Unavailable(f"Pierside's helper couldn't reach this container's files: {text or f'exit code {code}'}")


async def _run(docker: aiodocker.Docker, hid: str, cmd: list[str], stdin=None, env: list[str] | None = None):
    from app.services.fsbrowse import exec_with  # fsbrowse sends routed containers here

    return await exec_with(docker, hid, cmd, user="0", stdin=stdin, env=[NO_PATH, *(env or [])])


async def run(docker: aiodocker.Docker, hid: str, cmd: list[str], stdin=None) -> tuple[int | None, bytes, bytes]:
    """`cmd` inside the target's filesystem, as root, through helper `hid`."""
    return await _run(docker, hid, chrooted(cmd), stdin)


async def owner(docker: aiodocker.Docker, hid: str) -> tuple[int, int] | None:
    """uid and gid of the target's main process (its own user), from /proc/1/status; None if unknown."""
    _code, out, _err = await _run(docker, hid, [BUSYBOX, "cat", "/proc/1/status"])
    ids: dict[str, int] = {}
    for line in out.decode("utf-8", "replace").splitlines():
        key, _, rest = line.partition(":")
        if key in ("Uid", "Gid") and rest.split():
            try:
                ids[key] = int(rest.split()[0])
            except ValueError:
                return None
    return (ids["Uid"], ids["Gid"]) if len(ids) == 2 else None


async def remove(docker: aiodocker.Docker, hid: str) -> None:
    try:
        await docker._query_json(f"containers/{hid}", method="DELETE", params={"force": "true"})
    except (aiodocker.DockerError, OSError, asyncio.TimeoutError):
        pass


# ---- the Files tab: containers routed through a helper -------------------------------------------------
# Keyed by the id as the UI sends it and by the full id; the helpers are on the active engine.

_routed: dict[str, str] = {}  # target as sent -> full id
_files: dict[str, tuple[str, float]] = {}  # full id -> (helper id, last used)
_locks: dict[str, asyncio.Lock] = {}
_reaper: asyncio.Task | None = None


def routed(cid: str) -> bool:
    return cid in _routed


async def route(cid: str) -> None:
    """From now on the Files tab reaches `cid` through a helper (it has no shell). Starts the helper
    now, so a container the helper can't reach is told at once (Unavailable)."""
    full = (await get_docker()._query_json(f"containers/{cid}/json"))["Id"]
    _routed[cid] = full
    _routed[full] = full
    await _files_helper(full)


async def _files_helper(full: str) -> str:
    lock = _locks.setdefault(full, asyncio.Lock())
    async with lock:
        entry = _files.get(full)
        if entry:
            _files[full] = (entry[0], time.monotonic())
            return entry[0]
        hid, _info = await create(get_docker(), full)
        _files[full] = (hid, time.monotonic())
        _start_reaper()  # only now: it ends when there is no helper
        return hid


async def run_files(cid: str, cmd: list[str], stdin=None) -> tuple[int | None, bytes, bytes]:
    """fsbrowse._exec for a routed container. A helper that has gone (the container restarted, which ends
    its PID namespace and the helper with it) is replaced once."""
    full = _routed[cid]
    for attempt in (1, 2):
        hid = await _files_helper(full)
        try:
            async with lease(hid):  # a long delete isn't an idle helper
                return await run(get_docker(), hid, cmd, stdin)
        except aiodocker.DockerError as e:
            if attempt == 2 or e.status not in (404, 409):
                raise
            _files.pop(full, None)
        finally:
            if full in _files:
                _files[full] = (_files[full][0], time.monotonic())
    raise AssertionError("unreachable")


async def files_owner(cid: str) -> tuple[int, int] | None:
    return await owner(get_docker(), await _files_helper(_routed[cid]))


def helper_of(cid: str) -> str | None:
    """The Files helper of a routed container, if one is running (for leases while streaming)."""
    entry = _files.get(_routed.get(cid, ""))
    return entry[0] if entry else None


def forget() -> None:
    """After an engine switch: the routes and helpers known belong to the engine left (its helpers are
    removed by helper.remove_all_helpers, by label)."""
    _routed.clear()
    _files.clear()


def _start_reaper() -> None:
    global _reaper
    if _reaper is None or _reaper.done():
        _reaper = asyncio.create_task(_reap_loop(), name="debug-helper-reaper")


async def _reap_loop() -> None:
    while _files:
        await asyncio.sleep(10)
        now = time.monotonic()
        for full, (hid, last) in list(_files.items()):
            if busy(hid):
                _files[full] = (hid, now)
                await renew(get_docker(), hid)
            elif now - last > HELPER_IDLE_S:
                _files.pop(full, None)
                await remove(get_docker(), hid)
