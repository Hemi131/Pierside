"""A volume's whole contents as a tar stream: backup to a file, restore from one, copy to a volume on
the same or another engine.

Both ends use Docker's archive API on a helper container of our own with the volume at /v (read-only
for reading, writable for writing): `GET archive?path=/v/.` gives entries `./…` with owners, modes,
links and empty folders, and `PUT archive?path=/v` unpacks them with their owners (verified). The
archive API sees a volume mount (unlike a tmpfs or a mount a container made itself), and the helper
mounts nothing else. A PUT doesn't change the existing /v itself, so the root entry's owner and mode
are read from the stream (`RootEntry`) and applied afterwards.

The helpers are labelled `com.pierside.helper=volxfer` + owner, not `helper_labels()`'s `true`: an
engine switch runs `remove_all_helpers`, which must not cut a copy short. They end with their
transfer (and their `sleep`); `sweep` removes what a backend stopped mid-transfer left behind, never one
that is at work (`_live`). Every function takes the Docker client to use, so a job can work on engines that
aren't active.

A transfer holds its volume in services/busy.py for as long as it runs, and the containers it keeps stopped
too: two transfers that need the same one stopped share it (`stopped`).
"""

import asyncio
import json
import logging
import os
import secrets
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import aiodocker
import aiohttp

from app.services import busy, fsbrowse, hostenv
from app.services.docker_client import STREAM_TIMEOUT
from app.services.engines import DATA_DIR, LOCAL_ID
from app.services.helper import HELPER_IMAGE, HELPER_LABEL, OWNER_LABEL, install_id
from app.services.notifications import notifications
from app.services.store import read_json, write_json

log = logging.getLogger("pierside.volumexfer")

XFER_LABEL = "volxfer"  # the value of HELPER_LABEL on these helpers
MOUNT = "/v"
CHUNK = 256 * 1024
API_S = 30  # one Docker API call
STOP_S = 10  # how long a container gets to stop before Docker kills it
GZIP_LEVEL = 5
SWARM_TASK_LABEL = "com.docker.swarm.task.id"
JOURNAL = os.path.join(DATA_DIR, "stopped.json")
REPLACING = os.path.join(DATA_DIR, "replacing.json")


class XferError(Exception):
    def __init__(self, message: str, status: int = 400, **extra) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


def docker_message(e: aiodocker.DockerError) -> str:
    return (e.message.get("message") if isinstance(e.message, dict) else str(e.message)) or str(e)


async def _call(docker: aiodocker.Docker, path: str, method: str = "POST", params: dict | None = None) -> None:
    """A Docker call whose answer has no body."""
    async with docker._query(path, method=method, params=params):
        pass


async def through(work: Awaitable, late_ok: bool = False):
    """Wait for `work` to its end, however often this task is cancelled meanwhile (a second Cancel, a shutdown), and
    pass the cancel on afterwards. `late_ok`: once the work has succeeded, the cancel came too late and is dropped."""
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait([task])  # doesn't cancel the task when it is cancelled itself
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None and (task.cancelled() or task.exception() is not None or not late_ok):
        raise cancelled
    return task.result()


# ---- the volumes ---------------------------------------------------------------------------------------


def protected(name: str, labels: dict | None) -> bool:
    return hostenv.is_protected(labels, name)


async def inspect(docker: aiodocker.Docker, name: str) -> dict | None:
    try:
        return await docker._query_json(f"volumes/{name}")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise


async def source(docker: aiodocker.Docker, name: str) -> dict:
    """The volume to read from: it exists and isn't protected."""
    v = await inspect(docker, name)
    if v is None:
        raise XferError(f"No volume named {name}", 404)
    if protected(name, v.get("Labels")):
        raise XferError(f"{name} belongs to Pierside, an extension or Kubernetes and can't be backed up or copied", 403)
    return v


def check_target_name(name: str) -> None:
    if not name or not all(ch.isalnum() or ch in "_.-" for ch in name) or not name[0].isalnum():
        raise XferError("A volume name starts with a letter or digit and has only letters, digits, _ . -", 400)
    if protected(name, None):
        raise XferError(f"{name} is a name of Pierside, an extension or Kubernetes", 403)


async def create_volume(docker: aiodocker.Docker, name: str, labels: dict | None = None) -> None:
    await docker._query_json("volumes/create", method="POST", data=json.dumps({"Name": name, "Driver": "local", "Labels": labels or {}}), headers={"Content-Type": "application/json"})


async def remove_volume(docker: aiodocker.Docker, name: str) -> bool:
    """Whether it is gone."""
    try:
        await _call(docker, f"volumes/{name}", "DELETE")
    except (aiodocker.DockerError, OSError, TimeoutError) as e:
        if not isinstance(e, aiodocker.DockerError) or e.status != 404:
            log.warning("can't remove volume %s after a failed transfer: %s", name, e)
            return False
    return True


AT_WORK = ("running", "paused", "restarting")


async def running_users(docker: aiodocker.Docker, name: str, engine: str | None = None) -> list[dict]:
    """Containers at work that mount the volume (helpers left out), also paused ones and those Docker is restarting,
    and with `engine` those another transfer keeps stopped there: they run again once it ends. `autoRemove`: started
    with --rm, so stopping it would delete it. `swarm`: a service's, which Swarm would replace at once. `paused`: it
    couldn't be put back as it is now."""
    kept = busy.kept_stopped(engine) if engine else {}
    filters = {"volume": [name]} if kept else {"volume": [name], "status": list(AT_WORK)}
    found = await docker._query_json("containers/json", params={"all": "1", "filters": json.dumps(filters)})
    users = [c for c in found if not (c.get("Labels") or {}).get(HELPER_LABEL) and (c.get("State") in AT_WORK or c["Id"] in kept)]
    auto = await asyncio.gather(*(_look(docker, c["Id"]) for c in users))
    return [{"id": c["Id"], "name": hostenv.own_name(c), "autoRemove": a[1], "swarm": a[2], "paused": a[3]} for c, a in zip(users, auto)]


