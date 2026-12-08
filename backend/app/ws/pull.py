"""WS /ws/images/pull?ref=...: pull with progress.

server -> {"type": "progress", "status": str, "layers": {id: {"status", "current", "total"}}}   (throttled)
          {"type": "done", "status": str} | {"type": "error", "message": str}
"""

import asyncio
import time

from fastapi import APIRouter, WebSocket

from app.routers.images import split_ref
from app.services.docker_client import stream_json_lines
from app.services.engines import engines
from app.services.notifications import notifications
from app.ws.common import accept_authorized
from app.ws.logs import run_until_disconnect

router = APIRouter()


class PullError(Exception):
    """The engine's pull failed; the message is the engine's."""


async def pull_with_progress(ref: str, send, docker=None) -> str:
    """Pull on the active engine (or `docker`), sending {"type": "progress", "status", "layers"}
    messages (throttled); returns the last status. Raises PullError."""
    repo, tag = split_ref(ref)
    params = {"fromImage": ref} if tag == "<digest>" else {"fromImage": repo, "tag": tag}
    layers: dict[str, dict] = {}
    status = ""
    last_sent = 0.0
    # POST images/create streams JSON progress lines.
    async for ev in stream_json_lines("images/create", params=params, method="POST", docker=docker):
        if "error" in ev:
            raise PullError(ev.get("error") or "the pull failed")
        lid = ev.get("id")
        detail = ev.get("progressDetail") or {}
        if lid and lid != tag and ev.get("status") not in (None, "Pulling from " + repo):
            layer = layers.setdefault(lid, {"status": "", "current": 0, "total": 0})
            layer["status"] = ev.get("status", "")
            if detail.get("total"):
                layer["current"], layer["total"] = detail.get("current", 0), detail["total"]
            if layer["status"] in ("Pull complete", "Already exists", "Download complete") and layer["total"]:
                layer["current"] = layer["total"]
        else:
            status = ev.get("status", status)
        now = time.monotonic()
        if now - last_sent > 0.15:
            last_sent = now
            await send({"type": "progress", "status": status, "layers": layers})
    await send({"type": "progress", "status": status, "layers": layers})
    return status


def _record(ref: str, engine_id: str, error: str | None) -> None:
    """The pull's result in the notification center, read: the pull dialog is open until it ends
    (closing it stops the pull)."""
    link = {"route": ["images"], "engineId": engine_id}
    if error:
        notifications.add("job", "error", "Pull failed", f"{ref}: {error}", engine_id=engine_id, link=link, read=True)
    else:
        notifications.add("job", "success", "Image pulled", f"{ref} was pulled.", engine_id=engine_id, link=link, read=True)


@router.websocket("/ws/images/pull")
async def ws_pull(ws: WebSocket):
    if not await accept_authorized(ws):
        return
    ref = (ws.query_params.get("ref") or "").strip()
    if not ref:
        await ws.send_json({"type": "error", "message": "No image reference given"})
        await ws.close()
        return
    engine_id = engines.active_id

    async def pull():
        try:
            status = await pull_with_progress(ref, ws.send_json)
        except PullError as e:
            _record(ref, engine_id, str(e))
            await ws.send_json({"type": "error", "message": str(e)})
            return
        _record(ref, engine_id, None)
        await ws.send_json({"type": "done", "status": status})
        await asyncio.sleep(0.2)

    try:
        await run_until_disconnect(ws, pull())
    except Exception as e:
        _record(ref, engine_id, str(e) or type(e).__name__)
        try:
            await ws.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
