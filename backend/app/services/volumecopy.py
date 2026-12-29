"""Copy a volume of the active engine into a volume on the same engine (clone) or another one.

The source helper's archive is streamed straight into the target helper's (volumexfer), chunk by chunk,
so nothing is kept on disk or in memory. Runs as a background job the UI polls, like image copies.
Both ends get a connection of their own (engine_client), so switching engines meanwhile doesn't stop it.
"""

import asyncio
import logging
import secrets
import time
from contextlib import ExitStack

import aiodocker

from app.services import busy, hostenv, volumexfer
from app.services.docker_client import get_docker
from app.services.engine_client import close_engine, open_engine
from app.services.engines import LOCAL_ID, EngineError, engines
from app.services.notifications import notifications
from app.services.volumexfer import XferError

log = logging.getLogger("pierside.volumecopy")

JOB_TTL_S = 600  # finished jobs are kept this long for the UI to read the result
_jobs: dict[str, dict] = {}
_tasks: dict[str, asyncio.Task] = {}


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


def _copied_labels(labels: dict | None) -> dict:
    """The source's labels, without Compose's: the copy belongs to no project on its engine."""
    return {k: v for k, v in (labels or {}).items() if not k.startswith("com.docker.compose.")}


async def _run(job: dict) -> None:
    same = job["source"] == job["target"]
    src = src_tunnel = dst = dst_tunnel = None
    created = complete = False
    holds = ExitStack()  # both volumes, until everything is tidied up (services/busy.py)
    try:
        holds.enter_context(busy.volumes(job["source"], job["volume"], "read", f"a copy to {job['name']}"))
        holds.enter_context(busy.volumes(job["target"], job["name"], "replaced", f"a copy of {job['volume']}"))
        src, src_tunnel = await open_engine(job["source"], f"vcopy-src-{job['id']}")
        if same:
            dst = src
        else:
            dst, dst_tunnel = await open_engine(job["target"], f"vcopy-dst-{job['id']}")
        job["phase"] = "preparing"
        await volumexfer.first_use(src, job["source"], job["volume"], *([job["name"]] if same else []))
        if not same:
            await volumexfer.first_use(dst, job["target"], job["name"])
        v = await volumexfer.source(src, job["volume"])
        existing = await volumexfer.inspect(dst, job["name"])
        if existing is not None and volumexfer.protected(job["name"], existing.get("Labels")):
            raise XferError(f"{job['name']} on {job['targetName']} belongs to Pierside, an extension or Kubernetes", 403)
        if existing is None:
            job["_token"] = volumexfer.filling(job["target"], job["name"])
            created = True  # first: a create cut short by a cancel may still have made it
            await volumexfer.create_volume(dst, job["name"], _copied_labels(v.get("Labels")))
        # Containers running on the target volume would have it changed under them.
        users = await volumexfer.running_users(dst, job["name"], job["target"]) if existing is not None else []
        if users and not job["stopTarget"]:
            job["inUse"] = users
            names = ", ".join(u["name"] for u in users)
            raise XferError(f"{names} on {job['targetName']} {'uses' if len(users) == 1 else 'use'} the volume {job['name']} right now. Nothing was changed.", 409)
        target_ids = [u["id"] for u in users]
        ids = [u["id"] for u in await volumexfer.running_users(src, job["volume"], job["source"])] if job["stop"] else []
        if same:
            ids = [i for i in ids if i not in target_ids]  # one that uses both is stopped once
        if ids or target_ids:
            job["phase"] = "stopping"
        async with (
            volumexfer.stopped(dst, target_ids, job["target"], f"a copy into its volume {job['name']}"),
            volumexfer.stopped(src, ids, job["source"], f"a copy of its volume {job['volume']}"),
        ):
            async with volumexfer.helper(src, job["volume"], False) as rcid, volumexfer.helper(dst, job["name"], True) as wcid, volumexfer.reading(src, rcid) as archive:
                if not created and not job["replace"] and not await volumexfer.is_empty(dst, wcid):
                    raise XferError(f"A volume named {job['name']} already exists on {job['targetName']} and has data in it", 409)
                job["phase"] = "transferring"
                root = volumexfer.RootEntry()
                chunks = volumexfer.counted(root.watch(archive), job)
                if created:
                    await volumexfer.write_tar(dst, wcid, chunks)
                    await volumexfer.set_root(dst, wcid, root)
                else:  # its old data goes only once the whole copy is there
                    await volumexfer.replace_contents(dst, wcid, chunks, root, on_swap=lambda: job.update(phase="replacing"), before_swap=volumexfer.still_unused(dst, job["name"], wcid, []), engine=job["target"], volume=job["name"])
                complete = True
            if ids or target_ids:
                job["phase"] = "starting"
        job["state"] = "done"
    except asyncio.CancelledError:
        job["state"] = "done" if complete else "cancelled"  # too late: everything is there, only helpers were left to remove
        raise
    except (XferError, busy.Busy) as e:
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
        try:
            await volumexfer.through(_close(job, created, src, src_tunnel, dst, dst_tunnel))
        finally:
            holds.close()
            _tasks.pop(job["id"], None)


async def _close(job: dict, created: bool, src, src_tunnel, dst, dst_tunnel) -> None:
    """A volume the job created holds half a copy unless it finished: removed. Then the connections."""
    over = not created or job["state"] == "done" or await volumexfer.remove_volume(dst, job["name"])
    if token := job.pop("_token", None):
        volumexfer.filled(token, over)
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


async def start_copy(volume: str, target: str, name: str, stop: bool, replace: bool, size: int | None, stop_target: bool = False) -> dict:
    source = engines.active_id
    if target != LOCAL_ID and target not in engines.registry.engines:
        raise EngineError("Unknown target engine")
    name = name.strip()
    volumexfer.check_target_name(name)
    if target == source and name == volume:
        raise XferError("A clone needs a name of its own", 400)
    await volumexfer.source(get_docker(), volume)  # exists and may be copied: said now, not in the job
    busy.check_volume(source, volume, change=True)
    busy.check_volume(target, name)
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
        "stopTarget": stop_target,  # stop the running containers that use the target volume meanwhile
        "inUse": [],  # with an error: those containers (volumexfer.running_users)
        "state": "running",
        "phase": "connecting",
        "bytes": 0,
        "total": size if size and size > 0 else None,  # the volume's size as `docker system df` gave it: about the archive's
        "error": None,
        "cancelling": False,  # cancelled, and still tidying up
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
    if not _jobs[jid]["cancelling"]:  # once: another one would only disturb the tidying up
        _jobs[jid]["cancelling"] = True
        task.cancel()
    return True


async def shutdown() -> None:
    """Cancel running copies (their finally removes helpers and half-made volumes)."""
    tasks = list(_tasks.values())
    for jid in list(_tasks):
        cancel(jid)
    await asyncio.gather(*tasks, return_exceptions=True)
