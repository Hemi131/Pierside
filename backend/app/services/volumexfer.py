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
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import aiodocker

from app.services import fsbrowse, hostenv
from app.services.docker_client import STREAM_TIMEOUT
from app.services.helper import HELPER_IMAGE, HELPER_LABEL, OWNER_LABEL, install_id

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
    """Running containers that mount the volume (helpers left out)."""
    found = await docker._query_json("containers/json", params={"filters": json.dumps({"volume": [name], "status": ["running"]})})
    return [
        {"id": c["Id"], "name": (c.get("Names") or ["/"])[0].lstrip("/")}
        for c in found
        if not (c.get("Labels") or {}).get(HELPER_LABEL)
    ]


@asynccontextmanager
async def stopped(docker: aiodocker.Docker, ids: list[str]):
    """Stop these containers for the block and start the ones it stopped again afterwards, also when the
    block fails or is cancelled."""
    done: list[str] = []
    try:
        for cid in ids:
            done.append(cid)  # first: a stop cut short by a cancel may still have stopped it
            await asyncio.wait_for(_call(docker, f"containers/{cid}/stop", params={"t": str(STOP_S)}), STOP_S + API_S)
        yield
    finally:
        if done:
            await asyncio.shield(asyncio.ensure_future(_start_again(docker, done)))


async def _start_again(docker: aiodocker.Docker, ids: list[str]) -> None:
    for cid in ids:
        try:
            await asyncio.wait_for(_call(docker, f"containers/{cid}/start"), API_S)
        except (aiodocker.DockerError, OSError, TimeoutError) as e:
            log.warning("can't start container %s again after a volume transfer: %s", cid[:12], e)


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
        await _remove(docker, cid)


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


async def clear(docker: aiodocker.Docker, cid: str) -> None:
    """Delete everything in the volume (a writable helper's)."""
    await fsbrowse.run_script(_runner(docker, cid), 'find "$1" -mindepth 1 -maxdepth 1 -exec rm -rf {} +', MOUNT, what="Emptying the volume")


async def set_root(docker: aiodocker.Docker, cid: str, root: "RootEntry") -> None:
    """Give /v the owner and mode the archive's root entry had."""
    if root.uid is None:
        return
    await fsbrowse.run_script(
        _runner(docker, cid), 'chown "$2:$3" "$1" && chmod "$4" "$1"', MOUNT, str(root.uid), str(root.gid), format(root.mode, "o"), what="Setting the volume's owner"
    )


# ---- streams -------------------------------------------------------------------------------------------


async def read_tar(docker: aiodocker.Docker, cid: str) -> AsyncIterator[bytes]:
    """The volume's contents as a tar (entries ./…), from a helper's /v."""
    async with docker._query(f"containers/{cid}/archive", params={"path": MOUNT + "/."}, timeout=STREAM_TIMEOUT) as resp:
        async for chunk in resp.content.iter_chunked(CHUNK):
            yield chunk


async def write_tar(docker: aiodocker.Docker, cid: str, chunks: AsyncIterator[bytes]) -> None:
    """Unpack a tar into a writable helper's /v (owners as in the archive). When `chunks` itself fails (the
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
            f"containers/{cid}/archive", method="PUT", params={"path": MOUNT}, data=source(), headers={"Content-Type": "application/x-tar"}, timeout=STREAM_TIMEOUT
        ):
            pass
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