async def _look(docker: aiodocker.Docker, cid: str) -> tuple[str, bool, bool, bool]:
    """(name, started with --rm, belongs to a Swarm service, paused); one that is gone is none of them."""
    try:
        info = await docker._query_json(f"containers/{cid}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return cid[:12], False, False, False
        raise
    return (
        (info.get("Name") or cid[:12]).lstrip("/"),
        bool((info.get("HostConfig") or {}).get("AutoRemove")),
        SWARM_TASK_LABEL in ((info.get("Config") or {}).get("Labels") or {}),
        bool((info.get("State") or {}).get("Paused")),
    )


async def check_stoppable(docker: aiodocker.Docker, ids: list[str]) -> dict[str, str]:
    """id -> name of these containers. Refuses one started with --rm (Docker deletes it and its anonymous volumes when it
    stops, the volume being backed up perhaps among them) and a Swarm service's: Swarm starts another one in its place, and
    after the transfer both would write to the volume; and a paused one, which would run afterwards."""
    looked = dict(zip(ids, await asyncio.gather(*(_look(docker, cid) for cid in ids))))
    names = [n for n, rm, *_ in looked.values() if rm]
    if names:
        one = len(names) == 1
        raise XferError(
            f"{', '.join(names)} {'was' if one else 'were'} started with --rm: stopping {'it' if one else 'them'} would delete {'it' if one else 'them'}, "
            f"with {'its' if one else 'their'} unnamed volumes. Nothing was stopped. Go on without stopping containers.", 409, autoRemove=names)
    names = [n for n, _, swarm, _ in looked.values() if swarm]
    if names:
        one = len(names) == 1
        raise XferError(
            f"{', '.join(names)} {'belongs' if one else 'belong'} to a Swarm service: Swarm would start another one as soon as {'it stops' if one else 'they stop'}. "
            "Nothing was stopped. Scale the service to 0 first, or go on without stopping containers.", 409, swarm=names)
    names = [n for n, _, _, paused in looked.values() if paused]
    if names:
        one = len(names) == 1
        raise XferError(
            f"{', '.join(names)} {'is' if one else 'are'} paused: stopped and started again, {'it' if one else 'they'} would run and what {'it' if one else 'they'} had in memory would be lost. "
            f"Nothing was stopped. Resume or stop {'it' if one else 'them'} first, or go on without stopping containers.", 409, paused=names)
    return {cid: n for cid, (n, *_) in looked.items()}


_locks: dict[tuple[str, str], asyncio.Lock] = {}  # per container: its stop and start never cross


@asynccontextmanager
async def stopped(docker: aiodocker.Docker, ids: list[str], engine_id: str | None = None, why: str = "a volume transfer"):
    """Keep these containers stopped for the block, also when it fails or is cancelled. Another transfer may need the same
    ones: the first stops them, the last starts them again. Refused before anything stops when one was started with --rm,
    belongs to a Swarm service or is being replaced. `why` = for what, in messages ("a backup of x")."""
    engine = engine_id or LOCAL_ID
    names = await check_stoppable(docker, ids)
    busy.join(engine, names, why)
    try:
        _note(engine, names)
        for cid in names:
            # To its end: Docker finishes a stop whose request was dropped, and a start before that finds the
            # container running, does nothing, and it would stay stopped.
            await through(_stop(docker, engine, cid))
        yield
    finally:
        await through(_start_again(docker, engine, names, why))


async def _stop(docker: aiodocker.Docker, engine: str, cid: str) -> None:
    async with _locks.setdefault((engine, cid), asyncio.Lock()):
        if busy.stop_sent(engine, cid):
            info = await asyncio.wait_for(docker._query_json(f"containers/{cid}/json"), API_S)
            if not (info.get("State") or {}).get("Running"):
                return
        await asyncio.wait_for(_call(docker, f"containers/{cid}/stop", params={"t": str(STOP_S)}), STOP_S + API_S)


async def _start_again(docker: aiodocker.Docker, engine: str, names: dict[str, str], why: str) -> None:
    lost = False
    for cid, name in names.items():
        async with _locks.setdefault((engine, cid), asyncio.Lock()):
            if not busy.leave(engine, cid, why):
                if not busy.held(engine, cid):
                    _forget(engine, cid)
                continue
            try:
                await asyncio.wait_for(_call(docker, f"containers/{cid}/start"), API_S)
                _forget(engine, cid)
            except aiodocker.DockerError as e:
                _forget(engine, cid)
                _not_started(engine, cid, name, docker_message(e))
            except (OSError, TimeoutError, aiohttp.ClientError, RuntimeError) as e:  # RuntimeError: the client was closed
                lost = True
                log.warning("can't start container %s again after a volume transfer: %s", cid[:12], e)
                notifications.add(
                    "job", "error", "Container not started again", f"{name} was stopped for {why}, and the engine can't be reached now. Pierside starts it as soon as it can.",
                    engine_id=engine, link={"route": ["containers", cid], "engineId": engine, "name": name},
                )
            finally:
                busy.started(engine, cid, why)
    if lost:
        from app.services import recreate  # late: it calls start_left

        recreate.engine_lost(engine)


def _not_started(engine: str, cid: str, name: str, why: str) -> None:
    log.warning("can't start container %s again after a volume transfer: %s", cid[:12], why)
    notifications.add(
        "job", "error", "Container not started again", f"{name} was stopped for a volume backup, copy or restore and couldn't be started again: {why}",
        engine_id=engine, link={"route": ["containers", cid], "engineId": engine, "name": name},
    )


# ---- what is stopped, on disk: a backend that ends in the middle starts them the next time ------------------
_journal: dict[str, dict[str, str]] | None = None  # engine -> container id -> name


def _entries() -> dict[str, dict[str, str]]:
    global _journal
    if _journal is None:
        data = read_json(JOURNAL, dict, {})
        _journal = {e: {str(c): str(n) for c, n in v.items()} for e, v in data.items() if isinstance(v, dict)}
    return _journal


def _note(engine: str, names: dict[str, str]) -> None:
    if names:
        _entries().setdefault(engine, {}).update(names)
        write_json(JOURNAL, _entries())


def _forget(engine: str, cid: str) -> None:
    mine = _entries().get(engine)
    if mine is None or mine.pop(cid, None) is None:
        return
    if not mine:
        del _entries()[engine]
    write_json(JOURNAL, _entries())


def engines_left() -> set[str]:
    return set(_entries()) | {e["engine"] for e in _replacements()}


def left(engine: str) -> dict[str, str]:
    """Containers (id -> name) stopped for a transfer that isn't running any more."""
    return {cid: name for cid, name in (_entries().get(engine) or {}).items() if not busy.held(engine, cid)}


def forget_engine(engine: str) -> None:
    for cid in list(_entries().get(engine) or {}):
        _forget(engine, cid)
    for e in broken_off(engine):
        _replaced(e["id"])


async def start_left(docker: aiodocker.Docker, engine: str) -> None:
    """Start what a transfer that was cut off had stopped, once its volume is put right. Raises when the engine
    can't be reached (it is tried again: recreate._recover_later)."""
    await repair_left(docker, engine)
    if not left(engine):
        return
    for cid in await stale(docker):
        await _sweep_one(docker, cid)
    done = []
    for cid, name in left(engine).items():
        try:
            await asyncio.wait_for(_call(docker, f"containers/{cid}/start"), API_S)
            done.append(name)
        except aiodocker.DockerError as e:
            if e.status != 404:  # deleted meanwhile: nothing to say
                _not_started(engine, cid, name, docker_message(e))
        _forget(engine, cid)
    if done:
        notifications.add(
            "job", "warning", "Volume transfer was cut off",
            f"{', '.join(done)} {'was' if len(done) == 1 else 'were'} stopped for a volume backup, copy or restore when Pierside ended or lost the engine. "
            f"{'It was' if len(done) == 1 else 'They were'} started again. A backup file made then isn't complete.",
            engine_id=engine, link={"route": ["containers"], "engineId": engine},
        )


# ---- replacements under way, on disk --------------------------------------------------------------------
# A backend, engine or server that ends in the middle of `replace_contents` leaves the volume with folders of ours
# in it, perhaps with its old contents only there. Its helper may be gone then too (a restart of the computer), and
# nothing on the engine says which volume it was. So it is written down first, with the helper's short id (in the names of the
# folders), and `repair_left` puts the volume right: at start, when the engine is connected, before a transfer.
# "root" (owner, group, mode) is there from the moment the whole archive was unpacked. An entry with "new" is a volume made
# for a restore or copy (`filling`): cut off, it holds a part of the data, which only the user can judge.
_replacing: list[dict] | None = None  # {"engine", "volume", "id", "told"?, "root"?, "new"?}
_working: set[str] = set()  # ids of the replacements at work in this process
_repairing: dict[str, asyncio.Lock] = {}


def _replacements() -> list[dict]:
    global _replacing
    if _replacing is None:
        data = read_json(REPLACING, list, [])
        _replacing = [e for e in data if isinstance(e, dict) and all(isinstance(e.get(k), str) and e[k] for k in ("engine", "volume", "id"))]
    return _replacing


def _replaced(short: str) -> dict | None:
    """The replacement is over, or put right: taken off the list."""
    entry = next((e for e in _replacements() if e["id"] == short), None)
    if entry:
        _replacements().remove(entry)
        try:
            write_json(REPLACING, _replacements())
        except OSError as e:  # the volume is right all the same; the next start looks, and finds nothing to do
            log.warning("can't write %s: %s", REPLACING, e)
    return entry


def filling(engine: str, volume: str) -> str:
    """A new volume is about to be made and filled. Give what this returns to `filled`."""
    token = "new-" + secrets.token_hex(6)
    _working.add(token)
    _replacements().append({"engine": engine, "volume": volume, "id": token, "new": True})
    try:
        write_json(REPLACING, _replacements())
    except OSError as e:  # the transfer itself doesn't need it
        log.warning("can't write %s: %s", REPLACING, e)
    return token


def filled(token: str, over: bool = True) -> None:
    """It is whole, or was deleted again. `over` False: neither, since the engine couldn't be reached."""
    _working.discard(token)
    if over:
        _replaced(token)
    elif entry := next((e for e in _replacements() if e["id"] == token), None):
        from app.services import recreate  # late: it calls start_left

        recreate.engine_lost(entry["engine"])


def broken_off(engine: str) -> list[dict]:
    return [e for e in _replacements() if e["engine"] == engine and e["id"] not in _working]


def _tell(entry: dict, severity: str, title: str, text: str) -> None:
    notifications.add("job", severity, title, text, engine_id=entry["engine"], link={"route": ["volumes", entry["volume"]], "engineId": entry["engine"], "name": entry["volume"]})


def _put_right(entry: dict, outcome: str) -> None:
    if outcome:
        now = "its new contents are all there, and Pierside finished the rest" if outcome == "new" else "Pierside put its old contents back"
        _tell(entry, "warning", "Volume restore or copy was cut off", f"The contents of {entry['volume']} were being replaced when Pierside ended or lost the engine: {now}.")


async def repair_left(docker: aiodocker.Docker, engine: str, holds: tuple[str, ...] = ()) -> None:
    """Put right the volumes whose replacement was cut off. `holds`: the volumes the caller holds in busy.py. Raises when
    the engine can't be reached."""
    if not broken_off(engine):
        return
    async with _repairing.setdefault(engine, asyncio.Lock()):
        for cid in await stale(docker):
            await _sweep_one(docker, cid)  # its own helper is still there
        for entry in broken_off(engine):
            try:
                if entry["volume"] in holds:
                    await _repair(docker, entry)
                else:
                    with busy.volumes(engine, entry["volume"], "replaced", "the repair of a restore or copy that was cut off"):
                        await _repair(docker, entry)
            except busy.Busy:
                continue  # that transfer looked first
            except (XferError, fsbrowse.FsError, aiodocker.DockerError) as e:
                log.warning("can't put volume %s right yet: %s", entry["volume"], e)


async def _root_of(docker: aiodocker.Docker, cid: str, entry: dict) -> None:
    """The last step of a replacement: the volume folder's own owner and mode."""
    r = entry.get("root")
    if isinstance(r, list) and len(r) == 3 and all(isinstance(x, int) for x in r):
        root = RootEntry()
        root.uid, root.gid, root.mode = r
        await set_root(docker, cid, root)


async def _repair(docker: aiodocker.Docker, entry: dict) -> None:
    volume, short = entry["volume"], entry["id"]
    if await inspect(docker, volume) is None:
        _replaced(short)
        return
    if entry.get("new"):
        _replaced(short)
        _tell(entry, "error", "New volume isn't complete", f"Pierside made the volume {volume} for a restore or copy, and ended or lost the engine before all of the data was in it. Delete it and start again, unless you put something else in it since.")
        return
    users = [u["name"] for u in await running_users(docker, volume, entry["engine"])]  # also one a transfer keeps stopped
    async with helper(docker, volume, not users) as cid:
        run = _runner(docker, cid)
        there = (await fsbrowse.run_script(run, _LEFT, MOUNT, short, what="Looking into the volume")).decode("utf-8", "replace").split()
        if not there:
            if not users:
                await _root_of(docker, cid, entry)  # all that was left to do
            _replaced(short)
            return
        if not users:
            said = (await fsbrowse.run_script(run, _CAREFUL + _SETTLE + "\nfi", MOUNT, short, what="Tidying up the volume")).decode("utf-8", "replace").strip()
            if not said.startswith("used"):
                if said == "new":
                    await _root_of(docker, cid, entry)
                _replaced(short)
                _put_right(entry, said)
                return
    folders = [n for n in there if n.startswith((".pierside-old-", ".pierside-new-", ".pierside-restore-"))]
    what = "; ".join(f"{n} has {_FOLDER_IS[n.split('-')[1]]}" for n in folders) or "nothing but an empty folder of Pierside's is left to delete"
    if users:
        if entry.get("told"):
            return
        entry["told"] = True
        write_json(REPLACING, _replacements())
        one = len(users) == 1
        advice = f"Stop {'it' if one else 'them'} and start any backup or copy of a volume on this engine, or restart Pierside: it then puts the volume right."
        _tell(entry, "error", "Volume left half replaced", f"The contents of {volume} were being replaced when Pierside ended or lost the engine, and {', '.join(users)} {'uses' if one else 'use'} it now, so nothing was changed in it. In the volume: {what}. {advice}")
        return
    _replaced(short)
    _tell(entry, "error", "Volume left half replaced", f"The contents of {volume} were being replaced when Pierside ended or lost the engine, and something wrote to it since, so nothing was changed in it. In the volume: {what}. Move what you need out of there and delete the {'folder' if len(folders) == 1 else 'folders'}.")


# ---- helpers -------------------------------------------------------------------------------------------


async def _ensure_image(docker: aiodocker.Docker) -> None:
    try:
        await docker._query_json(f"images/{HELPER_IMAGE}/json")
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
        log.info("pulling %s", HELPER_IMAGE)
        await docker.images.pull(HELPER_IMAGE)


_live: set[str] = set()  # the names of the helpers at work in this process
_swept: set[str] = set()  # engines whose left-over helpers were removed in this run
_sweeping: dict[str, asyncio.Task] = {}  # helper id -> its removal


async def _remove(docker: aiodocker.Docker, cid: str) -> None:
    try:
        await asyncio.wait_for(_call(docker, f"containers/{cid}", "DELETE", {"force": "true"}), API_S)
    except (aiodocker.DockerError, OSError, TimeoutError) as e:
        if not isinstance(e, aiodocker.DockerError) or e.status not in (404, 409):
            log.warning("can't remove transfer helper %s: %s", cid[:12], e)
            _swept.clear()  # the next transfer looks again


@asynccontextmanager
async def helper(docker: aiodocker.Docker, volume: str, writable: bool):
    """A helper with the volume at /v; removed when the block ends. Refused (XferError) while another Pierside's
    transfer has the volume."""
    await _ensure_image(docker)
    name = f"pierside-xfer-{secrets.token_hex(4)}"
    config = {
        "Image": HELPER_IMAGE,
        "Cmd": ["sleep", "86400"],  # the backstop if the backend dies mid-transfer; sweep removes it sooner
        "Labels": {HELPER_LABEL: XFER_LABEL, OWNER_LABEL: install_id(), f"{HELPER_LABEL}.volume": volume, f"{HELPER_LABEL}.mode": "rw" if writable else "ro"},
        "NetworkDisabled": True,
        "HostConfig": {
            "AutoRemove": True,
            "NetworkMode": "none",
            "Mounts": [{"Type": "volume", "Source": volume, "Target": MOUNT, "ReadOnly": not writable}],
        },
    }
    _live.add(name)  # before it exists: a clean-up that lists it knows it is at work
    try:
        # A cancel (the copy's Cancel, a closed download) while Docker creates it would leave it running
        # with the volume mounted: the creation is let finish and the helper removed.
        creating = asyncio.ensure_future(docker.containers.create(config, name=name))
        try:
            c = await asyncio.shield(creating)
        except asyncio.CancelledError:
            await through(_drop_created(docker, creating))
            raise
        try:
            await c.start()
            await check_alone(docker, volume, c.id, writable)
            yield c.id
        finally:
            await through(_remove(docker, c.id))
    finally:
        _live.discard(name)


async def check_alone(docker: aiodocker.Docker, volume: str, cid: str, writable: bool) -> None:
    """Refuses when another transfer's helper has the volume and one of the two writes. busy.py keeps this
    Pierside's apart; this sees another install's on the same engine."""
    found = await docker._query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [f"{HELPER_LABEL}={XFER_LABEL}", f"{HELPER_LABEL}.volume={volume}"]})})
    for c in found:
        labels, name = c.get("Labels") or {}, hostenv.own_name(c)
        if c["Id"] == cid or not (writable or labels.get(f"{HELPER_LABEL}.mode") == "rw"):
            continue
        if labels.get(OWNER_LABEL) in (None, install_id()) and name not in _live:
            continue  # left over from this install: nobody works with it
        raise XferError(f"Another Pierside is backing up, copying or restoring {volume} right now (its container {name}). Nothing was changed; try again when it is done.", 409)


