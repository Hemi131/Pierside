"""A volume's whole contents as a tar stream: backup to a file, restore from one, copy to a volume on
the same or another engine.

Both ends use Docker's archive API on a helper container of our own with the volume at /v (read-only
for reading, writable for writing): `GET archive?path=/v/.` gives entries `./…` with owners, modes,
links and empty folders, and `PUT archive?path=/v` unpacks them with their owners (verified). The
archive API sees a volume mount (unlike a tmpfs or a mount a container made itself), and the helper
mounts nothing else. A PUT doesn't change the existing /v itself, so the root entry's owner and mode
are read from the stream (`RootEntry`) and applied afterwards.

The helpers are labelled `com.pierside.helper=volxfer` + owner, not `helper_labels()`'s `true`: an
engine switch runs `remove_all_helpers`, which must not cut a copy short. They end with their
transfer (and their `sleep`); `sweep` removes what a backend stopped mid-transfer left behind.
Every function takes the Docker client to use, so a job can work on engines that aren't active.
"""

import asyncio
import json
import logging
import secrets
import zlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import aiodocker

from app.services import fsbrowse, hostenv
from app.services.docker_client import STREAM_TIMEOUT
from app.services.helper import HELPER_IMAGE, HELPER_LABEL, OWNER_LABEL, install_id
from app.services.notifications import notifications

log = logging.getLogger("pierside.volumexfer")

XFER_LABEL = "volxfer"  # the value of HELPER_LABEL on these helpers
MOUNT = "/v"
CHUNK = 256 * 1024
API_S = 30  # one Docker API call
STOP_S = 10  # how long a container gets to stop before Docker kills it
GZIP_LEVEL = 5


