import posixpath
from typing import Literal
from urllib.parse import quote

import aiodocker
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.services import containers as svc
from app.services import busy, containeredit, debughelper, fsbrowse, fswrite, snapshot
from app.services.conflicts import safe_start
from app.services.docker_client import get_docker, query_json
from app.services.engines import engines
from app.services.runcmd import docker_run_command

router = APIRouter(prefix="/containers", tags=["containers"])

Action = Literal["start", "stop", "restart", "pause", "unpause", "kill"]


@router.get("")
async def list_containers(all: bool = True):
    return await svc.list_containers(all=all)


@router.get("/{cid}")
async def inspect_container(cid: str):
    return await query_json(f"containers/{cid}/json")


@router.get("/{cid}/run-command")
async def run_command(cid: str, shell: Literal["sh", "powershell"] = "sh"):
    return {"command": await docker_run_command(cid, shell=shell)}


@router.get("/{cid}/edit")
async def edit_form(cid: str):
    """The Edit dialog's form (services/containeredit.py) and the fingerprint an edit must name."""
    try:
        info, _, form = await containeredit.load(get_docker(), cid)
    except containeredit.EditError as e:
        raise HTTPException(e.status, str(e))
    return {"settings": form, "generation": containeredit.generation(info)}


@router.get("/{cid}/changes")
async def layer_changes(cid: str):
    """Files changed in the container's own layer (outside its mounts): what a recreate loses."""
    info = await query_json(f"containers/{cid}/json")
    found = await query_json(f"containers/{info['Id']}/changes")
    return containeredit.layer_changes(info, found)


@router.get("/{cid}/sharers")
async def network_sharers(cid: str):
    """Containers that use this one's network, PID or IPC namespace, and those that use theirs: a recreate must recreate them too."""
    info = await query_json(f"containers/{cid}/json")
    return {"sharers": [{k: s[k] for k in ("name", "running", "how", "why", "through", "project", "service")} for s in await containeredit.sharers(get_docker(), info["Id"])]}


class RenameBody(BaseModel):
    name: str


@router.post("/{cid}/rename")
async def rename_container(cid: str, body: RenameBody):
    busy.check_containers(engines.active_id, cid)
    try:
        return {"name": await containeredit.rename(get_docker(), cid, body.name)}
    except containeredit.EditError as e:
        raise HTTPException(e.status, str(e))


async def _state(cid: str) -> dict:
    """The container's inspect for a Files action: paused is refused; a running one is reached directly
    (its snapshot route, if any, dropped), a stopped one through its snapshot (services/snapshot.py)."""
    info = await query_json(f"containers/{cid}/json")
    state = info.get("State") or {}
    if state.get("Paused"):
        raise HTTPException(409, "The container is paused. Resume it to work with its files.")
    if state.get("Running"):
        snapshot.unroute(cid)
    elif state.get("Status") not in snapshot.STOPPED:
        raise HTTPException(409, f"The container is {state.get('Status') or 'not running'}; its files can't be browsed now.")
    return info


def _stopped(info: dict) -> bool:
    return not (info.get("State") or {}).get("Running")


def _snapshot_http(e: snapshot.SnapshotError) -> HTTPException:
    return HTTPException(e.status, str(e))


def _fs_http(e: fsbrowse.FsError) -> HTTPException:
    return HTTPException(e.status, getattr(e, "detail", str(e)))


def _no_shell(e: Exception) -> bool:
    """Whether a Files action failed because the container has no shell (or no find / stat)."""
    if isinstance(e, fsbrowse.FsError):
        return e.status == 501 and str(e) == fsbrowse.NO_SHELL
    if isinstance(e, aiodocker.DockerError):
        msg = (e.message.get("message") if isinstance(e.message, dict) else str(e.message)) or ""
        return fsbrowse.lacks_shell(msg) or "executable file not found" in msg or "no such file" in msg.lower()
    return False