async def _drop_created(docker: aiodocker.Docker, creating: asyncio.Future) -> None:
    try:
        c = await creating
    except Exception:
        return
    await _remove(docker, c.id)


async def stale(docker: aiodocker.Docker) -> list[str]:
    """The ids of transfer helpers of this install (and unlabelled old ones) that nobody works with any more."""
    found = await asyncio.wait_for(
        docker._query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [f"{HELPER_LABEL}={XFER_LABEL}"]})}), API_S
    )
    return [
        c["Id"] for c in found
        if (c.get("Labels") or {}).get(OWNER_LABEL) in (None, install_id()) and not any(n.lstrip("/") in _live for n in c.get("Names") or [])
    ]


async def sweep(docker: aiodocker.Docker, only: list[str] | None = None) -> None:
    """Remove transfer helpers this install left behind (a backend stopped mid-transfer).
    `only`: just these (found by `stale` at startup), so a transfer started since goes on."""
    if only is None:
        try:
            only = await stale(docker)
        except Exception as e:  # never hold anything up for this
            log.debug("can't sweep transfer helpers: %s", e)
            return
    for cid in only:
        await _sweep_one(docker, cid)


async def _sweep_one(docker: aiodocker.Docker, cid: str) -> None:
    """Once, also when the start-up clean-up and a first transfer find the same one."""
    task = _sweeping.get(cid)
    if task is None:

        async def work() -> None:
            await _settle_left(docker, cid)
            await _remove(docker, cid)

        task = _sweeping[cid] = asyncio.ensure_future(work())
        task.add_done_callback(lambda _t: _sweeping.pop(cid, None))
    await asyncio.shield(task)