class XferError(Exception):
    def __init__(self, message: str, status: int = 400, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


def docker_message(e: aiodocker.DockerError) -> str:
    return (e.message.get("message") if isinstance(e.message, dict) else str(e.message)) or str(e)


async def _call(docker: aiodocker.Docker, path: str, method: str = "POST", params: dict | None = None) -> None:
    """A Docker call whose answer has no body."""
    async with docker._query(path, method=method, params=params):
        pass


# ---- the volumes ---------------------------------------------------------------------------------------


def protected(name: str, labels: dict | None) -> bool:
    return hostenv.is_protected(labels, name)


async def inspect(docker: aiodocker.Docker, name: str) -> dict | None:
    try:
        return await docker._query_json(f"volumes/{name}")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise


async def source(docker: aiodocker.Docker, name: str) -> dict:
    """The volume to read from: it exists and isn't protected."""
    v = await inspect(docker, name)
    if v is None:
        raise XferError(f"No volume named {name}", 404)
    if protected(name, v.get("Labels")):
        raise XferError(f"{name} belongs to Pierside, an extension or Kubernetes and can't be backed up or copied", 403)
    return v


def check_target_name(name: str) -> None:
    if not name or not all(ch.isalnum() or ch in "_.-" for ch in name) or not name[0].isalnum():
        raise XferError("A volume name starts with a letter or digit and has only letters, digits, _ . -", 400)
    if protected(name, None):
        raise XferError(f"{name} is a name of Pierside, an extension or Kubernetes", 403)


async def create_volume(docker: aiodocker.Docker, name: str, labels: dict | None = None) -> None:
    await docker._query_json("volumes/create", method="POST", data=json.dumps({"Name": name, "Driver": "local", "Labels": labels or {}}), headers={"Content-Type": "application/json"})


async def remove_volume(docker: aiodocker.Docker, name: str) -> None:
    try:
        await _call(docker, f"volumes/{name}", "DELETE")
    except (aiodocker.DockerError, OSError) as e:
        if not isinstance(e, aiodocker.DockerError) or e.status != 404:
            log.warning("can't remove volume %s after a failed transfer: %s", name, e)


async def running_users(docker: aiodocker.Docker, name: str) -> list[dict]:
    """Running containers that mount the volume (helpers left out). `autoRemove`: started with --rm, so
    stopping it would delete it."""
    found = await docker._query_json("containers/json", params={"filters": json.dumps({"volume": [name], "status": ["running"]})})
    users = [c for c in found if not (c.get("Labels") or {}).get(HELPER_LABEL)]
    auto = await asyncio.gather(*(_auto_remove(docker, c["Id"]) for c in users))
    return [{"id": c["Id"], "name": (c.get("Names") or ["/"])[0].lstrip("/"), "autoRemove": a is not None} for c, a in zip(users, auto)]


async def _auto_remove(docker: aiodocker.Docker, cid: str) -> str | None:
    """The container's name when it was started with --rm, else None (also when it is gone)."""
    try:
        info = await docker._query_json(f"containers/{cid}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise
    return (info.get("Name") or cid[:12]).lstrip("/") if (info.get("HostConfig") or {}).get("AutoRemove") else None


async def check_stoppable(docker: aiodocker.Docker, ids: list[str]) -> None:
    """Refuses a container started with --rm: Docker deletes it and its anonymous volumes when it stops,
    the volume being backed up perhaps among them."""
    names = [n for n in await asyncio.gather(*(_auto_remove(docker, cid) for cid in ids)) if n]
    if names:
        one = len(names) == 1
        raise XferError(
            f"{', '.join(names)} {'was' if one else 'were'} started with --rm: stopping {'it' if one else 'them'} would delete {'it' if one else 'them'}, "
            f"with {'its' if one else 'their'} unnamed volumes. Nothing was stopped. Go on without stopping containers.", 409, autoRemove=names)


@asynccontextmanager
async def stopped(docker: aiodocker.Docker, ids: list[str], engine_id: str | None = None):
    """Stop these containers for the block and start the ones it stopped again afterwards, also when the
    block fails or is cancelled. Refused before anything stops when one was started with --rm."""
    await check_stoppable(docker, ids)
    done: list[str] = []
    try:
        for cid in ids:
            done.append(cid)  # first: a stop cut short by a cancel may still have stopped it
            stop = asyncio.ensure_future(asyncio.wait_for(_call(docker, f"containers/{cid}/stop", params={"t": str(STOP_S)}), STOP_S + API_S))
            try:
                await asyncio.shield(stop)
            except asyncio.CancelledError:
                # Docker finishes a stop whose request was dropped: a start before that finds the container
                # running, does nothing, and it would stay stopped.
                await asyncio.wait([stop])
                stop.exception()
                raise
        yield
    finally:
        if done:
            await asyncio.shield(asyncio.ensure_future(_start_again(docker, done, engine_id)))


async def _start_again(docker: aiodocker.Docker, ids: list[str], engine_id: str | None) -> None:
    for cid in ids:
        try:
            await asyncio.wait_for(_call(docker, f"containers/{cid}/start"), API_S)
        except (aiodocker.DockerError, OSError, TimeoutError) as e:
            log.warning("can't start container %s again after a volume transfer: %s", cid[:12], e)
            why = docker_message(e) if isinstance(e, aiodocker.DockerError) else str(e) or "the engine didn't answer"
            notifications.add(
                "job", "error", "Container not started again", f"{cid[:12]} was stopped for a volume backup, copy or restore and couldn't be started again: {why}",
                engine_id=engine_id, link={"route": ["containers", cid], "engineId": engine_id},
            )


# ---- helpers -------------------------------------------------------------------------------------------


async def _ensure_image(docker: aiodocker.Docker) -> None:
    try:
        await docker._query_json(f"images/{HELPER_IMAGE}/json")
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
        log.info("pulling %s", HELPER_IMAGE)
        await docker.images.pull(HELPER_IMAGE)


async def _remove(docker: aiodocker.Docker, cid: str) -> None:
    try:
        await asyncio.wait_for(_call(docker, f"containers/{cid}", "DELETE", {"force": "true"}), API_S)
    except (aiodocker.DockerError, OSError, TimeoutError) as e:
        if not isinstance(e, aiodocker.DockerError) or e.status not in (404, 409):
            log.warning("can't remove transfer helper %s: %s", cid[:12], e)


@asynccontextmanager
async def helper(docker: aiodocker.Docker, volume: str, writable: bool):
    """A helper with the volume at /v; removed when the block ends."""
    await _ensure_image(docker)
    config = {
        "Image": HELPER_IMAGE,
        "Cmd": ["sleep", "86400"],  # the backstop if the backend dies mid-transfer; sweep removes it sooner
        "Labels": {HELPER_LABEL: XFER_LABEL, OWNER_LABEL: install_id(), f"{HELPER_LABEL}.volume": volume, f"{HELPER_LABEL}.mode": "rw" if writable else "ro"},
        "NetworkDisabled": True,
        "HostConfig": {
            "AutoRemove": True,
            "NetworkMode": "none",
            "Mounts": [{"Type": "volume", "Source": volume, "Target": MOUNT, "ReadOnly": not writable}],
        },
    }
    # A cancel (the copy's Cancel, a closed download) while Docker creates it would leave it running
    # with the volume mounted: the creation is let finish and the helper removed.
    creating = asyncio.ensure_future(docker.containers.create(config, name=f"pierside-xfer-{secrets.token_hex(4)}"))
    try:
        c = await asyncio.shield(creating)
    except asyncio.CancelledError:
        await asyncio.shield(asyncio.ensure_future(_drop_created(docker, creating)))
        raise
    try:
        await c.start()
        yield c.id
    finally:
        await asyncio.shield(asyncio.ensure_future(_remove(docker, c.id)))


async def _drop_created(docker: aiodocker.Docker, creating: asyncio.Future) -> None:
    try:
        c = await creating
    except Exception:
        return
    await _remove(docker, c.id)


async def stale(docker: aiodocker.Docker) -> list[str]:
    """The ids of transfer helpers of this install (and unlabelled old ones)."""
    found = await asyncio.wait_for(
        docker._query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [f"{HELPER_LABEL}={XFER_LABEL}"]})}), API_S
    )
    return [c["Id"] for c in found if (c.get("Labels") or {}).get(OWNER_LABEL) in (None, install_id())]


