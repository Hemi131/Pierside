import asyncio
import json
import posixpath
import secrets
import time
from contextlib import AsyncExitStack, ExitStack
from datetime import datetime
from urllib.parse import quote

import aiodocker
import aiohttp
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.services import busy, downloads, fsbrowse, fswrite, helper, hostenv, volumecopy, volumexfer
from app.services.containers import PROJECT_LABEL
from app.services.docker_client import get_docker, query_json
from app.services.engine_client import close_engine, open_engine
from app.services.engines import EngineError, NeedsSignIn, engines
from app.services.notifications import notifications
from app.services.volumexfer import XferError

router = APIRouter(prefix="/volumes", tags=["volumes"])

_sizes_cache: tuple[float, dict[str, int]] | None = None
_sizes_lock = asyncio.Lock()
SIZES_TTL_S = 20


async def _usage() -> dict[str, list[dict]]:
    """volume name -> containers mounting it (helpers excluded)."""
    containers = await query_json("containers/json", params={"all": "1"})
    usage: dict[str, list[dict]] = {}
    for c in containers:
        labels = c.get("Labels") or {}
        if labels.get(helper.HELPER_LABEL):
            continue
        for m in c.get("Mounts") or []:
            if m.get("Type") == "volume" and m.get("Name"):
                usage.setdefault(m["Name"], []).append(
                    {
                        "id": c["Id"],
                        "name": hostenv.own_name(c),
                        "state": c.get("State"),
                        "project": labels.get(PROJECT_LABEL),
                        "destination": m.get("Destination"),
                        "rw": m.get("RW", True),
                    }
                )
    return usage


def _normalise(v: dict, users: list[dict]) -> dict:
    labels = v.get("Labels") or {}
    return {
        "name": v["Name"],
        "driver": v.get("Driver"),
        "mountpoint": v.get("Mountpoint"),
        "createdAt": v.get("CreatedAt"),
        "scope": v.get("Scope"),
        "labels": labels,
        "project": labels.get(PROJECT_LABEL),
        # An extension's or the desktop app's own data: hidden and kept by prune unless asked for.
        "isExtension": hostenv.is_extension_project(labels.get(PROJECT_LABEL)) or hostenv.is_extension_name(v["Name"]),
        # Never backed up, restored into or copied (also Kubernetes' and Pierside's own).
        "protected": hostenv.is_protected(labels, v["Name"]),
        "anonymous": len(v["Name"]) == 64 and all(ch in "0123456789abcdef" for ch in v["Name"]),
        "inUse": bool(users),
        "containers": users,
    }


def invalidate_sizes() -> None:
    global _sizes_cache
    _sizes_cache = None


@router.get("")
async def list_volumes():
    data, usage = await asyncio.gather(query_json("volumes"), _usage())
    return [_normalise(v, usage.get(v["Name"], [])) for v in data.get("Volumes") or []]


@router.get("/sizes")
async def volume_sizes(refresh: bool = False):
    """Slow (walks every volume): the UI loads this lazily after the list renders."""
    global _sizes_cache
    async with _sizes_lock:
        if not refresh and _sizes_cache and time.monotonic() - _sizes_cache[0] < SIZES_TTL_S:
            return _sizes_cache[1]
        df = await query_json("system/df", params={"type": "volume"})
        sizes = {v["Name"]: (v.get("UsageData") or {}).get("Size", -1) for v in df.get("Volumes") or []}
        _sizes_cache = (time.monotonic(), sizes)
        return sizes


class CreateVolume(BaseModel):
    name: str = ""
    driver: str = "local"
    labels: dict[str, str] = {}


@router.post("")
async def create_volume(body: CreateVolume):
    return await query_json("volumes/create", method="POST", data={"Name": body.name, "Driver": body.driver, "Labels": body.labels})