async def first_use(docker: aiodocker.Docker, engine: str, *volumes: str) -> None:
    """Before an engine's first transfer in this run: what an earlier run left there is put right and removed
    (at startup only the local engine is looked at). Before every one: volumes left half replaced. `volumes`: those the
    caller holds there."""
    try:
        await repair_left(docker, engine, volumes)
        if engine in _swept:
            return
        for cid in await stale(docker):
            await _sweep_one(docker, cid)
        _swept.add(engine)
    except (aiodocker.DockerError, OSError, TimeoutError, aiohttp.ClientError) as e:
        log.debug("can't sweep transfer helpers: %s", e)


async def _settle_left(docker: aiodocker.Docker, cid: str) -> None:
    """A restore the backend was stopped in: its helper still has the volume."""
    try:
        info = await asyncio.wait_for(docker._query_json(f"containers/{cid}/json"), API_S)
        if ((info.get("Config") or {}).get("Labels") or {}).get(f"{HELPER_LABEL}.mode") == "rw" and (info.get("State") or {}).get("Running"):
            outcome = await asyncio.wait_for(settle(docker, cid), 4 * API_S)
            if outcome is not None and (entry := next((e for e in _replacements() if e["id"] == cid[:12]), None)):
                if outcome != "old":
                    await asyncio.wait_for(_root_of(docker, cid, entry), API_S)
                _replaced(entry["id"])
                _put_right(entry, outcome)
    except (aiodocker.DockerError, fsbrowse.FsError, OSError, TimeoutError) as e:
        log.debug("can't look at a left-over transfer helper: %s", e)