async def _fs_call(cid: str, coro_fn, written: str | None = None):
    """Run a Files action. A stopped container is read through its snapshot, and a change (`written`:
    the path it changes) is made there and copied into the container
    (services/snapshot.py). A running container without a shell is routed through the debug helper
    (services/debughelper.py) and the action is tried once more there; nothing of an upload's body has
    been read by then (the first exec is the probe)."""
    info = await _state(cid)
    if _stopped(info):
        try:
            if written is None:
                return await snapshot.files_call(cid, coro_fn, info)
            return await snapshot.files_write(cid, coro_fn, written, info)
        except fsbrowse.FsError as e:
            raise _fs_http(e)
        except snapshot.SnapshotError as e:
            raise _snapshot_http(e)
        except debughelper.Unavailable as e:
            raise HTTPException(e.status, str(e))
    try:
        try:
            return await coro_fn()
        except (fsbrowse.FsError, aiodocker.DockerError) as e:
            if debughelper.routed(cid) or not _no_shell(e):
                raise
        try:
            await debughelper.route(cid)
        except debughelper.Unavailable as e:
            raise HTTPException(e.status, f"This container has no shell, and Pierside's helper can't reach its files: {e}")
        return await coro_fn()
    except fsbrowse.FsError as e:
        raise _fs_http(e)
    except debughelper.Unavailable as e:
        raise HTTPException(e.status, str(e))
    except aiodocker.DockerError as e:
        if _no_shell(e):
            raise HTTPException(501, fsbrowse.NO_SHELL)
        raise


def _via(cid: str, result: dict) -> dict:
    """Marks what the debug helper or a snapshot answered, so the Files tab can say how its files are
    reached (and, for a snapshot, what it can't do there)."""
    if snapshot.routed(cid):
        result["via"] = "snapshot"
        result["cannot"] = snapshot.CANNOT
    elif debughelper.routed(cid):
        result["via"] = "helper"
    return result


@router.get("/{cid}/files")
async def container_files(cid: str, path: str = "/"):
    return _via(cid, await _fs_call(cid, lambda: fsbrowse.list_dir(cid, "/", path)))


@router.get("/{cid}/search")
async def search_files(cid: str, path: str, q: str):
    """Files and folders below `path` whose name contains `q`."""
    return _via(cid, await _fs_call(cid, lambda: fsbrowse.search_names(cid, "/", path, q)))


@router.get("/{cid}/file")
async def container_file(cid: str, path: str):
    return _via(cid, await _fs_call(cid, lambda: fsbrowse.read_preview(cid, "/", path)))


@router.get("/{cid}/download")
async def container_download(cid: str, path: str):
    size = await _fs_call(cid, lambda: fsbrowse.file_size(cid, "/", path))
    filename = posixpath.basename(path) or "download"
    return StreamingResponse(
        fsbrowse.at_most(fsbrowse.stream_file(cid, "/", path), size),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}", "Content-Length": str(size)},
    )


@router.post("/{cid}/upload")
async def container_upload(cid: str, request: Request, path: str, name: str):
    """Raw file body into directory `path` (sent straight to the TCP port: vm.service can't carry binary)."""
    size = request.headers.get("content-length")
    if not size or not size.isdigit():
        raise HTTPException(411, "Content-Length is required")
    target = await _fs_call(cid, lambda: fswrite.upload(cid, path, name, int(size), request.stream()), posixpath.join(path, name.strip()))
    return {"path": target}


class SaveFile(BaseModel):
    path: str
    content: str
    version: str | None = None  # as the preview gave it, "new" for a file made here: refused (409 `changed`) if it isn't that any more


@router.put("/{cid}/file")
async def container_save_file(cid: str, body: SaveFile):
    return await _fs_call(cid, lambda: fswrite.save_text(cid, body.path, body.content, version=body.version), body.path)


class MakeDir(BaseModel):
    path: str


@router.post("/{cid}/mkdir")
async def container_mkdir(cid: str, body: MakeDir):
    return await _fs_call(cid, lambda: fswrite.make_dir(cid, body.path), body.path)