async def prune_unused(all: bool = True, extension: bool = False) -> dict:
    """Delete unused volumes. all=true includes unused *named* volumes (API >= 1.42 only prunes
    anonymous ones by default). Volumes of extensions and the desktop app's own are kept unless `extension` is
    set: they hold an extension's saved data (Pierside's own engines and SSH keys among them) and are
    unused whenever that extension isn't installed at the moment."""
    await helper.remove_idle_volume_helpers()  # our browser helpers would keep volumes "in use"
    data, usage = await asyncio.gather(query_json("volumes"), _usage())
    volumes = [_normalise(v, usage.get(v["Name"], [])) for v in data.get("Volumes") or []]
    protected = [] if extension else [v for v in volumes if v["isExtension"]]
    if not protected:
        filters = json.dumps({"all": ["true"]}) if all else None
        res = await query_json("volumes/prune", method="POST", params={"filters": filters} if filters else None)
        invalidate_sizes()
        return {"deleted": res.get("VolumesDeleted") or [], "kept": [], "spaceReclaimed": res.get("SpaceReclaimed", 0)}
    # The engine's prune can't exclude several projects (its `label!` filters are OR-ed, so each
    # extension's volumes pass the other's filter): delete the rest one by one.
    keep = {v["name"] for v in protected}
    sizes = await volume_sizes()
    deleted, kept, reclaimed = [], [], 0
    for v in volumes:
        if v["name"] in keep or v["inUse"] or not (all or v["anonymous"]):
            continue
        try:
            busy.check_volume(engines.active_id, v["name"])
        except busy.Busy:
            kept.append(v["name"])
            continue  # a copy's or restore's new volume, not mounted yet
        try:
            await query_json(f"volumes/{v['name']}", method="DELETE")
        except aiodocker.DockerError as e:
            if e.status != 404:  # taken into use meanwhile, or its driver can't
                kept.append(v["name"])
            continue
        deleted.append(v["name"])
        reclaimed += max(sizes.get(v["name"], 0), 0)
    invalidate_sizes()
    return {"deleted": deleted, "kept": kept, "spaceReclaimed": reclaimed}


@router.post("/prune")
async def prune_volumes(all: bool = True, extension: bool = False):
    return await prune_unused(all, extension)


# ---- backup, restore, copy (services/volumexfer.py, volumecopy.py); before the /{name} routes -----------


def _xfer_error(e: XferError) -> HTTPException:
    return HTTPException(e.status, {"message": str(e), **e.extra})


class CopyVolume(BaseModel):
    volume: str
    target: str  # engine id; the active one = a clone
    name: str
    stop: bool = False  # stop the running containers using it meanwhile
    replace: bool = False  # an existing target volume with data in it is emptied first
    stopTarget: bool = False  # stop the running containers using the target volume meanwhile (else refused)
    size: int | None = None  # the size the list showed, for a percentage


@router.post("/copy")
async def copy_volume(body: CopyVolume):
    """Stream a volume into a new or empty volume on this or another engine (background job)."""
    try:
        engines.require_signed_in(body.target)
        return await volumecopy.start_copy(body.volume, body.target, body.name, body.stop, body.replace, body.size, body.stopTarget)
    except NeedsSignIn:
        raise  # main.py: 409 needsCredentials
    except EngineError as e:
        raise HTTPException(400, str(e))
    except XferError as e:
        raise _xfer_error(e)


@router.get("/copy/{jid}")
async def copy_status(jid: str):
    job = volumecopy.get_job(jid)
    if job is None:
        raise HTTPException(404, "Unknown copy job")
    return volumecopy.public(job)


@router.delete("/copy/{jid}")
async def copy_cancel(jid: str):
    return {"cancelled": volumecopy.cancel(jid)}