async def sweep(docker: aiodocker.Docker, only: list[str] | None = None) -> None:
    """Remove transfer helpers this install left behind (a backend stopped mid-transfer).
    `only`: just these (found by `stale` at startup), so a transfer started since goes on."""
    if only is None:
        try:
            only = await stale(docker)
        except Exception as e:  # never hold anything up for this
            log.debug("can't sweep transfer helpers: %s", e)
            return
    for cid in only:
        await _settle_left(docker, cid)
        await _remove(docker, cid)


async def _settle_left(docker: aiodocker.Docker, cid: str) -> None:
    """A restore the backend was stopped in: its helper still has the volume."""
    try:
        info = await asyncio.wait_for(docker._query_json(f"containers/{cid}/json"), API_S)
        if ((info.get("Config") or {}).get("Labels") or {}).get(f"{HELPER_LABEL}.mode") == "rw" and (info.get("State") or {}).get("Running"):
            await asyncio.wait_for(settle(docker, cid), 4 * API_S)
    except (aiodocker.DockerError, OSError, TimeoutError) as e:
        log.debug("can't look at a left-over transfer helper: %s", e)


def _runner(docker: aiodocker.Docker, cid: str) -> fsbrowse.Runner:
    async def run(cmd: list[str]) -> tuple[int | None, bytes, bytes]:
        exe = await docker.containers.container(cid).exec(cmd, stdout=True, stderr=True, stdin=False, tty=False)
        out, err = bytearray(), bytearray()
        async with exe.start(detach=False) as stream:
            while (msg := await stream.read_out()) is not None:
                (err if msg.stream == 2 else out).extend(msg.data)
        return await fsbrowse.exit_code(exe, fsbrowse.EXIT_WAIT_S), bytes(out), bytes(err)

    return run


async def is_empty(docker: aiodocker.Docker, cid: str) -> bool:
    out = await fsbrowse.run_script(_runner(docker, cid), 'ls -A "$1" | head -n 1', MOUNT, what="Looking into the volume")
    return not out.strip()


