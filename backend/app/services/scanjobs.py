"""Vulnerability scans as background jobs the UI polls, and the one place a scan is done (`scan_image`,
also used by the AI's tool).

One scan at a time per engine (a lock per engine id: scans queue, and a database update never runs
next to a scan reading it). A UI job opens its own connection to the engine when its turn comes
(engine_client), so switching engines doesn't stop it. Jobs live in memory like image copies.
"""

import asyncio
import logging
import secrets
import time

import aiodocker

from app.services import scanner, scanstore
from app.services.engine_client import close_engine, open_engine
from app.services.scanner import ScanError

log = logging.getLogger("pierside.scanjobs")

JOB_TTL_S = 600
DB_INFO_TTL_S = 600  # the database's age is read again after this

_jobs: dict[str, dict] = {}
_tasks: dict[str, asyncio.Task] = {}
_locks: dict[str, asyncio.Lock] = {}
_db: dict[str, tuple[float, dict | None]] = {}  # engine id -> (when read, info)
_swept: set[str] = set()


def _lock(engine_id: str) -> asyncio.Lock:
    return _locks.setdefault(engine_id, asyncio.Lock())


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _prune() -> None:
    now = time.monotonic()
    for jid, job in list(_jobs.items()):
        if job["state"] in ("done", "error", "cancelled") and now - job["_finished"] > JOB_TTL_S:
            _jobs.pop(jid, None)


def _announce(image_id: str) -> None:
    from app.services.hub import hub  # late import: the hub imports a lot

    hub.broadcast({"type": "event", "event": {"type": "scan", "action": "done", "id": image_id}})


async def _db_info(docker: aiodocker.Docker, engine_id: str, refresh: bool = False) -> dict | None:
    cached = _db.get(engine_id)
    if cached and not refresh and time.monotonic() - cached[0] < DB_INFO_TTL_S:
        return cached[1]
    info = await scanner.db_info(docker, engine_id)
    _db[engine_id] = (time.monotonic(), info)
    return info


def _phaser(job: dict | None):
    def phase(p: str) -> None:
        if job is not None:
            job["phase"] = p

    return phase


async def _prepare(docker: aiodocker.Docker, engine_id: str, phase) -> None:
    """Scanner image and cache volume on the engine. A volume just created holds no database, whatever
    was remembered about the engine's (the user may have deleted the volume)."""
    if engine_id not in _swept:
        await scanner.sweep(docker)
        _swept.add(engine_id)
    phase("pulling")
    await scanner.ensure_scanner(docker, engine_id)
    if await scanner.ensure_volume(docker):
        _db.pop(engine_id, None)


async def _ensure_db(docker: aiodocker.Docker, engine_id: str, phase, force: bool = False) -> tuple[dict, bool]:
    """(database info, stale): downloaded when missing, older than DB_MAX_AGE_S or `force`d; an old one
    is used (stale) when the download fails, except when forced (the user asked for a new one)."""
    info = await _db_info(docker, engine_id, refresh=force)
    if not force and scanner.db_fresh(info):
        return info, False
    phase("updating-db")
    try:
        await scanner.update_db(docker, engine_id, force=force)
        info = await _db_info(docker, engine_id, refresh=True)
    except ScanError as e:
        if info is None:
            raise ScanError(f"{e}. The first scan on an engine needs it to reach {scanner.db_source_name(engine_id)}.") from None
        if force:
            raise
        log.info("using the old vulnerability database: %s", e)
        return info, True
    if info is None:
        raise ScanError("The vulnerability database is missing after the download")
    return info, False


async def _scan_locked(docker: aiodocker.Docker, engine_id: str, image_id: str, ref: str, job: dict | None) -> dict:
    phase = _phaser(job)
    await _prepare(docker, engine_id, phase)
    info, stale = await _ensure_db(docker, engine_id, phase)
    phase("scanning")
    mount = await scanner.supports_image_mount(docker)
    try:
        report = await scanner.scan(docker, engine_id, image_id, mount)
    except ScanError:
        # The database may have gone since its age was read (the volume emptied by another install,
        # or deleted and created again by one): read it again, and once more with a fresh one.
        if await _db_info(docker, engine_id, refresh=True) is not None:
            raise
        info, stale = await _ensure_db(docker, engine_id, phase)
        phase("scanning")
        report = await scanner.scan(docker, engine_id, image_id, mount)
    phase("saving")
    parsed = scanner.parse_report(report)
    result = {
        "imageId": image_id,
        "ref": ref,
        "scannedAt": time.time(),
        "dbUpdatedAt": info["updatedAt"],
        "staleDb": stale,
        "javaSkipped": True,
        "method": "image-mount" if mount else "image-save",
        **parsed,
    }
    await asyncio.to_thread(scanstore.save, image_id, result, scanner.name_report(report, ref))
    _announce(image_id)
    return result


