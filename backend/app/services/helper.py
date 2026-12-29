"""Short-lived helper containers for volume contents.

Browsing uses one helper per volume with the volume mounted READ-ONLY at /v (alpine, no network).
Changes (upload, edit, new file/folder, delete) go through a separate helper that mounts the volume
writable, created only when the user changes something. Both are reused while in use, removed after
HELPER_IDLE_S of inactivity, on backend shutdown, and on startup (stale ones). Safety net if the
backend dies: helpers end by themselves when nobody renews them (KEEP_CMD, AutoRemove).

Every helper that clean-up may remove (label `com.pierside.helper=true`, here and in hostfs, hostperf,
the debug and root shells) carries its install's id (`helper_labels`), and clean-up removes only this
install's helpers and unlabelled ones from before owner labels. Another install on the same engine (a
local build next to the published image, or another computer using the same SSH server) keeps its own,
even while they are in use; it removes them itself, and KEEP_CMD is the backstop.
"""

import asyncio
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import quote

import aiodocker

from app.services import docker_client
from app.services.docker_client import get_docker, query_json
from app.services.engines import DATA_DIR, engines
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.helper")

HELPER_IMAGE = "alpine:3.20"
HELPER_LABEL = "com.pierside.helper"
OWNER_LABEL = f"{HELPER_LABEL}.owner"  # the install that made the helper (install_id)
RUN_LABEL = f"{HELPER_LABEL}.run"  # and its stay on that engine (`stale_helpers`)
INSTALL_FILE = os.path.join(DATA_DIR, "install.json")  # /data is per install (each has its own volume)
HELPER_IDLE_S = 60
MOUNT = "/v"

_helpers: dict[tuple[str, bool], tuple[str, float]] = {}  # (volume, writable) -> (container id, last used)
_locks: dict[str, asyncio.Lock] = {}
_reaper: asyncio.Task | None = None
# Helpers in use by a request that outlives helper_for() (a download, an upload, a measurement):
# container id -> what holds it. The reapers (here and in hostfs.py) leave them alone meanwhile.
_leases: dict[str, list[str]] = {}
_install_id: str | None = None
_run = secrets.token_hex(4)  # new for every start of the backend and every engine switch


def install_id() -> str:
    """This install's id, kept in /data so that it stays the same across restarts and updates."""
    global _install_id
    if _install_id is None:
        try:
            with open(INSTALL_FILE, encoding="utf-8") as f:
                value = json.load(f)["id"]
            if not isinstance(value, str) or not value:
                raise ValueError("no id in it")
            _install_id = value
        except FileNotFoundError:
            _install_id = _new_install_id()
        except (OSError, ValueError, KeyError, TypeError) as e:
            keep_unreadable(INSTALL_FILE, e)
            _install_id = _new_install_id()
    return _install_id


def _new_install_id() -> str:
    value = secrets.token_hex(8)
    try:
        write_json(INSTALL_FILE, {"id": value})
    except OSError as e:
        # Kept for this run only: after a restart this run's helpers look like another install's and
        # end by themselves.
        log.warning("can't keep this install's id in %s: %s", INSTALL_FILE, e)
    return value


def helper_labels(**extra: str) -> dict:
    """The labels of a helper that clean-up may remove: helper, owner (this install), and `extra`."""
    return {HELPER_LABEL: "true", OWNER_LABEL: install_id(), RUN_LABEL: _run, **extra}


def _ours(labels: dict | None) -> bool:
    """Whether clean-up may remove a helper: this install's, or one made before helpers had an owner."""
    owner = (labels or {}).get(OWNER_LABEL)
    return owner is None or owner == install_id()


def from_before(labels: dict | None) -> bool:
    """Whether something with an owner label was made before this backend started or last switched engines."""
    return (labels or {}).get(RUN_LABEL) != _run


def busy(cid: str, kind: str | None = None) -> bool:
    """Whether a request is using this helper (of the given kind, if given)."""
    held = _leases.get(cid) or []
    return bool(held) if kind is None else kind in held


def only_held_by(cid: str, kind: str) -> bool:
    held = _leases.get(cid) or []
    return bool(held) and all(k == kind for k in held)


@asynccontextmanager
async def lease(cid: str, kind: str = "transfer"):
    """Keep a helper while a long request uses it."""
    _leases.setdefault(cid, []).append(kind)
    try:
        yield cid
    finally:
        held = _leases.get(cid) or []
        if kind in held:
            held.remove(kind)
        if not held:
            _leases.pop(cid, None)
        _touch(cid)


def _touch(cid: str) -> None:
    """Restart the idle clock of a helper (its last request just ended)."""
    for key, (known, _last) in list(_helpers.items()):
        if known == cid:
            _helpers[key] = (cid, time.monotonic())


async def leased_stream(cid: str, chunks):
    """Yield from `chunks` while holding the helper."""
    async with lease(cid):
        async for chunk in chunks:
            yield chunk