# Replacing a volume's contents: the archive is unpacked into RESTORE beside the old data; only when it was
# whole the old entries move into OLD, RESTORE is renamed to NEW, NEW's entries move up and OLD is deleted.
# All inside the volume, so every move is a rename. `_SETTLE` puts a volume right from any point in between:
# while RESTORE is there the replacement is undone, after that it is finished. $1 the mount, $2 the helper's short
# id, so another transfer's folders are never touched.
_FOLDERS = r"""
cd "$1" || exit 1
tmp=.pierside-restore-$2; old=.pierside-old-$2; new=.pierside-new-$2
move() {  # every entry of folder $1 into folder $2; fails when one stays
	find "$1" -mindepth 1 -maxdepth 1 ! -name "$tmp" ! -name "$old" ! -name "$new" -exec sh -c 'to=$1; shift; exec mv -f -- "$@" "$to/"' _ "$2" {} +
	[ -z "$(find "$1" -mindepth 1 -maxdepth 1 ! -name "$tmp" ! -name "$old" ! -name "$new" | head -n 1)" ]
}
"""
_SWAP = _FOLDERS + r"""
mkdir "$old" && move . "$old" || exit 1
mv "$tmp" "$new" || exit 1
move "./$new" . && rmdir "$new" || exit 1
rm -rf "$old"
"""
_SETTLE = _FOLDERS + r"""
if [ -d "$new" ]; then
	move "./$new" . && rmdir "$new" && rm -rf "$old"
elif [ -d "$tmp" ]; then
	if [ -d "$old" ]; then move "./$old" . && rmdir "$old" || exit 1; fi
	rm -rf "$tmp"
else  # all of the new contents are up: only the old ones' deletion was left
	rm -rf "$old"
fi
"""


async def replace_contents(docker: aiodocker.Docker, cid: str, chunks: AsyncIterator[bytes], root: "RootEntry", on_swap: Callable[[], None] | None = None) -> None:
    """Unpack an archive in place of what a writable helper's volume holds, /v's owner and mode (`root`) too. The old data goes only once the
    whole archive is there; on any failure or cancel it is as before. Needs room for both meanwhile."""
    run, short = _runner(docker, cid), cid[:12]
    try:
        await fsbrowse.run_script(run, 'mkdir "$1/.pierside-restore-$2"', MOUNT, short, what="Preparing the volume")
        await write_tar(docker, cid, chunks, f"{MOUNT}/.pierside-restore-{short}")
        if on_swap:
            on_swap()

        async def finish() -> None:
            await fsbrowse.run_script(run, _SWAP, MOUNT, short, what="Replacing the volume's contents")
            await set_root(docker, cid, root)

        # Not cut short by a cancel: it would go on in the helper while _SETTLE runs. A cancel that comes
        # now is too late, and the replacement counts as done.
        swap = asyncio.ensure_future(finish())
        try:
            await asyncio.shield(swap)
        except asyncio.CancelledError:
            await asyncio.wait([swap])
            if swap.exception():
                raise
    except BaseException as e:
        await asyncio.shield(asyncio.ensure_future(settle(docker, cid)))
        if isinstance(e, XferError) and "no space left" in str(e).lower():
            raise XferError("There isn't enough room: the new contents are unpacked beside the old ones, which are deleted only afterwards. Nothing was changed.", 507) from None
        raise


async def settle(docker: aiodocker.Docker, cid: str) -> None:
    """After a replacement that broke off: the volume with its old contents, or with all of the new ones."""
    for attempt in range(2):  # again: Docker may still have been unpacking when the first one ran
        try:
            await fsbrowse.run_script(_runner(docker, cid), _SETTLE, MOUNT, cid[:12], what="Tidying up the volume")
        except (fsbrowse.FsError, aiodocker.DockerError, OSError) as e:
            log.warning("can't tidy up a volume after a transfer broke off (helper %s): %s", cid[:12], e)
        if not attempt:
            await asyncio.sleep(0.5)


async def set_root(docker: aiodocker.Docker, cid: str, root: "RootEntry") -> None:
    """Give /v the owner and mode the archive's root entry had."""
    if root.uid is None:
        return
    await fsbrowse.run_script(
        _runner(docker, cid), 'chown "$2:$3" "$1" && chmod "$4" "$1"', MOUNT, str(root.uid), str(root.gid), format(root.mode, "o"), what="Setting the volume's owner"
    )


# ---- streams -------------------------------------------------------------------------------------------


async def read_tar(docker: aiodocker.Docker, cid: str) -> AsyncIterator[bytes]:
    """The volume's contents as a tar (entries ./…), from a helper's /v. Raises when the archive isn't whole:
    a file that gets shorter while Docker reads it ends Docker's archive there, without an error."""
    async with docker._query(f"containers/{cid}/archive", params={"path": MOUNT + "/."}, timeout=STREAM_TIMEOUT) as resp:
        check = TarCheck()
        async for chunk in check.watch(resp.content.iter_chunked(CHUNK)):
            yield chunk
        if not check.whole:
            at = f" at {check.name}" if check.name else ""
            raise XferError(f"The volume couldn't be read to its end: it stopped{at}. A file that gets shorter while it is read does this; stop the containers using the volume and try again.", 502)