@router.post("/restore")
async def restore_volume(request: Request, volume: str, create: bool = False, replace: bool = False, stop: bool = False, ref: str = ""):
    """A .tar or .tar.gz (raw body, straight to the TCP port) unpacked into a new volume (`create`) or an
    existing one; one with data in it only with `replace` (else 409 needsReplace), and its data goes only once
    the whole backup is unpacked. How it ended goes to the notification center too (`ref`: the dialog's own mark, with
    which it says that its user saw it), unless it was refused before it began or cancelled."""
    if not (request.headers.get("content-length") or "").isdigit():
        raise HTTPException(411, "Content-Length is required")
    engine_id = engines.active_id
    try:
        docker, tunnel = await open_engine(engine_id, f"restore-{secrets.token_hex(4)}")
    except NeedsSignIn:
        raise  # main.py: 409 needsCredentials
    except EngineError as e:
        raise HTTPException(409, str(e))
    created = began = cut = False
    token = failure = None
    progress = {"bytes": 0}

    async def arriving():
        nonlocal cut
        try:
            async for chunk in request.stream():
                yield chunk
        except Exception:
            cut = True  # cancelled in the dialog, or its window is gone
            raise

    holds = ExitStack()  # until everything is tidied up
    try:
        holds.enter_context(busy.volumes(engine_id, volume, "replaced", "a restore"))
        await volumexfer.first_use(docker, engine_id, volume)
        existing = await volumexfer.inspect(docker, volume)
        if create:
            volumexfer.check_target_name(volume)
            if existing is not None:
                raise XferError(f"A volume named {volume} already exists", 409, exists=True)
            token = volumexfer.filling(engine_id, volume)
            created = True  # first: a create cut short may still have made it
            await volumexfer.create_volume(docker, volume)
        elif existing is None:
            raise XferError(f"No volume named {volume}", 404)
        elif volumexfer.protected(volume, existing.get("Labels")):
            raise XferError(f"{volume} belongs to Pierside, an extension or Kubernetes and can't be restored into", 403)
        users = [u["id"] for u in await volumexfer.running_users(docker, volume, engine_id)]
        async with volumexfer.stopped(docker, users if stop else [], engine_id, f"a restore of its volume {volume}"), volumexfer.helper(docker, volume, True) as cid:
            if not created and not replace and not await volumexfer.is_empty(docker, cid):
                raise XferError(f"{volume} has data in it", 409, needsReplace=True)
            root = volumexfer.RootEntry()
            began = True
            chunks = volumexfer.counted(root.watch(volumexfer.whole_archive(volumexfer.gunzip_if_needed(arriving()))), progress)
            if created:
                await volumexfer.write_tar(docker, cid, chunks)
                await volumexfer.set_root(docker, cid, root)
            else:  # an empty one too: a failure leaves nothing in it
                await volumexfer.replace_contents(docker, cid, chunks, root, before_swap=volumexfer.still_unused(docker, volume, cid, [] if stop else users), engine=engine_id, volume=volume)
        created = False  # complete: kept
        invalidate_sizes()
        _restored(engine_id, volume, ref, None)
        return {"volume": volume, "bytes": progress["bytes"]}
    except XferError as e:
        failure = str(e)
        raise _xfer_error(e)
    except fsbrowse.FsError as e:
        failure = str(e)
        raise _fs_error(e)
    except aiodocker.DockerError as e:
        failure = volumexfer.docker_message(e)
        raise HTTPException(e.status if 400 <= e.status < 600 else 502, failure)
    except (OSError, TimeoutError, aiohttp.ClientError) as e:
        failure = str(e) or type(e).__name__
        raise
    finally:
        if failure and began and not cut:
            _restored(engine_id, volume, ref, failure)

        async def close() -> None:
            try:
                over = not created or await volumexfer.remove_volume(docker, volume)
                if token:
                    volumexfer.filled(token, over)
                await close_engine(docker, tunnel)
            finally:
                holds.close()

        await volumexfer.through(close())


def _restored(engine_id: str, volume: str, ref: str, failure: str | None) -> None:
    notifications.add(
        "job", "error" if failure else "success", "Restore failed" if failure else "Volume restored",
        f"{volume}: {failure}" if failure else f"The backup was restored into {volume}.",
        engine_id=engine_id, link={"route": ["volumes", volume] if not failure else ["volumes"], "engineId": engine_id, "name": volume}, ref=f"volumerestore:{ref}" if ref else None,
    )


@router.get("/{name}")
async def inspect_volume(name: str):
    v, usage = await asyncio.gather(query_json(f"volumes/{name}"), _usage())
    return {"volume": _normalise(v, usage.get(name, [])), "inspect": v}


@router.get("/{name}/transfer")
async def transfer_info(name: str, empty: bool = False):
    """For the backup / restore / copy dialogs: whether it may be transferred, the running containers
    using it (a copy of a volume being written to may be inconsistent), and (`empty`) whether it has data."""
    docker = get_docker()
    v = await volumexfer.inspect(docker, name)
    if v is None:
        raise HTTPException(404, f"No volume named {name}")
    out: dict = {"protected": volumexfer.protected(name, v.get("Labels")), "running": await volumexfer.running_users(docker, name, engines.active_id)}
    if empty and not out["protected"]:
        try:
            out["empty"] = await volumexfer.is_empty(docker, await helper.helper_for(name))  # the browser's read-only helper
        except fsbrowse.FsError as e:
            raise _fs_error(e)
    return out


class BackupLink(BaseModel):
    gzip: bool = True
    stop: bool = False


@router.post("/{name}/backup-link")
async def backup_link(name: str, body: BackupLink):
    """A one-time address for the backup (services/downloads.py), for a download the browser saves while it
    streams: loaded in a hidden frame, so it carries no session token. Checked now, so that a volume that
    can't be backed up is an error here and not a file with an error in it."""
    docker = get_docker()
    busy.check_volume(engines.active_id, name, change=True)
    try:
        await volumexfer.source(docker, name)
        if body.stop:
            await volumexfer.check_stoppable(docker, [u["id"] for u in await volumexfer.running_users(docker, name)])
    except XferError as e:
        raise _xfer_error(e)
    ticket, state = downloads.issue("volume-backup", name=name, gzip=body.gzip, stop=body.stop, engine=engines.active_id)
    return {"path": f"/downloads/{ticket}", "id": state}