def _runner(docker: aiodocker.Docker, cid: str) -> fsbrowse.Runner:
    async def run(cmd: list[str]) -> tuple[int | None, bytes, bytes]:
        exe = await docker.containers.container(cid).exec(cmd, stdout=True, stderr=True, stdin=False, tty=False)
        out, err = bytearray(), bytearray()
        async with exe.start(detach=False) as stream:
            while (msg := await stream.read_out()) is not None:
                (err if msg.stream == 2 else out).extend(msg.data)
        return await fsbrowse.exit_code(exe, fsbrowse.EXIT_WAIT_S), bytes(out), bytes(err)

    return run


async def is_empty(docker: aiodocker.Docker, cid: str) -> bool:
    out = await fsbrowse.run_script(_runner(docker, cid), 'ls -A "$1" | head -n 1', MOUNT, what="Looking into the volume")
    return not out.strip()


# Replacing a volume's contents: the archive is unpacked into RESTORE beside the old data; only when it was
# whole the old entries move into OLD, RESTORE is renamed to NEW, NEW's entries move up, NEW is renamed to DONE and OLD
# is deleted. All inside the volume, so every move is a rename. `_SETTLE` puts a volume right from any point in
# between: while RESTORE is there the replacement is undone, after that it is finished. OLD is only ever deleted while
# DONE is there; when RESTORE is gone too, its entries go back into the empty volume. $1 the mount, $2 the helper's short id. MADE is a file in
# RESTORE: without it, the folder isn't the one the whole archive went into (something removed it meanwhile, and Docker made
# it again).
_FOLDERS = r"""
cd "$1" || exit 1
tmp=.pierside-restore-$2; old=.pierside-old-$2; new=.pierside-new-$2; fin=.pierside-done-$2; made=.pierside-made-$2
move() {  # every entry of folder $1 into folder $2; fails when one stays
	find "$1" -mindepth 1 -maxdepth 1 ! -name "$tmp" ! -name "$old" ! -name "$new" ! -name "$fin" -exec sh -c 'to=$1; shift; exec mv -f -- "$@" "$to/"' _ "$2" {} +
	[ -z "$(find "$1" -mindepth 1 -maxdepth 1 ! -name "$tmp" ! -name "$old" ! -name "$new" ! -name "$fin" | head -n 1)" ]
}
"""
_PREPARE = _FOLDERS + r"""
mkdir "$tmp" && : > "$tmp/$made"
"""
_SWAP = _FOLDERS + r"""
[ -f "$tmp/$made" ] || { echo "Something else removed the unpacked files meanwhile" >&2; exit 1; }
rm -f -- "$tmp/$made" || exit 1
mkdir "$old" && move . "$old" || exit 1
mv "$tmp" "$new" || exit 1
move "./$new" . && mv "$new" "$fin" || exit 1
rm -rf "$old" && rmdir "$fin"
"""
_SETTLE = _FOLDERS + r"""
if [ -d "$fin" ]; then  # all of the new contents are up: only the old ones' deletion was left
	rm -rf "$old" && rmdir "$fin" && echo new
elif [ -d "$new" ]; then
	move "./$new" . && mv "$new" "$fin" && rm -rf "$old" && rmdir "$fin" && echo new
elif [ -d "$tmp" ]; then
	if [ -d "$old" ]; then move "./$old" . && rmdir "$old" || exit 1; fi
	rm -rf "$tmp" && echo old
elif [ -d "$old" ]; then  # the unpacked files are gone: the old ones go back, unless there is something else by now
	[ -z "$(find . -mindepth 1 -maxdepth 1 ! -name "$old" | head -n 1)" ] || { echo "the old contents are in $old" >&2; exit 1; }
	move "./$old" . && rmdir "$old" && echo old
fi
"""
_LEFT = _FOLDERS + r"""
for f in "$tmp" "$old" "$new" "$fin"; do if [ -d "$f" ]; then echo "$f"; fi; done
"""
# Before _SETTLE when the replacement broke off some time ago. The moves are renames, so no name is both in the volume and in
# the folder it moves out of, unless something made it anew since: what is there would be overwritten.
_CAREFUL = _FOLDERS + r"""
from=""
if [ -d "$fin" ]; then :; elif [ -d "$new" ]; then from=$new; elif [ -d "$old" ]; then from=$old; fi
if [ -n "$from" ] && {
	[ -n "$(find "$from" -mindepth 1 -maxdepth 1 -exec sh -c 'for p; do n=${p##*/}; if [ -e "./$n" ] || [ -L "./$n" ]; then echo used; fi; done' _ {} + | head -n 1)" ] ||
	{ [ ! -d "$new" ] && [ ! -d "$tmp" ] && [ -n "$(find . -mindepth 1 -maxdepth 1 ! -name "$old" | head -n 1)" ]; }
}; then echo used; else
"""
_FOLDER_IS = {"old": "its old contents, or a part of them", "new": "new contents that weren't moved up yet", "restore": "new contents, perhaps not all"}


