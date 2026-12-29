"""WS /ws/containers/update?id=...: Pull & recreate one container (not a Compose one: the UI runs
compose for those), on the active engine.

server -> {"type": "progress", "status": str, "layers": {...}}   the pull, as /ws/images/pull sends it
          {"type": "recreating"}                                  the pull is done, the container is being replaced
          {"type": "done", "id": new id | None, "message": str}  None: the image was already the newest, nothing recreated
          {"type": "error", "message": str}

Closing the socket stops the pull; once the container is being replaced that goes on to the end
(services/recreate.py puts the old one back if the new one fails).
"""

import asyncio

import aiodocker
from fastapi import APIRouter, WebSocket

from app.services import imageupdates, registry
from app.services.docker_client import get_docker
from app.services.engines import engines
from app.services.forwards import forwards
from app.services.notifications import notifications
from app.services.recreate import SWARM_TASK_LABEL, RecreateError, auto_removed, platform_of, recreate, start
from app.ws.common import accept_authorized
from app.ws.logs import run_until_disconnect
from app.ws.pull import PullError, pull_with_progress

router = APIRouter()

COMPOSE_LABEL = "com.docker.compose.project"


def refusal(info: dict) -> str | None:
    """Why this container can't be updated here, or None."""
    from app.services.mcp_tools import _protected_labels  # late: the tools module is large

    config = info.get("Config") or {}
    labels = config.get("Labels") or {}
    name = (info.get("Name") or "").lstrip("/")
    if _protected_labels(labels, name):
        return "Pierside doesn't recreate its own, extensions' or Kubernetes' containers."
    if labels.get(SWARM_TASK_LABEL):
        return "This container is a Swarm task; update its service instead."
    if labels.get(COMPOSE_LABEL):
        return "This container belongs to a Compose project; update it through Compose."
    ref = registry.parse_ref(config.get("Image") or "")
    if ref is None:
        return "This container was created from an image id, not a name with a tag."
    if ref.digest:
        return "This container's image is pinned by its digest."
    return auto_removed(info)  # before the pull, not after it


def _record(engine_id: str, name: str, ref: str, new_id: str | None, error: str | None, note: str = "") -> None:
    link = {"route": ["containers", new_id] if new_id else ["containers"], "engineId": engine_id, "name": name}
    if error:
        notifications.add("job", "error", "Update failed", f"{name}: {error}", engine_id=engine_id, link=link, read=True)
    elif new_id:
        notifications.add("job", "success", "Container updated", f"{name} was recreated from the newest {ref}.{note}", engine_id=engine_id, link=link, read=True)


@router.websocket("/ws/containers/update")
async def ws_update(ws: WebSocket):
    if not await accept_authorized(ws):
        return
    cid = (ws.query_params.get("id") or "").strip()
    engine_id = engines.active_id
    docker = get_docker()
    try:
        info = await docker._query_json(f"containers/{cid}/json")
    except aiodocker.DockerError as e:
        await ws.send_json({"type": "error", "message": "No such container" if e.status == 404 else str(e)})
        await ws.close()
        return
    why = refusal(info)
    if why:
        await ws.send_json({"type": "error", "message": why})
        await ws.close()
        return
    name = info["Name"].lstrip("/")
    ref = info["Config"]["Image"]

    async def run():
        nonlocal info, name
        try:
            await pull_with_progress(ref, ws.send_json, docker=docker, engine_id=engine_id, platform=await platform_of(docker, info))
        except PullError as e:
            _record(engine_id, name, ref, None, f"the pull failed: {e}")
            await ws.send_json({"type": "error", "message": f"The pull failed: {e}"})
            return
        try:
            tag_image = await docker._query_json(f"images/{ref}/json")
        except aiodocker.DockerError:
            tag_image = {}
        # As it is now: it can have been renamed, edited or deleted while the image was pulled.
        problem = None
        try:
            info = await docker._query_json(f"containers/{info['Id']}/json")
            name = info["Name"].lstrip("/")
            problem = refusal(info) or (f"it was changed to {info['Config']['Image']} while {ref} was pulled" if info["Config"]["Image"] != ref else None)
        except aiodocker.DockerError as e:
            problem = "the container was deleted while the image was pulled" if e.status == 404 else str(e.message)
        if problem:
            _record(engine_id, name, ref, None, problem)
            await ws.send_json({"type": "error", "message": f"{name} wasn't recreated: {problem}"})
            return
        if tag_image.get("Id") == info.get("Image"):
            await ws.send_json({"type": "done", "id": None, "message": f"{name} already runs the newest {ref}; nothing was recreated."})
            imageupdates.recreated(engine_id, ref)
            return
        await ws.send_json({"type": "recreating"})

        async def replace(own: aiodocker.Docker):
            try:
                done = await recreate(own, info, on_created=lambda old, new: forwards.retarget(engine_id, old, new), engine=engine_id)
            except RecreateError as e:
                _record(engine_id, name, ref, None, str(e))
                raise
            _record(engine_id, name, ref, done.id, None, done.note())
            imageupdates.recreated(engine_id, ref)
            return done

        # Once started, the replacement goes on to the end, also when the dialog is closed or the engine switched.
        try:
            done = await asyncio.shield(start(engine_id, info["Id"], replace))
        except RecreateError as e:
            await ws.send_json({"type": "error", "message": str(e)})
            return
        await ws.send_json({"type": "done", "id": done.id, "message": f"{name} was recreated from the newest {ref}.{done.note()}"})
        await asyncio.sleep(0.2)

    try:
        await run_until_disconnect(ws, run())
    except Exception as e:
        try:
            await ws.send_json({"type": "error", "message": str(e) or type(e).__name__})
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