def _backup_failed(name: str, engine_id: str, why: str, state: downloads.Download | None) -> None:
    if state:
        state.to("failed", why)
    notifications.add("job", "error", "Volume backup failed", f"{name}: {why}", engine_id=engine_id, link={"route": ["volumes"], "engineId": engine_id})


async def linked_backup(state: downloads.Download, name: str, gzip: bool, stop: bool, engine: str):
    """The backup for a link: what fails before the answer starts is shown nowhere by the hidden frame,
    so it goes into the download's state and the notification center."""
    try:
        return await _backup(name, gzip, stop, engine, state)
    except Exception as e:
        why = e.detail if isinstance(e, HTTPException) else volumexfer.docker_message(e) if isinstance(e, aiodocker.DockerError) else str(e) or type(e).__name__
        if isinstance(why, dict):
            why = why.get("message") or str(why)
        _backup_failed(name, engine, f"{str(why).rstrip('.')}. Nothing was saved.", state)
        raise
    except BaseException:
        state.to("failed", "It was broken off before it started.")
        raise


@router.get("/{name}/backup")
async def backup_volume(name: str, gzip: bool = True, stop: bool = False, engine: str | None = None):
    """The volume's contents as a .tar.gz (or .tar), streamed (straight from the TCP port: the browser saves
    it as it comes). With `stop` the running containers using it are stopped until the stream ends.
    `engine`: the one to read it from (else the active one)."""
    return await _backup(name, gzip, stop, engine or engines.active_id)