async def replace_contents(
    docker: aiodocker.Docker, cid: str, chunks: AsyncIterator[bytes], root: "RootEntry", on_swap: Callable[[], None] | None = None,
    before_swap: Callable[[], Awaitable[None]] | None = None, *, engine: str, volume: str,
) -> None:
    """Unpack an archive in place of what a writable helper's volume holds, /v's owner and mode (`root`) too. The old data goes only once the
    whole archive is there; on any failure or cancel it is as before. Needs room for both meanwhile. `before_swap` may still refuse then."""
    run, short = _runner(docker, cid), cid[:12]
    _working.add(short)
    entry: dict = {"engine": engine, "volume": volume, "id": short}
    _replacements().append(entry)
    try:
        write_json(REPLACING, _replacements())
        await fsbrowse.run_script(run, _PREPARE, MOUNT, short, what="Preparing the volume")
        await write_tar(docker, cid, chunks, f"{MOUNT}/.pierside-restore-{short}")
        if before_swap:
            await before_swap()
        if on_swap:
            on_swap()
        if root.uid is not None:
            entry["root"] = [root.uid, root.gid, root.mode]
            write_json(REPLACING, _replacements())

        async def finish() -> None:
            await fsbrowse.run_script(run, _SWAP, MOUNT, short, what="Replacing the volume's contents")
            await set_root(docker, cid, root)

        # Not cut short by a cancel: it would go on in the helper while _SETTLE runs. A cancel that comes
        # now is too late, and the replacement counts as done.
        await through(finish(), late_ok=True)
        _replaced(short)
    except BaseException as e:

        async def undo() -> None:
            if await settle(docker, cid) is not None:
                _replaced(short)
                return
            _working.discard(short)
            from app.services import recreate  # late: it calls start_left

            recreate.engine_lost(engine)

        await through(undo())
        if isinstance(e, XferError) and "no space left" in str(e).lower():
            raise XferError("There isn't enough room: the new contents are unpacked beside the old ones, which are deleted only afterwards. Nothing was changed.", 507) from None
        raise
    finally:
        _working.discard(short)


def still_unused(docker: aiodocker.Docker, volume: str, cid: str, known: list[str]) -> Callable[[], Awaitable[None]]:
    """`replace_contents`' last look: nobody else began to use the volume since the transfer began (`known`: the ids of
    containers that ran with it then and weren't to be stopped). busy.py doesn't see the user's terminal."""

    async def look() -> None:
        await check_alone(docker, volume, cid, True)
        names = [u["name"] for u in await running_users(docker, volume) if u["id"] not in known]
        if names:
            one = len(names) == 1
            raise XferError(f"{', '.join(names)} {'was' if one else 'were'} started meanwhile and {'uses' if one else 'use'} the volume {volume}. Its contents are as they were; stop {'it' if one else 'them'} and try again.", 409)

    return look


