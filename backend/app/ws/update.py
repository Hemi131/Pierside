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
from app.services.recreate import SWARM_TASK_LABEL, RecreateError, recreate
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
    return None


def _record(engine_id: str, name: str, ref: str, new_id: str | None, error: str | None) -> None:
    link = {"route": ["containers", new_id] if new_id else ["containers"], "engineId": engine_id, "name": name}
    if error:
        notifications.add("job", "error", "Update failed", f"{name}: {error}", engine_id=engine_id, link=link, read=True)
    elif new_id:
        notifications.add("job", "success", "Container updated", f"{name} was recreated from the newest {ref}.", engine_id=engine_id, link=link, read=True)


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

    async def replace() -> str:
        try:
            new_id = await recreate(docker, info, on_created=lambda old, new: forwards.retarget(engine_id, old, new))
        except (RecreateError, aiodocker.DockerError) as e:
            message = str(e) if isinstance(e, RecreateError) else str(e.message)
            _record(engine_id, name, ref, None, message)
            raise
        _record(engine_id, name, ref, new_id, None)
        imageupdates.recreated(engine_id, ref)
        return new_id

    async def run():
        try:
            await pull_with_progress(ref, ws.send_json, docker=docker, engine_id=engine_id)
        except PullError as e:
            _record(engine_id, name, ref, None, f"the pull failed: {e}")
            await ws.send_json({"type": "error", "message": f"The pull failed: {e}"})
            return
        try:
            tag_image = await docker._query_json(f"images/{ref}/json")
        except aiodocker.DockerError:
            tag_image = {}
        if tag_image.get("Id") == info.get("Image"):
            await ws.send_json({"type": "done", "id": None, "message": f"{name} already runs the newest {ref}; nothing was recreated."})
            imageupdates.recreated(engine_id, ref)
            return
        await ws.send_json({"type": "recreating"})
        # Once started, the replacement goes on to the end even if the dialog is closed.
        task = asyncio.ensure_future(replace())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # read even when nobody waits any more
        try:
            new_id = await asyncio.shield(task)
        except (RecreateError, aiodocker.DockerError) as e:
            await ws.send_json({"type": "error", "message": str(e) if isinstance(e, RecreateError) else str(e.message)})
            return
        await ws.send_json({"type": "done", "id": new_id, "message": f"{name} was recreated from the newest {ref}."})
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
