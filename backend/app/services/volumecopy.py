"""Copy a volume of the active engine into a volume on the same engine (clone) or another one.

The source helper's archive is streamed straight into the target helper's (volumexfer), chunk by chunk,
so nothing is kept on disk or in memory. Runs as a background job the UI polls, like image copies.
Both ends get a connection of their own (engine_client), so switching engines meanwhile doesn't stop it.
"""

import asyncio
import logging
import secrets
import time

import aiodocker

from app.services import hostenv, volumexfer
from app.services.docker_client import get_docker
from app.services.engine_client import close_engine, open_engine
from app.services.engines import LOCAL_ID, EngineError, engines
from app.services.notifications import notifications
from app.services.volumexfer import XferError

log = logging.getLogger("pierside.volumecopy")

JOB_TTL_S = 600  # finished jobs are kept this long for the UI to read the result
_jobs: dict[str, dict] = {}
_tasks: dict[str, asyncio.Task] = {}
_swept: set[str] = set()  # engines whose left-over transfer helpers were removed in this run


def _prune() -> None:
    now = time.monotonic()
    for jid, job in list(_jobs.items()):
        if job["state"] != "running" and now - job["_finished"] > JOB_TTL_S:
            _jobs.pop(jid, None)


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def get_job(jid: str) -> dict | None:
    return _jobs.get(jid)


def engine_name(engine_id: str) -> str:
    return hostenv.local_engine_name() if engine_id == LOCAL_ID else engines.registry.engines[engine_id].name


async def _sweep_once(docker: aiodocker.Docker, engine_id: str) -> None:
    if engine_id not in _swept:
        _swept.add(engine_id)
        await volumexfer.sweep(docker)


def _copied_labels(labels: dict | None) -> dict:
    """The source's labels, without Compose's: the copy belongs to no project on its engine."""
    return {k: v for k, v in (labels or {}).items() if not k.startswith("com.docker.compose.")}


async def _run(job: dict) -> None:
    same = job["source"] == job["target"]
    src = src_tunnel = dst = dst_tunnel = None
    created = False
    try:
        src, src_tunnel = await open_engine(job["source"], f"vcopy-src-{job['id']}")
        if same:
            dst = src
        else:
            dst, dst_tunnel = await open_engine(job["target"], f"vcopy-dst-{job['id']}")
        job["phase"] = "preparing"
        await _sweep_once(src, job["source"])
        if not same:
            await _sweep_once(dst, job["target"])
        v = await volumexfer.source(src, job["volume"])
        existing = await volumexfer.inspect(dst, job["name"])
        if existing is not None and volumexfer.protected(job["name"], existing.get("Labels")):
            raise XferError(f"{job['name']} on {job['targetName']} belongs to Pierside, an extension or Kubernetes", 403)
        if existing is None:
            created = True  # first: a create cut short by a cancel may still have made it
            await volumexfer.create_volume(dst, job["name"], _copied_labels(v.get("Labels")))
        ids = [u["id"] for u in await volumexfer.running_users(src, job["volume"])] if job["stop"] else []
        if ids:
            job["phase"] = "stopping"
        async with volumexfer.stopped(src, ids):
            async with volumexfer.helper(src, job["volume"], False) as rcid, volumexfer.helper(dst, job["name"], True) as wcid:
                if not created and not await volumexfer.is_empty(dst, wcid):
                    if not job["replace"]:
                        raise XferError(f"A volume named {job['name']} already exists on {job['targetName']} and has data in it", 409)
                    job["phase"] = "emptying"
                    await volumexfer.clear(dst, wcid)
                job["phase"] = "transferring"
                root = volumexfer.RootEntry()
                await volumexfer.write_tar(dst, wcid, volumexfer.counted(root.watch(volumexfer.read_tar(src, rcid)), job))
                await volumexfer.set_root(dst, wcid, root)
            if ids:
                job["phase"] = "starting"
        job["state"] = "done"
    except asyncio.CancelledError:
        job["state"] = "cancelled"
        raise
    except XferError as e:
        job["state"] = "error"
        job["error"] = str(e)
    except aiodocker.DockerError as e:
        job["state"] = "error"
        job["error"] = volumexfer.docker_message(e)
    except Exception as e:
        job["state"] = "error"
        job["error"] = str(e) or type(e).__name__
        log.warning("volume copy %s failed: %s", job["volume"], e)
    finally:
        job["_finished"] = time.monotonic()
        job["elapsed"] = round(time.monotonic() - job["_started"], 1)
        _record(job)  # before any await: a dialog that sees the end finds its entry to mark read
        await asyncio.shield(asyncio.ensure_future(_close(job, created, src, src_tunnel, dst, dst_tunnel)))
        _tasks.pop(job["id"], None)


async def _close(job: dict, created: bool, src, src_tunnel, dst, dst_tunnel) -> None:
    """A volume the job created holds half a copy unless it finished: removed. Then the connections."""
    if created and job["state"] != "done" and dst is not None:
        await volumexfer.remove_volume(dst, job["name"])
    if dst is not None and dst is not src:
        await close_engine(dst, dst_tunnel)
    await close_engine(src, src_tunnel)


def _record(job: dict) -> None:
    """The result in the notification center (unread until the copy dialog showed it: ref)."""
    what = "cloned" if job["source"] == job["target"] else "copied"
    if job["state"] == "done":
        notifications.add(
            "job", "success", f"Volume {what}", f'{job["volume"]} was {what} to {job["name"]} on {job["targetName"]} in {job["elapsed"]} s.',
            engine_id=job["target"], link={"route": ["volumes"], "engineId": job["target"]}, ref=f"volumecopy:{job['id']}",
        )
    elif job["state"] == "error":
        notifications.add(
            "job", "error", "Volume copy failed", f'{job["volume"]} to {job["name"]} on {job["targetName"]}: {job["error"]}',
            engine_id=job["source"], link={"route": ["volumes"], "engineId": job["source"]}, ref=f"volumecopy:{job['id']}",
        )


async def start_copy(volume: str, target: str, name: str, stop: bool, replace: bool, size: int | None) -> dict:
    source = engines.active_id
    if target != LOCAL_ID and target not in engines.registry.engines:
        raise EngineError("Unknown target engine")
    name = name.strip()
    volumexfer.check_target_name(name)
    if target == source and name == volume:
        raise XferError("A clone needs a name of its own", 400)
    await volumexfer.source(get_docker(), volume)  # exists and may be copied: said now, not in the job
    _prune()
    jid = secrets.token_hex(6)
    job = {
        "id": jid,
        "volume": volume,
        "source": source,
        "sourceName": engine_name(source),
        "target": target,
        "targetName": engine_name(target),
        "name": name,
        "stop": stop,
        "replace": replace,
        "state": "running",
        "phase": "connecting",
        "bytes": 0,
        "total": size if size and size > 0 else None,  # the volume's size as `docker system df` gave it: about the archive's
        "error": None,
        "_started": time.monotonic(),
        "_finished": 0.0,
    }
    _jobs[jid] = job
    _tasks[jid] = asyncio.create_task(_run(job), name=f"volumecopy-{jid}")
    return public(job)


def cancel(jid: str) -> bool:
    task = _tasks.get(jid)
    if task is None:
        return False
    task.cancel()
    return True


async def shutdown() -> None:
    """Cancel running copies (their finally removes helpers and half-made volumes)."""
    tasks = list(_tasks.values())
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