# A helper lives while it is renewed: it ends by itself KEEP_S after the last time (the backend died, or
# lost the engine), and one at work is renewed by its reaper, however long the work takes.
KEEP_S = 30 * 60
RENEW_S = 10 * 60
KEEP_CMD = ["sh", "-c", f"touch /keep; while [ -e /keep ]; do rm /keep; sleep {KEEP_S} & wait $!; done"]
_renewed: dict[str, float] = {}  # helper -> when, monotonic (its first renewal: at the reaper's first look)


async def renew(docker: aiodocker.Docker, cid: str) -> None:
    """Let a helper that is in use live on (called by the reapers, every few seconds)."""
    now = time.monotonic()
    if now - _renewed.get(cid, float("-inf")) < RENEW_S:
        return
    try:
        async with asyncio.timeout(10):
            exe = await docker.containers.container(cid).exec(["touch", "/keep"], user="0")
            async with exe.start(detach=False) as stream:
                await stream.read_out()
        _renewed[cid] = now
    except Exception as e:
        log.debug("can't renew helper %s: %s", cid[:12], e)  # tried again at the next look


async def _ensure_image() -> None:
    try:
        await query_json(f"images/{HELPER_IMAGE}/json")
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
        log.info("pulling %s", HELPER_IMAGE)
        await get_docker().images.pull(HELPER_IMAGE)


async def _create(volume: str, writable: bool) -> str:
    # Docker would make a volume that isn't there: opening the files of one just deleted brought it back.
    await query_json(f"volumes/{quote(volume, safe='')}")
    await _ensure_image()
    name = f"pierside-helper-{secrets.token_hex(4)}"
    config = {
        "Image": HELPER_IMAGE,
        "Cmd": KEEP_CMD,
        "Labels": helper_labels(**{f"{HELPER_LABEL}.volume": volume, f"{HELPER_LABEL}.mode": "rw" if writable else "ro"}),
        "NetworkDisabled": True,
        "HostConfig": {
            "AutoRemove": True,
            "NetworkMode": "none",
            "Mounts": [{"Type": "volume", "Source": volume, "Target": MOUNT, "ReadOnly": not writable}],
        },
    }
    c = await get_docker().containers.create(config, name=name)
    await c.start()
    return c.id


async def helper_for(volume: str, writable: bool = False) -> str:
    """Return a running helper container id for the volume (creating one if needed).
    Read-only unless `writable` (only for changing the volume's contents). Work that may take longer than
    HELPER_IDLE_S holds it: `using`, or `lease`."""
    key = (volume, writable)
    lock = _locks.setdefault(f"{volume}\0{writable}", asyncio.Lock())
    async with lock:
        entry = _helpers.get(key)
        if entry:
            try:
                info = await query_json(f"containers/{entry[0]}/json")
                if (info.get("State") or {}).get("Running"):
                    _helpers[key] = (entry[0], time.monotonic())
                    return entry[0]
            except aiodocker.DockerError:
                pass
        cid = await _create(volume, writable)
        _helpers[key] = (cid, time.monotonic())
        _start_reaper()  # only now: it ends when there is no helper
        return cid


@asynccontextmanager
async def using(volume: str, writable: bool = False):
    """`helper_for`, held until the work with it is done: the idle clean-up leaves it alone, however long
    that takes."""
    async with lease(await helper_for(volume, writable)) as cid:
        yield cid


# ---- removing -----------------------------------------------------------------------------------------
# A server can be out of reach just when a helper is to go. Forgotten then, it would hold its volume or
# folder until it ends by itself, so what couldn't be removed is tried again as long as its engine is the
# active one (after a switch back: `stale_helpers`).

Step = tuple[str, dict]  # one deletion: API path, parameters
REMOVE_S = 30  # one deletion; a server that doesn't answer must not hold up what waits for it
RETRY_S = (10, 20, 40, 60)
_left: dict[str, tuple[str, list[Step]]] = {}  # helper -> (its engine, what is still to delete)
_retrying: asyncio.Task | None = None


async def _delete(docker: aiodocker.Docker, steps: list[Step]) -> list[Step]:
    """Delete one after another; what is left from the first that failed on. Gone, or already going: done."""
    for i, (path, params) in enumerate(steps):
        try:
            async with asyncio.timeout(REMOVE_S):
                await docker._query_json(path, method="DELETE", params=params)
        except aiodocker.DockerError as e:
            if e.status not in (404, 409):
                log.warning("can't delete %s (yet): %s", path, e)
                return steps[i:]
        except Exception as e:  # not reachable
            log.warning("can't delete %s (yet): %s", path, str(e) or type(e).__name__)
            return steps[i:]
    return []


