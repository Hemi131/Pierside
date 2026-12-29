"""WS /ws/containers/edit?id=...: apply the Edit dialog to one container on the active engine
(services/containeredit.py).

client -> {"type": "stop"}   while an image is pulled; answered by "stopped", or by the next phase when the pull had ended
          {"type": "apply", "wanted": form, "generation": str, "imageTag": the form's facts.imageTag, "keepOld": bool}   once
server -> {"type": "progress", "status": str, "layers": {...}}   pulling an image that isn't on the engine
          {"type": "phase", "phase": "applying" | "pulling" | "stopping" | "creating" | "starting" | "finishing"}
          {"type": "done", "id": the container's id now, "kept": old container's name | None, "mode": "none" | "live" | "recreate", "message": str}
          {"type": "stopped"}   the pull was stopped, nothing was changed
          {"type": "error", "message": str, "status": int, "form"?: GET /containers/{id}/edit as it is
           after a live change that may have been half done, so that the dialog can go on from there}

Closing the socket stops a pull; once the container is being replaced that goes on to the end
(services/recreate.py puts the old one back if the new one fails).
"""

import asyncio
import json

import aiodocker
from fastapi import APIRouter, WebSocket

from app.services import busy, containeredit as edit
from app.services.docker_client import get_docker
from app.services.engines import engines
from app.services.forwards import forwards
from app.services.notifications import notifications
from app.services.recreate import RecreateError, auto_removed, start
from app.ws.common import accept_authorized
from app.ws.logs import run_until_disconnect
from app.ws.pull import PullError, pull_with_progress

router = APIRouter()


def _record(engine_id: str, name: str, new_id: str | None, error: str | None, text: str = "") -> None:
    link = {"route": ["containers", new_id] if new_id else ["containers"], "engineId": engine_id, "name": name}
    if error:
        notifications.add("job", "error", "Edit failed", f"{name}: {error}", engine_id=engine_id, link=link, read=True)
    else:
        notifications.add("job", "success", "Container edited", text, engine_id=engine_id, link=link, read=True)


def _summary(fields: list[str]) -> str:
    return ", ".join(edit.LABELS[f] for f in fields)


