import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

import aiodocker
import aiohttp
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import timing
from app.config import WS_TOKEN, public_port
from app.security import DEV_ORIGINS
from app.routers import downloads as downloads_router
from app.routers import builds as builds_router, commands, compose, glance, hostperf, containers, imageupdates as imageupdates_router, engines as engines_router, forwards as forwards_router, hostdisk, hostfs, images, mcp, networks, notifications as notifications_router, projects, registries, scans, settingsxfer as settingsxfer_router, standalone, swarm, system, volumes
from app.services import busy, hostenv, pageengine, recreate, scanjobs, scanner, scanstore, snapshot, volumecopy, volumexfer
from app.services.docker_client import POOL_WAIT_S, close_docker, get_docker
from app.services.engines import LOCAL_URL, NeedsSignIn, engines
from app.services.hub import hub
from app.services.forwards import forwards
from app.services.selfport import discover_public_port
from app.services.helper import remove_all_helpers, stale_helpers
from app.services.mcp_access import clients as mcp_clients
from app.services.mcp_scripts import remove_sandboxes, stale_sandboxes
from app.services.notifications import notifications
from app.services.updates import note_version, start_image_cleanup
from app.services.watch import watch
from app.ws import edit as edit_ws, events, exec as exec_ws, hostshell, logs, pull, stats, update as update_ws

log = logging.getLogger("pierside")


async def _sweep_scans() -> None:
    try:
        async with aiodocker.Docker(url=LOCAL_URL) as docker:
            await scanner.sweep(docker)
            await volumexfer.sweep(docker)  # volume backup / copy helpers, the same way
    except Exception as e:  # never hold up startup or shutdown for this
        log.debug("can't sweep scanner containers: %s", e)


# ---- startup clean-up ------------------------------------------------------------------------------
# What a previous run left behind is listed before the backend serves (a few quick list calls), and
# removed afterwards in the background, so the first answer doesn't wait for it. Only what was listed
# goes: a helper, script sandbox, scan or transfer this run starts in its first seconds stays.
# The lifespan runs once per uvicorn server (socket and TCP), concurrently: both wait for the one listing.

_leftovers: asyncio.Task | None = None
_cleanup: asyncio.Task | None = None


LIST_S = 5  # for each listing: an engine that hangs must not keep the backend from serving


async def _quietly(what: str, coro, active: bool = False) -> list[str]:
    """`active`: on the active engine, asked again once it answers."""
    try:
        async with asyncio.timeout(LIST_S):
            return await coro
    except Exception as e:  # never hold up startup for this
        log.debug("can't list %s: %s", what, e or type(e).__name__)
        if active:
            engines_router.sweep_later()
        return []


async def _find_leftovers() -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    async with aiodocker.Docker(url=LOCAL_URL) as docker:
        found = await asyncio.gather(
            _quietly("helpers", stale_helpers(), active=True),  # stale helpers from a previous run (active engine)
            _quietly("script sandboxes", stale_sandboxes(docker)),  # on the local engine, whatever engine is active
            _quietly("scanner containers", scanner.stale(docker)),  # a scan cut short (SSH engines: before their first scan)
            _quietly("transfer helpers", volumexfer.stale(docker)),  # volume backup / copy helpers
            _quietly("snapshot images", snapshot.stale_images(), active=True),  # stopped containers' snapshots (active engine)
        )
    return found[0], found[1], found[2], found[3], found[4]



async def _clean_up(found: tuple[list[str], list[str], list[str], list[str], list[str]]) -> None:
    helpers, sandboxes, scans, transfers, snapshot_images = found
    async with timing.step("startup clean-up"):
        await remove_all_helpers(only=helpers)
        await snapshot.sweep_images(only=snapshot_images)  # after their throwaways went with the helpers
        await remove_sandboxes(only=sandboxes)
        if scans or transfers:
            try:
                async with aiodocker.Docker(url=LOCAL_URL) as docker:
                    await scanner.sweep(docker, only=scans)
                    await volumexfer.sweep(docker, only=transfers)
            except Exception as e:
                log.debug("can't sweep scanner containers: %s", e)
        await asyncio.to_thread(scanstore.prune)
        start_image_cleanup()  # images left behind by earlier versions
        # Once per process (this task runs once): "Pierside updated" after an update.
        try:
            await asyncio.to_thread(note_version)
        except Exception as e:
            log.debug("can't note the version: %s", e)


