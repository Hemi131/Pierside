"""WS /ws/images/pull?ref=...: pull with progress.

server -> {"type": "progress", "status": str, "layers": {id: {"status", "current", "total"}}}   (throttled)
          {"type": "done", "status": str} | {"type": "error", "message": str}
"""

import asyncio
import time

import aiodocker
from fastapi import APIRouter, WebSocket

from app.routers.images import split_ref
from app.services import credentials, registry
from app.services.credentials import helper_key
from app.services.docker_client import get_docker, stream_json_lines
from app.services.engines import LOCAL_ID, engines
from app.services.notifications import notifications
from app.ws.common import accept_authorized
from app.ws.logs import run_until_disconnect

router = APIRouter()


class PullError(Exception):
    """The engine's pull failed; the message is the engine's."""


_AUTH_ERROR = credentials.AUTH_ERROR
LOGIN_WAIT_S = 20  # how long a pull waits for the user's / server's docker login


async def _pull_once(ref: str, send, docker, auth: str | None, platform: str | None = None) -> str:
    repo, tag = split_ref(ref)
    params = {"fromImage": ref} if tag == "<digest>" else {"fromImage": repo, "tag": tag}
    if platform:
        params["platform"] = platform
    layers: dict[str, dict] = {}
    status = ""
    last_sent = 0.0
    # The login goes to the engine for this one pull only (X-Registry-Auth), never stored.
    headers = {"X-Registry-Auth": auth} if auth else None
    # POST images/create streams JSON progress lines.
    try:
        async for ev in stream_json_lines("images/create", params=params, method="POST", docker=docker, headers=headers):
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
    except aiodocker.DockerError as e:
        # A registry that wants a login: the engine answers the request itself with an error (500), not in the stream.
        raise PullError(str(e.message)) from None
    await send({"type": "progress", "status": status, "layers": layers})
    return status


def login_hint(engine_id: str, server: str) -> str:
    """Why a pull that wanted a login had none, for the error text."""
    where = "on this computer" if engine_id == LOCAL_ID else "on the server"
    why = credentials.reason(engine_id, server)
    if why == credentials.LOGINS_OFF:
        return " (Pierside doesn't use your docker logins: switched off in About)"
    if why == credentials.NO_HOST:
        return " (this window can't read your docker logins; use Pierside's app or the extension)"
    if why == credentials.AUTH_FAILED:
        return f" (your docker login for {server} {where} was refused)"
    if why == credentials.NO_LOGIN:
        return f" (no docker login for {server} {where}: docker login {server})"
    return ""


async def pull_with_progress(ref: str, send, docker=None, engine_id: str | None = None, platform: str | None = None) -> str:
    """Pull on the active engine (or `docker`, the engine `engine_id`), sending {"type": "progress",
    "status", "layers"} messages (throttled); returns the last status. Raises PullError. `platform`: only when it
    isn't the engine's own (recreate.platform_of).

    With the engine's docker login (services/credentials.py) when one is known; when the registry
    wants one, asks for it (LOGIN_WAIT_S) and tries once more."""
    engine_id = engine_id or engines.active_id
    parsed = registry.parse_ref(ref)
    server = credentials.server_of(parsed) if parsed else None
    cred = credentials.cached(engine_id, server) if server else None
    try:
        return await _pull_once(ref, send, docker, cred.engine_auth(helper_key(server)) if cred and server else None, platform)
    except PullError as e:
        if not server or not _AUTH_ERROR.search(str(e)):
            raise
        if cred is not None:
            credentials.refused(engine_id, server, cred)
        if not credentials.use_logins():
            raise PullError(str(e) + login_hint(engine_id, server)) from None
        await send({"type": "progress", "status": f"Reading your docker login for {server}…", "layers": {}})
        fresh = await credentials.get(engine_id, server, wait=LOGIN_WAIT_S)
        if fresh is None:
            raise PullError(str(e) + login_hint(engine_id, server)) from None
    try:
        return await _pull_once(ref, send, docker, fresh.engine_auth(helper_key(server)), platform)
    except PullError as e:
        if _AUTH_ERROR.search(str(e)):
            credentials.refused(engine_id, server, fresh)
            raise PullError(f"{e} (your docker login for {server} was refused)") from None
        raise


async def pull_here(ref: str, send) -> str:
    """pull_with_progress on the engine that is active now. Another window can switch meanwhile, which closes this
    engine's client: the pull ends then, and its second try with a login never goes to the other engine."""
    engine_id, docker = engines.active_id, get_docker()
    try:
        return await pull_with_progress(ref, send, docker, engine_id)
    except Exception:
        if engines.active_id != engine_id:
            raise PullError("Pierside was switched to another engine meanwhile, which ended this pull") from None
        if get_docker() is not docker:
            raise PullError("Pierside connected to this engine anew meanwhile, which ended this pull") from None
        raise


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
            status = await pull_here(ref, ws.send_json)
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