@router.websocket("/ws/containers/edit")
async def ws_edit(ws: WebSocket):
    if not await accept_authorized(ws):
        return
    cid = (ws.query_params.get("id") or "").strip()
    engine_id = engines.active_id
    docker = get_docker()

    async def send(msg: dict) -> None:
        try:
            await ws.send_json(msg)
        except Exception:
            pass  # the dialog was closed; the work goes on

    async def fail(status: int, text: str, form: dict | None = None) -> None:
        await send({"type": "error", "status": status, "message": text, **({"form": form} if form else {})})

    pulling: asyncio.Task | None = None
    stopped = False

    def on_message(text: str) -> None:
        nonlocal stopped
        try:
            asked = json.loads(text) == {"type": "stop"}
        except ValueError:
            return
        if asked and pulling and not pulling.done():
            stopped = True
            pulling.cancel()

    async def run(request: dict) -> None:
        nonlocal pulling
        if request.get("type") != "apply":
            return await fail(400, "Expected an apply message")
        wanted = request.get("wanted") or {}
        try:
            info, image, current = await edit.load(docker, cid)
        except edit.EditError as e:
            return await fail(e.status, str(e))
        why = edit.refusal(info)
        if why:
            return await fail(409, why)
        if request.get("generation") != edit.generation(info):
            return await fail(409, "The container was changed since the dialog opened. Close it and open Edit again to see its settings now.")
        if request.get("imageTag", current["facts"]["imageTag"]) != current["facts"]["imageTag"]:
            return await fail(409, f"The image behind {current['image']} changed since the dialog opened. Close it and open Edit again.")
        try:
            edit.check_wanted(wanted)
        except edit.EditError as e:
            return await fail(e.status, str(e))
        p = edit.plan(current, wanted)
        old_name = current["name"]
        name = wanted["name"].strip()
        if p["mode"] == "none":
            return await send({"type": "done", "id": info["Id"], "kept": None, "mode": "none", "message": "Nothing was changed."})
        if p["mode"] == "live":
            try:
                busy.check_containers(engine_id, info["Id"])
            except busy.Busy as e:
                return await fail(e.status, str(e))
            await send({"type": "phase", "phase": "applying"})
            try:
                # Shielded: a closed dialog doesn't stop it halfway.
                await asyncio.shield(asyncio.ensure_future(edit.apply_live(docker, info, current, wanted)))
            except edit.EditError as e:
                _record(engine_id, old_name, info["Id"], str(e))
                try:
                    now, _, form = await edit.load(docker, info["Id"])
                    again = {"settings": form, "generation": edit.generation(now)}
                except Exception:  # gone or unreachable: then Edit has to be opened again
                    again = None
                return await fail(e.status, str(e), again)
            text = f"{name}: {_summary(p['live'])} changed without a restart."
            _record(engine_id, name, info["Id"], None, text)
            return await send({"type": "done", "id": info["Id"], "kept": None, "mode": "live", "message": text})

        why = auto_removed(info)
        if why:
            return await fail(409, why)
        # A recreate: the image first, when the engine doesn't have it.
        ref = wanted["image"].strip()
        if await edit.image_of(docker, ref) is None:
            await send({"type": "phase", "phase": "pulling"})
            try:
                pulling = asyncio.ensure_future(pull_with_progress(ref, ws.send_json, docker=docker, engine_id=engine_id))
                await pulling
            except asyncio.CancelledError:
                if not stopped:
                    raise
                return await send({"type": "stopped"})
            except PullError as e:
                _record(engine_id, old_name, info["Id"], f"pulling {ref} failed: {e}")
                return await fail(502, f"Pulling {ref} failed: {e}. Nothing was changed.")
            await send({"type": "phase", "phase": "applying"})  # from here on it can't be stopped
            info, image, current = await edit.load(docker, cid)  # as it is now, after the wait
            if request.get("generation") != edit.generation(info):
                return await fail(409, "The container was changed while the image was pulled. Nothing was changed; open Edit again.")

        def phase(name: str) -> None:
            asyncio.ensure_future(send({"type": "phase", "phase": name}))

        async def replace(own: aiodocker.Docker):
            from app.routers.images import host_path  # late: the router imports a lot

            try:
                done = await edit.apply_recreate(
                    own, info, image, current, wanted, bool(request.get("keepOld")), host_path=host_path, on_phase=phase, engine=engine_id,
                    on_created=lambda old, new: forwards.retarget(engine_id, old, new, name if old == info["Id"] else None),
                )
            except (edit.EditError, RecreateError) as e:
                _record(engine_id, old_name, info["Id"], edit.message(e))
                raise
            kept = f" The old container was kept, stopped, as {done.kept}." if done.kept else ""
            _record(engine_id, name, done.id, None, f"{name} was recreated with the new {_summary(p['changed'])}.{kept}{done.note()}")
            return done

        # Once started, the replacement goes on to the end, also when the dialog is closed or the engine switched.
        try:
            done = await asyncio.shield(start(engine_id, info["Id"], replace))
        except edit.EditError as e:
            return await fail(e.status, str(e))
        except RecreateError as e:
            return await fail(500, str(e))
        kept = f" The old container was kept, stopped, as {done.kept}." if done.kept else ""
        await send({"type": "done", "id": done.id, "kept": done.kept, "mode": "recreate", "message": f"{name} was recreated with the new {_summary(p['changed'])}.{kept}{done.note()}"})
        await asyncio.sleep(0.2)

    try:
        request = await ws.receive_json()  # before run_until_disconnect, which reads the rest
        await run_until_disconnect(ws, run(request), on_message=on_message)
    except Exception as e:
        await send({"type": "error", "status": 500, "message": str(e) or type(e).__name__})
    finally:
        try:
            await ws.close()
        except Exception:
            pass