async def _backup(name: str, gzip: bool, stop: bool, engine_id: str, state: downloads.Download | None = None):
    try:
        docker, tunnel = await open_engine(engine_id, f"backup-{secrets.token_hex(4)}")
    except NeedsSignIn:
        raise  # main.py: 409 needsCredentials
    except EngineError as e:
        raise HTTPException(409, str(e))
    stack = AsyncExitStack()
    try:
        stack.enter_context(busy.volumes(engine_id, name, "read", "a backup"))
        await volumexfer.first_use(docker, engine_id, name)
        await volumexfer.source(docker, name)
        ids = [u["id"] for u in await volumexfer.running_users(docker, name, engine_id)] if stop else []
        # Before the answer starts: a failure here is still an HTTP error, not a cut-off file.
        await stack.enter_async_context(volumexfer.stopped(docker, ids, engine_id, f"a backup of its volume {name}"))
        cid = await stack.enter_async_context(volumexfer.helper(docker, name, False))
        chunks = await stack.enter_async_context(volumexfer.reading(docker, cid))
    except BaseException as e:
        await asyncio.shield(_end_backup(stack, docker, tunnel))
        if isinstance(e, XferError):
            raise _xfer_error(e)
        if isinstance(e, aiodocker.DockerError):
            raise HTTPException(e.status if 400 <= e.status < 600 else 502, volumexfer.docker_message(e))
        raise

    async def body():
        try:
            async for chunk in volumexfer.gzip(chunks) if gzip else chunks:
                if state:
                    state.to("started")
                yield chunk
            if state:
                state.to("done")
        except Exception as e:  # the answer has begun: the download breaks off, and this says why
            why = volumexfer.docker_message(e) if isinstance(e, aiodocker.DockerError) else str(e) or type(e).__name__
            _backup_failed(name, engine_id, f"{why} The downloaded file isn't complete; don't keep it as a backup.", state)
            raise
        except BaseException:  # cancelled in the browser, or Pierside ends
            if state:
                state.to("failed", "The download was broken off, so the file isn't complete.")
            raise
        finally:  # also when the download is cancelled: the helper goes, the containers start again
            await asyncio.shield(asyncio.ensure_future(_end_backup(stack, docker, tunnel)))

    filename = f"{name}-{datetime.now().strftime('%Y%m%d-%H%M')}.tar" + (".gz" if gzip else "")
    return StreamingResponse(
        body(),
        media_type="application/gzip" if gzip else "application/x-tar",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


async def _end_backup(stack: AsyncExitStack, docker, tunnel) -> None:
    try:
        await stack.aclose()
    finally:
        await close_engine(docker, tunnel)


@router.delete("/{name}")
async def delete_volume(name: str, force: bool = False):
    busy.check_volume(engines.active_id, name)
    await helper.release_volume(name)
    await query_json(f"volumes/{name}", method="DELETE", params={"force": str(force).lower()})
    return {"ok": True}


def _fs_error(e: fsbrowse.FsError) -> HTTPException:
    return HTTPException(e.status, getattr(e, "detail", str(e)))


@router.get("/{name}/files")
async def list_files(name: str, path: str = "/"):
    try:
        async with helper.using(name) as cid:
            return await fsbrowse.list_dir(cid, helper.MOUNT, path, names=fsbrowse.numbers_only)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


@router.get("/{name}/search")
async def search_files(name: str, path: str, q: str):
    """Files and folders below `path` whose name contains `q`."""
    try:
        async with helper.using(name) as cid:
            return await fsbrowse.search_names(cid, helper.MOUNT, path, q, names=fsbrowse.numbers_only)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


@router.get("/{name}/file")
async def preview_file(name: str, path: str):
    try:
        async with helper.using(name) as cid:
            return await fsbrowse.read_preview(cid, helper.MOUNT, path)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


# ---- changing the contents (a separate, writable helper; browsing stays read-only) ------------------


def _changing(name: str):
    """The writable helper, for one change. Not while the volume is being replaced: the change would go with the old contents."""
    busy.check_volume(engines.active_id, name, change=True)
    return helper.using(name, writable=True)


async def _writable(name: str) -> str:
    busy.check_volume(engines.active_id, name, change=True)
    return await helper.helper_for(name, writable=True)


@router.post("/{name}/upload")
async def upload_file(name: str, request: Request, path: str, filename: str):
    """Raw file body into folder `path` (sent straight to the TCP port: vm.service can't carry binary)."""
    size = request.headers.get("content-length")
    if not size or not size.isdigit():
        raise HTTPException(411, "Content-Length is required")
    cid = await _writable(name)
    try:
        async with helper.lease(cid):
            owner = await fswrite.owner_of(cid, path, helper.MOUNT)
            target = await fswrite.upload(cid, path, filename, int(size), request.stream(), root=helper.MOUNT, owner=owner)
    except fsbrowse.FsError as e:
        raise _fs_error(e)
    return {"path": target[len(helper.MOUNT) :] or "/"}


class SaveFile(BaseModel):
    path: str
    content: str
    version: str | None = None  # as the preview gave it, "new" for a file made here: refused (409 `changed`) if it isn't that any more


@router.put("/{name}/file")
async def save_file(name: str, body: SaveFile):
    try:
        async with _changing(name) as cid:
            owner = await fswrite.owner_of(cid, posixpath.dirname(body.path) or "/", helper.MOUNT)
            return await fswrite.save_text(cid, body.path, body.content, root=helper.MOUNT, owner=owner, version=body.version)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


class PathBody(BaseModel):
    path: str


@router.post("/{name}/mkdir")
async def make_dir(name: str, body: PathBody):
    try:
        async with _changing(name) as cid:
            owner = await fswrite.owner_of(cid, posixpath.dirname(body.path) or "/", helper.MOUNT)
            return await fswrite.make_dir(cid, body.path, root=helper.MOUNT, owner=owner)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


@router.post("/{name}/delete")
async def delete_path(name: str, body: PathBody):
    try:
        async with _changing(name) as cid:
            return await fswrite.delete(cid, body.path, root=helper.MOUNT)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


class Chmod(BaseModel):
    path: str
    mode: str
    recursive: bool = False


@router.post("/{name}/chmod")
async def chmod_path(name: str, body: Chmod):
    try:
        async with _changing(name) as cid:
            return await fswrite.chmod(cid, body.path, body.mode, body.recursive, root=helper.MOUNT)
    except fsbrowse.FsError as e:
        raise _fs_error(e)


@router.get("/{name}/download")
async def download_file(name: str, path: str):
    """Binary download; used directly over the TCP port (vm.service can't carry binary)."""
    cid = await helper.helper_for(name)
    try:
        size = await fsbrowse.file_size(cid, helper.MOUNT, path)
    except fsbrowse.FsError as e:
        raise _fs_error(e)
    filename = posixpath.basename(path) or "download"
    # The lease keeps the helper while the file streams; Content-Length makes a short stream an error.
    return StreamingResponse(
        fsbrowse.at_most(helper.leased_stream(cid, fsbrowse.stream_file(cid, helper.MOUNT, path)), size),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}", "Content-Length": str(size)},
    )