@router.post("/{cid}/delete")
async def container_delete_path(cid: str, body: MakeDir):
    if _stopped(await _state(cid)):
        raise HTTPException(409, "Docker can't delete files in a stopped container. Start it to delete this.")
    return await _fs_call(cid, lambda: fswrite.delete(cid, body.path))


class Chmod(BaseModel):
    path: str
    mode: str
    recursive: bool = False


@router.post("/{cid}/chmod")
async def container_chmod(cid: str, body: Chmod):
    if body.recursive and _stopped(await _state(cid)):
        raise HTTPException(409, "In a stopped container permissions can be changed one entry at a time. Start it to change a whole folder.")
    return await _fs_call(cid, lambda: fswrite.chmod(cid, body.path, body.mode, body.recursive), body.path)


# ---- snapshot shells (services/snapshot.py): their changes, written back into the stopped container ----


@router.get("/{cid}/snapshot-size")
async def snapshot_size(cid: str):
    """How much a snapshot copies (the container's own changes), so the UI can ask first when it is large."""
    info = await query_json(f"containers/{cid}/json", params={"size": "1"})
    size = info.get("SizeRw")
    return {"sizeRw": size, "large": isinstance(size, int) and size > snapshot.LARGE_BYTES}


async def _full(cid: str) -> str:
    return (await query_json(f"containers/{cid}/json"))["Id"]


async def _described(shell: snapshot.Shell) -> dict:
    item = shell.describe()
    try:
        await snapshot.current(shell.snap)
        item["valid"], item["changes"] = True, await snapshot.changes(shell)
    except snapshot.SnapshotError as e:
        item["valid"], item["reason"] = False, str(e)
        try:
            item["changes"] = await snapshot.changes(shell)
        except aiodocker.DockerError:
            item["changes"] = []
    return item


@router.get("/{cid}/snapshots")
async def list_snapshots(cid: str):
    """This container's snapshot shells: open ones, and ended ones kept with changes not written back."""
    return {"snapshots": [await _described(s) for s in snapshot.of_container(await _full(cid))]}


@router.get("/{cid}/snapshots/{sid}")
async def get_snapshot(cid: str, sid: str):
    try:
        return await _described(snapshot.get(sid, await _full(cid)))
    except snapshot.SnapshotError as e:
        raise _snapshot_http(e)


class Apply(BaseModel):
    paths: list[str]


@router.post("/{cid}/snapshots/{sid}/apply")
async def apply_snapshot(cid: str, sid: str, body: Apply):
    """Write the chosen changes of a snapshot shell into the container, if it hasn't run since."""
    try:
        return await snapshot.apply(snapshot.get(sid, await _full(cid)), body.paths)
    except snapshot.SnapshotError as e:
        raise _snapshot_http(e)


@router.delete("/{cid}/snapshots/{sid}")
async def discard_snapshot(cid: str, sid: str, leaving: bool = False):
    """Remove a snapshot and its changes. `leaving`: the UI is leaving its shell, whose socket may not
    have ended here yet; that session ends with the snapshot."""
    try:
        shell = snapshot.get(sid, await _full(cid))
    except snapshot.SnapshotError:
        return {"ok": True}
    if shell.attached and not leaving:
        raise HTTPException(409, "Its shell is still open; close the shell first.")
    await snapshot.close(sid)
    return {"ok": True}


@router.post("/{cid}/{action}")
async def container_action(cid: str, action: Action):
    busy.check_containers(engines.active_id, cid)
    try:
        if action in ("start", "restart"):
            await safe_start(cid, action)
        else:
            await query_json(f"containers/{cid}/{action}", method="POST")
    finally:
        svc.invalidate(cid)
    return {"ok": True}


@router.delete("/{cid}")
async def remove_container(cid: str, force: bool = True, volumes: bool = False):
    busy.check_containers(engines.active_id, cid)
    await query_json(f"containers/{cid}", method="DELETE", params={"force": str(force).lower(), "v": str(volumes).lower()})
    svc.invalidate(cid)
    return {"ok": True}