async def _start_clean_up() -> None:
    global _leftovers, _cleanup
    if _leftovers is None:
        _leftovers = asyncio.ensure_future(_find_leftovers())
    found = await _leftovers
    if _cleanup is None:
        _cleanup = asyncio.create_task(_clean_up(found))


async def _stop_clean_up() -> None:
    if _cleanup is not None and not _cleanup.done():
        _cleanup.cancel()
        try:
            await _cleanup
        except BaseException:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with timing.step("discover_public_port"):
        await discover_public_port()
    async with timing.step("detect_local_engine"):
        await hostenv.detect_local_engine()  # names the local engine before anything lists it
    async with timing.step("engines.startup"):
        await engines.startup()
    async with timing.step("forwards.startup"):
        await forwards.startup()
    async with timing.step("leftovers listed"):
        await _start_clean_up()
    recreate.startup()  # replacements of containers that were cut off
    watch.start()
    timing.mark("lifespan done")
    yield
    await recreate.shutdown()  # first: a container may be stopped right now
    await _stop_clean_up()
    await watch.stop()
    await scanjobs.shutdown()
    await volumecopy.shutdown()
    await hub.shutdown()
    await forwards.shutdown()
    await mcp_clients.shutdown()
    await snapshot.drop_all()
    await remove_all_helpers()
    await remove_sandboxes()
    await _sweep_scans()
    notifications.flush()
    await close_docker()


app = FastAPI(title="Pierside backend", lifespan=lifespan)
app.add_middleware(pageengine.PageEngine)  # inside CORS (added after it): its 409 must be readable too
# CORS for the Vite dev server, and for the extension frame (hostenv.ORIGIN_PREFIXES) when it calls the TCP port
# directly (downloads, uploads) and must read the response. Every request still needs the token (security.py).
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(DEV_ORIGINS),
    allow_origin_regex=hostenv.origin_regex(),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(NeedsSignIn)
async def needs_sign_in_handler(_req: Request, exc: NeedsSignIn):
    # An SSH engine that can't connect until the user signs in: the UI offers its sign-in dialog.
    answer = engines_router.sign_in_needed(exc)
    return JSONResponse(status_code=answer.status_code, content={"detail": answer.detail})


@app.exception_handler(pageengine.EngineChanged)
async def engine_changed_handler(_req: Request, _exc: pageengine.EngineChanged):
    return JSONResponse(status_code=409, content={"detail": pageengine.DETAIL})


@app.exception_handler(busy.Busy)
async def busy_handler(_req: Request, exc: busy.Busy):
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


@app.exception_handler(aiodocker.DockerError)
async def docker_error_handler(_req: Request, exc: aiodocker.DockerError):
    msg = exc.message.get("message") if isinstance(exc.message, dict) else str(exc.message)
    return JSONResponse(status_code=exc.status if 400 <= exc.status < 600 else 500, content={"detail": msg})


@app.exception_handler(aiohttp.ConnectionTimeoutError)
async def engine_busy_handler(_req: Request, _exc: aiohttp.ConnectionTimeoutError):
    # No connection to the engine within POOL_WAIT_S (docker_client.py): every one is held by a request
    # still waiting for the engine's answer.
    return JSONResponse(status_code=503, content={"detail": f"Docker didn't take another request within {POOL_WAIT_S:.0f} s: "
                                                            "too many earlier requests to this engine are still waiting for an answer."})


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
app.include_router(downloads_router.states)
app.include_router(hostfs.router)
app.include_router(hostdisk.router)
app.include_router(networks.router)
app.include_router(system.router)
app.include_router(images.router)
app.include_router(builds_router.router)
app.include_router(scans.router)
app.include_router(swarm.router)
app.include_router(engines_router.router)
app.include_router(standalone.router)
app.include_router(commands.router)
app.include_router(settingsxfer_router.router)
app.include_router(glance.router)
app.include_router(imageupdates_router.router)
app.include_router(registries.router)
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
app.include_router(edit_ws.router)
app.include_router(stats.router)