async def settle(docker: aiodocker.Docker, cid: str) -> str | None:
    """After a replacement that broke off: the volume with its old contents, or with all of the new ones. Which of them it
    put right ("old", "new", "" for nothing to do), None when it couldn't."""
    outcome = None
    for attempt in range(2):  # again: Docker may still have been unpacking when the first one ran
        try:
            said = await fsbrowse.run_script(_runner(docker, cid), _SETTLE, MOUNT, cid[:12], what="Tidying up the volume")
            outcome = said.decode().strip() or outcome or ""
        except (fsbrowse.FsError, aiodocker.DockerError, OSError) as e:
            outcome = None
            log.warning("can't tidy up a volume after a transfer broke off (helper %s): %s", cid[:12], e)
        if not attempt:
            await asyncio.sleep(0.5)
    return outcome


async def set_root(docker: aiodocker.Docker, cid: str, root: "RootEntry") -> None:
    """Give /v the owner and mode the archive's root entry had."""
    if root.uid is None:
        return
    await fsbrowse.run_script(
        _runner(docker, cid), 'chown "$2:$3" "$1" && chmod "$4" "$1"', MOUNT, str(root.uid), str(root.gid), format(root.mode, "o"), what="Setting the volume's owner"
    )


# ---- streams -------------------------------------------------------------------------------------------


async def read_tar(docker: aiodocker.Docker, cid: str) -> AsyncIterator[bytes]:
    """The volume's contents as a tar (entries ./…), from a helper's /v. Raises when the archive isn't whole:
    a file that gets shorter while Docker reads it ends Docker's archive there, without an error."""
    async with docker._query(f"containers/{cid}/archive", params={"path": MOUNT + "/."}, timeout=STREAM_TIMEOUT) as resp:
        check = TarCheck()
        async for chunk in check.watch(resp.content.iter_chunked(CHUNK)):
            yield chunk
        if not check.whole:
            at = f" at {check.name}" if check.name else ""
            raise XferError(f"The volume couldn't be read to its end: it stopped{at}. A file that gets shorter while it is read does this; stop the containers using the volume and try again.", 502)


@asynccontextmanager
async def reading(docker: aiodocker.Docker, cid: str):
    """`read_tar`, ended with the block. Always inside `helper`: Docker holds a container while its archive is read, so
    with the stream of a broken-off download still open, removing the helper (and starting the user's containers)
    waited 30 s, and the helper stayed."""
    chunks = read_tar(docker, cid)

    async def end() -> None:
        try:
            await chunks.aclose()
        except RuntimeError as e:  # its reader is just being cancelled, which ends it too
            log.debug("ending an archive stream: %s", e)

    try:
        yield chunks
    finally:
        await through(end())


async def write_tar(docker: aiodocker.Docker, cid: str, chunks: AsyncIterator[bytes], path: str = MOUNT) -> None:
    """Unpack a tar into a writable helper's /v, or a folder in it (owners as in the archive). When `chunks` itself fails (the
    upload broke off, a cut-off .tar.gz, the source engine went away), aiohttp reports a failed request
    to the engine: that failure is raised instead, since it's the reason."""
    failed: list[BaseException] = []

    async def source():
        try:
            async for chunk in chunks:
                yield chunk
        except Exception as e:
            failed.append(e)
            raise

    try:
        async with docker._query(
            f"containers/{cid}/archive", method="PUT", params={"path": path}, data=source(), headers={"Content-Type": "application/x-tar"}, timeout=STREAM_TIMEOUT
        ):
            pass
        if failed:  # the engine had answered before the source failed
            raise failed[0]
    except Exception as e:
        if failed:
            raise failed[0] from None
        if isinstance(e, aiodocker.DockerError):
            raise XferError(f"The engine couldn't unpack the archive: {docker_message(e)}", 422) from None
        raise