async def scan_image(docker: aiodocker.Docker, engine_id: str, image_id: str, ref: str, job: dict | None = None) -> dict:
    """Scan one image (by id) on the engine `docker` talks to; waits for the engine's earlier scans.
    Stores and returns the result. Raises ScanError with a message for the user."""
    async with _lock(engine_id):
        return await _scan_locked(docker, engine_id, image_id, ref, job)


async def _update_locked(docker: aiodocker.Docker, engine_id: str, job: dict | None) -> dict:
    phase = _phaser(job)
    await _prepare(docker, engine_id, phase)
    info, _stale = await _ensure_db(docker, engine_id, phase, force=True)
    return info


async def _run(job: dict) -> None:
    docker = tunnel = None
    try:
        async with _lock(job["engine"]):
            job["state"] = "running"
            job["phase"] = "connecting"
            docker, tunnel = await open_engine(job["engine"], f"scan-{job['id']}")
            if job["kind"] == "database":
                job["database"] = await _update_locked(docker, job["engine"], job)
            else:
                result = await _scan_locked(docker, job["engine"], job["imageId"], job["ref"], job)
                job["summary"] = {k: result[k] for k in ("counts", "fixable", "staleDb")}
        job["state"] = "done"
    except asyncio.CancelledError:
        job["state"] = "cancelled"
        raise
    except ScanError as e:
        job["state"], job["error"] = "error", str(e)
    except aiodocker.DockerError as e:
        job["state"], job["error"] = "error", scanner._docker_message(e)
    except Exception as e:
        job["state"], job["error"] = "error", str(e) or type(e).__name__
        log.warning("scan of %s failed: %s", job["ref"], e, exc_info=True)
    finally:
        job["_finished"] = time.monotonic()
        job["elapsed"] = round(time.monotonic() - job["_started"], 1)
        await asyncio.shield(close_engine(docker, tunnel))
        _tasks.pop(job["id"], None)


def start(engine_id: str, engine_name: str, image_id: str | None, ref: str, kind: str = "scan") -> dict:
    """A job for the image on the engine (kind "scan"), or for a new vulnerability database ("database",
    image_id None); or the same one already queued / running."""
    _prune()
    for job in _jobs.values():
        if job["engine"] == engine_id and job["kind"] == kind and job["imageId"] == image_id and job["state"] in ("queued", "running"):
            return public(job)
    jid = secrets.token_hex(6)
    job = {
        "id": jid,
        "kind": kind,
        "imageId": image_id,
        "ref": ref,
        "engine": engine_id,
        "engineName": engine_name,
        "state": "queued",
        "phase": "queued",
        "error": None,
        "summary": None,
        "database": None,
        "_started": time.monotonic(),
        "_finished": 0.0,
    }
    _jobs[jid] = job
    _tasks[jid] = asyncio.create_task(_run(job), name=f"scan-{jid}")
    return public(job)


async def database_info(docker: aiodocker.Docker, engine_id: str) -> dict | None:
    """The engine's database dates (remembered, else read; None when there is none or it can't be read
    now, e.g. during an update)."""
    try:
        return await _db_info(docker, engine_id)
    except (ScanError, aiodocker.DockerError) as e:
        log.debug("can't read the vulnerability database's age: %s", e)
        return None


def update_database(engine_id: str, engine_name: str) -> dict:
    """Download the newest published vulnerability database to the engine now, whatever the age of its own."""
    return start(engine_id, engine_name, None, "vulnerability database", kind="database")


def engine_name(engine_id: str) -> str:
    from app.services import hostenv
    from app.services.engines import LOCAL_ID, engines

    if engine_id == LOCAL_ID:
        return hostenv.local_engine_name()
    cfg = engines.registry.engines.get(engine_id)
    return cfg.name if cfg else engine_id


async def wait(jid: str, timeout: float) -> dict | None:
    """The job once it ended, or as it is after `timeout` (it goes on); None if unknown."""
    task = _tasks.get(jid)
    if task is not None:
        await asyncio.wait({task}, timeout=timeout)
    job = _jobs.get(jid)
    return public(job) if job else None


def jobs() -> list[dict]:
    _prune()
    return [public(j) for j in _jobs.values()]


def cancel(jid: str | None = None) -> int:
    """Cancel one job, or every queued / running one (jid None). How many were cancelled."""
    n = 0
    for k, task in list(_tasks.items()):
        if jid is None or k == jid:
            task.cancel()
            n += 1
    return n


async def shutdown() -> None:
    cancel()
    tasks = list(_tasks.values())
    if tasks:
        await asyncio.wait(tasks, timeout=15)