async def discard(docker: aiodocker.Docker, cid: str, steps: list[Step] | None = None) -> None:
    """Remove helper `cid` (`steps`: with what else belongs to it), later if it can't be done now."""
    _renewed.pop(cid, None)
    steps = [(f"containers/{cid}", {"force": "true"})] if steps is None else steps
    engine, active = engines.active_id, docker is docker_client._docker
    left = await _delete(docker, steps)
    if left and active:
        _keep_trying(cid, engine, left)


async def _remove(cid: str) -> None:
    await discard(get_docker(), cid)


def remove_when_idle(cid: str) -> None:
    """Remove a helper on the active engine as soon as nothing uses it any more."""
    _keep_trying(cid, engines.active_id, [(f"containers/{cid}", {"force": "true"})])


def _keep_trying(cid: str, engine: str, steps: list[Step]) -> None:
    global _retrying
    _left[cid] = (engine, steps)
    if _retrying is None or _retrying.done():
        _retrying = asyncio.create_task(_try_again(), name="helper-leftovers")


async def _try_again() -> None:
    tries = 0
    while _left:
        await asyncio.sleep(RETRY_S[min(tries, len(RETRY_S) - 1)])
        tries += 1

        async def one(cid: str, engine: str, steps: list[Step]) -> None:
            nonlocal tries
            if engine != engines.active_id:
                _left.pop(cid, None)
            elif busy(cid):
                await renew(get_docker(), cid)
                tries = 0
            elif left := await _delete(get_docker(), steps):
                _left[cid] = (engine, left)
            else:
                _left.pop(cid, None)

        await asyncio.gather(*(one(cid, *entry) for cid, entry in list(_left.items())), return_exceptions=True)


def _start_reaper() -> None:
    global _reaper
    if _reaper is None or _reaper.done():
        _reaper = asyncio.create_task(_reap_loop(), name="helper-reaper")


async def _reap_loop() -> None:
    while _helpers:
        await asyncio.sleep(10)
        now = time.monotonic()
        for key, (cid, last) in list(_helpers.items()):
            if busy(cid):
                _helpers[key] = (cid, now)  # in use: its idle time starts when the request ends
                await renew(get_docker(), cid)
            elif now - last > HELPER_IDLE_S:
                _helpers.pop(key, None)
                await _remove(cid)


def forget_helpers() -> None:
    """After an engine switch: the volume helpers known belong to the engine left (and the debug
    helpers of the Files tab, with the containers routed to them)."""
    from app.services import debughelper, snapshot

    global _run
    _run = secrets.token_hex(4)
    _helpers.clear()
    debughelper.forget()
    snapshot.forget()


async def stale_helpers(before: bool = False) -> list[str]:
    """The ids of every helper container of this install (and unlabelled old ones) on the active engine.
    `before`: only those from before this backend started or came to this engine."""
    found = await query_json("containers/json", params={"all": "1", "filters": f'{{"label":["{HELPER_LABEL}=true"]}}'})
    return [c["Id"] for c in found if _ours(c.get("Labels")) and (not before or from_before(c.get("Labels")))]


async def remove_all_helpers(only: list[str] | None = None) -> None:
    """Remove every helper container of this install on the active engine (see the module's docstring).
    `only`: just these (the ones `stale_helpers` found at startup), so a helper made since then stays."""
    if only is None:
        _helpers.clear()
        try:
            only = await stale_helpers()
        except Exception:
            return
    await asyncio.gather(*(_remove(cid) for cid in only), return_exceptions=True)


async def remove_idle_volume_helpers() -> None:
    """Before a volume prune: the volume browser's helpers keep volumes "in use". Remove those that are
    idle, but not one serving a download or upload right now, nor any other helper (Server files and
    disk, debug shells, AI access, port forwards), which may be in use too."""
    for key, (cid, _last) in list(_helpers.items()):
        if not busy(cid):
            _helpers.pop(key, None)
    try:
        found = await query_json("containers/json", params={"all": "1", "filters": f'{{"label":["{HELPER_LABEL}=true"]}}'})
    except Exception:
        return
    idle = [c["Id"] for c in found if f"{HELPER_LABEL}.volume" in (c.get("Labels") or {}) and _ours(c.get("Labels")) and not busy(c["Id"])]
    await asyncio.gather(*(_remove(cid) for cid in idle), return_exceptions=True)


async def release_volume(volume: str) -> None:
    """Drop the helpers for a volume (e.g. before deleting the volume): the known ones, and by their label
    any that was forgotten."""
    ids = {entry[0] for writable in (False, True) if (entry := _helpers.pop((volume, writable), None))}
    try:
        async with asyncio.timeout(10):
            found = await query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [f"{HELPER_LABEL}=true", f"{HELPER_LABEL}.volume={volume}"]})})
        ids.update(c["Id"] for c in found if _ours(c.get("Labels")))
    except (aiodocker.DockerError, OSError, asyncio.TimeoutError) as e:
        log.debug("can't look for helpers of volume %s: %s", volume, e)  # Docker says if one still holds it
    await asyncio.gather(*(_remove(cid) for cid in ids))
