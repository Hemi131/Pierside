import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

import aiodocker
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import WS_TOKEN, public_port
from app.security import DEV_ORIGINS
from app.routers import downloads as downloads_router
from app.routers import commands, compose, glance, hostperf, containers, imageupdates as imageupdates_router, engines as engines_router, forwards as forwards_router, hostdisk, hostfs, images, mcp, networks, notifications as notifications_router, projects, scans, standalone, swarm, system, volumes
from app.services import hostenv, scanjobs, scanner, scanstore, volumecopy, volumexfer
from app.services.docker_client import close_docker, get_docker
from app.services.engines import LOCAL_URL, engines
from app.services.hub import hub
from app.services.forwards import forwards
from app.services.selfport import discover_public_port
from app.services.helper import remove_all_helpers
from app.services.mcp_access import clients as mcp_clients
from app.services.mcp_scripts import remove_sandboxes
from app.services.notifications import notifications
from app.services.updates import start_image_cleanup
from app.services.watch import watch
from app.ws import events, exec as exec_ws, hostshell, logs, pull, stats, update as update_ws

log = logging.getLogger("pierside")


async def _sweep_scans() -> None:
    try:
        async with aiodocker.Docker(url=LOCAL_URL) as docker:
            await scanner.sweep(docker)
            await volumexfer.sweep(docker)  # volume backup / copy helpers, the same way
    except Exception as e:  # never hold up startup or shutdown for this
        log.debug("can't sweep scanner containers: %s", e)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await discover_public_port()
    await hostenv.detect_local_engine()  # names the local engine before anything lists it
    await engines.startup()
    await forwards.startup()
    await remove_all_helpers()  # stale helpers from a previous run
    await remove_sandboxes()  # script sandboxes (on the local engine, whatever engine is active)
    await _sweep_scans()  # scanner containers of a scan cut short (SSH engines: before their first scan)
    await asyncio.to_thread(scanstore.prune)
    start_image_cleanup()  # images left behind by earlier versions
    watch.start()
    yield
    await watch.stop()
    await scanjobs.shutdown()
    await volumecopy.shutdown()
    await hub.shutdown()
    await forwards.shutdown()
    await mcp_clients.shutdown()
    await remove_all_helpers()
    await remove_sandboxes()
    await _sweep_scans()
    notifications.flush()
    await close_docker()


app = FastAPI(title="Pierside backend", lifespan=lifespan)
# CORS for the Vite dev server, and for the extension frame (hostenv.ORIGIN_PREFIXES) when it calls the TCP port
# directly (downloads, uploads) and must read the response. Every request still needs the token (security.py).
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(DEV_ORIGINS),
    allow_origin_regex=hostenv.origin_regex(),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(aiodocker.DockerError)
async def docker_error_handler(_req: Request, exc: aiodocker.DockerError):
    msg = exc.message.get("message") if isinstance(exc.message, dict) else str(exc.message)
    return JSONResponse(status_code=exc.status if 400 <= exc.status < 600 else 500, content={"detail": msg})


@app.exception_handler(OSError)
async def engine_unreachable_handler(_req: Request, exc: OSError):
    return JSONResponse(status_code=503, content={"detail": f"Docker engine unreachable: {exc}"})


@app.get("/health")
async def health():
    try:
        version = await get_docker().version()
        return {"ok": True, "engine": version.get("Version"), "os": version.get("Os")}
    except Exception as e:  # docker socket missing / wrong engine
        return {"ok": False, "error": str(e)}


@app.get("/ws-info")
async def ws_info():
    return {"port": public_port(), "token": WS_TOKEN}


_diag_reports: list[dict] = []


MAX_DIAG_BYTES = 16 * 1024


@app.post("/diag")
async def diag_report(request: Request):
    """Diagnostics sink: the UI posts here so results can be read from the host (ui/src/diagnostics.ts).
    It needs no token (errors can come before the UI has one), so its size is capped: the socket door
    is reachable from the LAN."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_DIAG_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Report too large"})
    try:
        report = json.loads(body or b"{}")
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "Not JSON"})
    _diag_reports.append(report if isinstance(report, dict) else {"report": report})
    del _diag_reports[:-50]
    return {"ok": True}


@app.get("/diag")
async def diag_reports():
    return _diag_reports


app.include_router(containers.router)
app.include_router(projects.router)
app.include_router(compose.router)
app.include_router(forwards_router.router)
app.include_router(volumes.router)
app.include_router(downloads_router.router)
app.include_router(hostfs.router)
app.include_router(hostdisk.router)
app.include_router(networks.router)
app.include_router(system.router)
app.include_router(images.router)
app.include_router(scans.router)
app.include_router(swarm.router)
app.include_router(engines_router.router)
app.include_router(standalone.router)
app.include_router(commands.router)
app.include_router(glance.router)
app.include_router(imageupdates_router.router)
app.include_router(notifications_router.router)
app.include_router(hostperf.router)
app.include_router(mcp.router)
app.include_router(mcp.admin)

# Standalone window: the same UI build Rancher loads, served at /app/ (see routers/standalone.py).
UI_DIR = os.environ.get("PIERSIDE_UI_DIR", "/ui")
if os.path.isdir(UI_DIR):
    app.mount("/app", StaticFiles(directory=UI_DIR, html=True), name="app")
app.include_router(events.router)
app.include_router(logs.router)
app.include_router(exec_ws.router)
app.include_router(hostshell.router)
app.include_router(pull.router)
app.include_router(update_ws.router)
app.include_router(stats.router)