async def write_tar(docker: aiodocker.Docker, cid: str, chunks: AsyncIterator[bytes], path: str = MOUNT) -> None:
    """Unpack a tar into a writable helper's /v, or a folder in it (owners as in the archive). When `chunks` itself fails (the
    upload broke off, a cut-off .tar.gz, the source engine went away), aiohttp reports a failed request
    to the engine: that failure is raised instead, since it's the reason."""
    failed: list[BaseException] = []

    async def source():
        try:
            async for chunk in chunks:
                yield chunk
        except Exception as e:
            failed.append(e)
            raise

    try:
        async with docker._query(
            f"containers/{cid}/archive", method="PUT", params={"path": path}, data=source(), headers={"Content-Type": "application/x-tar"}, timeout=STREAM_TIMEOUT
        ):
            pass
        if failed:  # the engine had answered before the source failed
            raise failed[0]
    except Exception as e:
        if failed:
            raise failed[0] from None
        if isinstance(e, aiodocker.DockerError):
            raise XferError(f"The engine couldn't unpack the archive: {docker_message(e)}", 422) from None
        raise


async def gzip(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    z = zlib.compressobj(GZIP_LEVEL, zlib.DEFLATED, 31)  # 31: the gzip format
    async for chunk in chunks:
        out = await asyncio.to_thread(z.compress, chunk)  # not on the event loop: GBs go through here
        if out:
            yield out
    yield z.flush()


async def gunzip_if_needed(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """A .tar.gz unpacked, a .tar passed on as it is (told apart by gzip's magic bytes)."""
    it = chunks.__aiter__()
    head = b""
    async for chunk in it:
        head += chunk
        if len(head) >= 2:
            break
    if head[:2] != b"\x1f\x8b":
        if head:
            yield head
        async for chunk in it:
            yield chunk
        return
    z = zlib.decompressobj(31)
    try:
        yield await asyncio.to_thread(z.decompress, head)
        async for chunk in it:
            out = await asyncio.to_thread(z.decompress, chunk)
            if out:
                yield out
        if not z.eof:
            raise XferError("The file ends before its compressed data does (cut off?)", 422)
    except zlib.error as e:
        raise XferError(f"The file isn't a valid .tar.gz: {e}", 422) from None


class TarCheck:
    """Follows a tar's headers as it passes, to know whether it is whole: every entry complete, then the
    end marker (a block of zeros where a header would be). Docker doesn't tell: reading a volume, it ends
    the archive at a file that got shorter, and unpacking one it accepts an archive cut off between two
    files, or no data at all. Looking for zeros at the end isn't enough either (a cut-off file of zeros)."""

    HEADER_ONLY = b"123456"  # links, devices, folders, FIFOs: no data, whatever their size field says
    META_MAX = 1024 * 1024  # as Go's archive/tar, which Docker uses

    def __init__(self) -> None:
        self.ended = False
        self.entries = 0
        self.name = ""  # the last entry's, for messages
        self._head = bytearray()  # the header being read
        self._skip = 0  # bytes of data (and padding) left to pass
        self._meta: bytearray | None = None  # a PAX header's or long name's data, being read
        self._meta_len = 0
        self._meta_type = b""
        self._size: int | None = None  # the next entry's, from its PAX header
        self._long_name = ""
        self._sparse = False  # an old GNU sparse map goes on in the next block

    @property
    def whole(self) -> bool:
        return self.ended and self.entries > 0

    async def watch(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            self.feed(chunk)
            yield chunk

    def feed(self, chunk: bytes) -> None:
        pos, end = 0, len(chunk)
        while pos < end and not self.ended:
            if self._skip:
                n = min(self._skip, end - pos)
                if self._meta is not None:
                    self._meta += chunk[pos : pos + n]
                self._skip -= n
                pos += n
                if not self._skip and self._meta is not None:
                    self._end_meta()
                continue
            n = min(512 - len(self._head), end - pos)
            self._head += chunk[pos : pos + n]
            pos += n
            if len(self._head) == 512:
                head = bytes(self._head)
                self._head.clear()
                self._block(head)

    def _block(self, h: bytes) -> None:
        if self._sparse:
            self._sparse = h[504] != 0
            if not self._sparse:
                self._skip = self._pending
            return
        if not any(h):
            self.ended = True
            return
        self._verify(h)
        kind, size = h[156:157], self._number(h[124:136])
        if kind in (b"x", b"g", b"L", b"K"):
            if size > self.META_MAX:
                raise XferError("The archive has a file header that is too long", 422)
            self._meta, self._meta_len, self._meta_type = bytearray(), size, kind
            self._skip = -(-size // 512) * 512
            if not size:
                self._meta = None
            return
        if self._size is not None:
            size = self._size
        name = self._long_name or self._text(h[0:100])
        self._size, self._long_name = None, ""
        self.name = name.removeprefix("./") or "the volume's folder"
        self.entries += 1
        blocks = 0 if kind in self.HEADER_ONLY and kind else -(-size // 512) * 512
        if kind == b"S" and h[482]:
            self._sparse, self._pending = True, blocks
        else:
            self._skip = blocks

    def _end_meta(self) -> None:
        data, self._meta = bytes(self._meta[: self._meta_len]), None
        if self._meta_type == b"L":
            self._long_name = self._text(data)
        elif self._meta_type == b"x":
            while data:  # records "<length> <key>=<value>\n"
                digits, _, _ = data.partition(b" ")
                if not digits.isdigit() or not len(digits) < int(digits) <= len(data):
                    raise XferError("The archive has a file header that can't be read", 422)
                key, _, value = data[len(digits) + 1 : int(digits) - 1].partition(b"=")
                data = data[int(digits) :]
                if key == b"size":
                    if not value.isdigit():
                        raise XferError("The archive has a file header that can't be read", 422)
                    self._size = int(value)
                elif key == b"path":
                    self._long_name = value.decode("utf-8", "replace")

    @staticmethod
    def _text(field: bytes) -> str:
        return field.split(b"\0", 1)[0].decode("utf-8", "replace")

    @staticmethod
    def _number(field: bytes) -> int:
        """Octal, or binary with the top bit set (sizes of 8 GB and more)."""
        if field[0] & 0x80:
            n = int.from_bytes(bytes([field[0] & 0x7F]) + field[1:], "big")
            if field[0] & 0x40:
                raise XferError("The archive has a file header that can't be read", 422)
            return n
        text = field.replace(b"\0", b" ").strip()
        try:
            n = int(text or b"0", 8)
        except ValueError:
            n = -1
        if n < 0:
            raise XferError("The archive has a file header that can't be read", 422)
        return n

    def _verify(self, h: bytes) -> None:
        try:
            want = int(h[148:156].replace(b"\0", b" ").strip() or b"0", 8)
        except ValueError:
            want = -1
        have = sum(h) - sum(h[148:156]) + 8 * 32
        if want != have and want != have - 256 * sum(b > 127 for i, b in enumerate(h) if not 148 <= i < 156):  # old tars summed signed bytes
            raise XferError("The file isn't a .tar or .tar.gz that can be unpacked" if not self.entries else f"The archive is damaged after {self.name}", 422)


async def whole_archive(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The archive of a backup file, passed on; raises at its end when it isn't whole."""
    check = TarCheck()
    async for chunk in check.watch(chunks):
        yield chunk
    if check.whole:
        return
    if not check.entries:
        raise XferError("The file holds no backup: there is nothing in it", 422)
    raise XferError(f"The backup isn't whole: it ends at {check.name} (cut off?)", 422)


class RootEntry:
    """Reads the archive's first header as it passes: the root folder ./ with its owner and mode."""

    def __init__(self) -> None:
        self.uid: int | None = None
        self.gid: int | None = None
        self.mode = 0o755
        self._head = b""

    async def watch(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            if len(self._head) < 512:
                self._head += chunk[: 512 - len(self._head)]
                if len(self._head) == 512:
                    self._parse(self._head)
            yield chunk

    def _parse(self, h: bytes) -> None:
        name = h[0:100].split(b"\0", 1)[0]
        if name not in (b"./", b".") or h[156:157] != b"5":
            return

        def octal(field: bytes) -> int:
            return int(field.split(b"\0", 1)[0].strip() or b"0", 8)

        try:
            self.mode, self.uid, self.gid = octal(h[100:108]) & 0o7777, octal(h[108:116]), octal(h[116:124])
        except ValueError:
            self.uid = self.gid = None


async def counted(chunks: AsyncIterator[bytes], job: dict) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        job["bytes"] += len(chunk)
        yield chunk