async def gzip(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    z = zlib.compressobj(GZIP_LEVEL, zlib.DEFLATED, 31)  # 31: the gzip format
    async for chunk in chunks:
        out = await asyncio.to_thread(z.compress, chunk)  # not on the event loop: GBs go through here
        if out:
            yield out
    yield z.flush()


async def gunzip_if_needed(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """A .tar.gz unpacked, a .tar passed on as it is (told apart by gzip's magic bytes). A .tar.gz may be several
    gzip files in a row (pigz, bgzip, `cat a.gz b.gz`), and may have zeros after the last one, as gzip accepts."""
    it = chunks.__aiter__()
    head = b""
    async for chunk in it:
        head += chunk
        if len(head) >= 2:
            break
    if head[:2] != b"\x1f\x8b":
        if head:
            yield head
        async for chunk in it:
            yield chunk
        return
    z = zlib.decompressobj(31)
    between = False  # one gzip file has ended and no other has begun

    def unpack(data: bytes) -> list[bytes]:
        nonlocal z, between
        out = []
        while data:
            if between:
                data = data.lstrip(b"\0")
                if not data:
                    break
                z, between = zlib.decompressobj(31), False
            out.append(z.decompress(data))
            data = z.unused_data
            between = z.eof
        return [o for o in out if o]

    try:
        for out in await asyncio.to_thread(unpack, head):
            yield out
        async for chunk in it:
            for out in await asyncio.to_thread(unpack, chunk):
                yield out
        if not between:
            raise XferError("The file ends before its compressed data does (cut off?)", 422)
    except zlib.error as e:
        raise XferError(f"The file isn't a valid .tar.gz: {e}", 422) from None


class TarCheck:
    """Follows a tar's headers as it passes, to know whether it is whole: every entry complete, then the
    end marker (a block of zeros where a header would be). Docker doesn't tell: reading a volume, it ends
    the archive at a file that got shorter, and unpacking one it accepts an archive cut off between two
    files, or no data at all. Looking for zeros at the end isn't enough either (a cut-off file of zeros)."""

    HEADER_ONLY = b"123456"  # links, devices, folders, FIFOs: no data, whatever their size field says
    META_MAX = 1024 * 1024  # as Go's archive/tar, which Docker uses

    def __init__(self) -> None:
        self.ended = False
        self.entries = 0
        self.name = ""  # the last entry's, for messages
        self._head = bytearray()  # the header being read
        self._skip = 0  # bytes of data (and padding) left to pass
        self._meta: bytearray | None = None  # a PAX header's or long name's data, being read
        self._meta_len = 0
        self._meta_type = b""
        self._size: int | None = None  # the next entry's, from its PAX header
        self._long_name = ""
        self._sparse = False  # an old GNU sparse map goes on in the next block
        self._ids: dict[bytes, int] = {}  # the next entry's uid and gid, from its PAX header
        self.first: tuple[str, bytes, int, int, int] | None = None  # the first entry: name, type, uid, gid, mode

    @property
    def whole(self) -> bool:
        return self.ended and self.entries > 0

    async def watch(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            self.feed(chunk)
            yield chunk

    def feed(self, chunk: bytes) -> None:
        pos, end = 0, len(chunk)
        while pos < end and not self.ended:
            if self._skip:
                n = min(self._skip, end - pos)
                if self._meta is not None:
                    self._meta += chunk[pos : pos + n]
                self._skip -= n
                pos += n
                if not self._skip and self._meta is not None:
                    self._end_meta()
                continue
            n = min(512 - len(self._head), end - pos)
            self._head += chunk[pos : pos + n]
            pos += n
            if len(self._head) == 512:
                head = bytes(self._head)
                self._head.clear()
                self._block(head)

    def _block(self, h: bytes) -> None:
        if self._sparse:
            self._sparse = h[504] != 0
            if not self._sparse:
                self._skip = self._pending
            return
        if not any(h):
            self.ended = True
            return
        self._verify(h)
        kind, size = h[156:157], self._number(h[124:136])
        if kind in (b"x", b"g", b"L", b"K"):
            if size > self.META_MAX:
                raise XferError("The archive has a file header that is too long", 422)
            self._meta, self._meta_len, self._meta_type = bytearray(), size, kind
            self._skip = -(-size // 512) * 512
            if not size:
                self._meta = None
            return
        if self._size is not None:
            size = self._size
        name = self._long_name or self._text(h[0:100])
        if not self.entries:
            self.first = (name, kind, self._ids.get(b"uid", self._number(h[108:116])), self._ids.get(b"gid", self._number(h[116:124])), self._number(h[100:108]) & 0o7777)
        self._size, self._long_name, self._ids = None, "", {}
        self.name = name.removeprefix("./") or "the volume's folder"
        self.entries += 1
        blocks = 0 if kind in self.HEADER_ONLY and kind else -(-size // 512) * 512
        if kind == b"S" and h[482]:
            self._sparse, self._pending = True, blocks
        else:
            self._skip = blocks

    def _end_meta(self) -> None:
        data, self._meta = bytes(self._meta[: self._meta_len]), None
        if self._meta_type == b"L":
            self._long_name = self._text(data)
        elif self._meta_type == b"x":
            while data:  # records "<length> <key>=<value>\n"
                digits, _, _ = data.partition(b" ")
                if not digits.isdigit() or not len(digits) < int(digits) <= len(data):
                    raise XferError("The archive has a file header that can't be read", 422)
                key, _, value = data[len(digits) + 1 : int(digits) - 1].partition(b"=")
                data = data[int(digits) :]
                if key == b"size":
                    if not value.isdigit():
                        raise XferError("The archive has a file header that can't be read", 422)
                    self._size = int(value)
                elif key in (b"uid", b"gid") and value.isdigit():
                    self._ids[key] = int(value)
                elif key == b"path":
                    self._long_name = value.decode("utf-8", "replace")

    @staticmethod
    def _text(field: bytes) -> str:
        return field.split(b"\0", 1)[0].decode("utf-8", "replace")

    @staticmethod
    def _number(field: bytes) -> int:
        """Octal, or binary with the top bit set (sizes of 8 GB and more)."""
        if field[0] & 0x80:
            n = int.from_bytes(bytes([field[0] & 0x7F]) + field[1:], "big")
            if field[0] & 0x40:
                raise XferError("The archive has a file header that can't be read", 422)
            return n
        text = field.replace(b"\0", b" ").strip()
        try:
            n = int(text or b"0", 8)
        except ValueError:
            n = -1
        if n < 0:
            raise XferError("The archive has a file header that can't be read", 422)
        return n

    def _verify(self, h: bytes) -> None:
        try:
            want = int(h[148:156].replace(b"\0", b" ").strip() or b"0", 8)
        except ValueError:
            want = -1
        have = sum(h) - sum(h[148:156]) + 8 * 32
        if want != have and want != have - 256 * sum(b > 127 for i, b in enumerate(h) if not 148 <= i < 156):  # old tars summed signed bytes
            raise XferError("The file isn't a .tar or .tar.gz that can be unpacked" if not self.entries else f"The archive is damaged after {self.name}", 422)


async def whole_archive(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The archive of a backup file, passed on; raises at its end when it isn't whole."""
    check = TarCheck()
    async for chunk in check.watch(chunks):
        yield chunk
    if check.whole:
        return
    if not check.entries:
        raise XferError("The file holds no backup: there is nothing in it", 422)
    raise XferError(f"The backup isn't whole: it ends at {check.name} (cut off?)", 422)


class RootEntry:
    """Reads the archive's first entry as it passes: the root folder ./ with its owner and mode."""

    def __init__(self) -> None:
        self.uid: int | None = None
        self.gid: int | None = None
        self.mode = 0o755
        self._check: TarCheck | None = TarCheck()  # until the first entry: an owner above 2097151 is in a header of its own

    async def watch(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for chunk in chunks:
            if self._check is not None:
                self._look(self._check, chunk)
            yield chunk

    def _look(self, check: TarCheck, chunk: bytes) -> None:
        over = False
        try:
            check.feed(chunk)
        except XferError:  # said by the check of the whole archive
            over = True
        if check.first:
            name, kind, uid, gid, mode = check.first
            if name in ("./", ".") and kind == b"5":
                self.uid, self.gid, self.mode = uid, gid, mode
        if over or check.first or check.ended:
            self._check = None


async def counted(chunks: AsyncIterator[bytes], job: dict) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        job["bytes"] += len(chunk)
        yield chunk
