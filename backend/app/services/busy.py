"""What Pierside is working on right now, so that two actions never get in each other's way.

A backup that starts "its" container again in the middle of a restore, a container deleted while it is being
replaced (and running again a moment later), two restores into one volume: each did its own part right and
destroyed the other's. So whoever works on a volume or a container for longer than one Docker call says so
here, and whoever wants to change one asks first:

  - a volume is `read` (backup, a copy's source; several at a time) or `replaced` (restore, a copy's target; alone)
  - a container is `replaced` (recreate, edit; alone, with everything that shares its network) or `kept stopped`
    (a transfer with "stop"; counted: volumexfer.stopped stops it for the first and starts it after the last)

Taken all at once or not at all and never waited for: the second one gets `Busy` (409), whose text says what is
going on. In memory only; what must survive a crash is in recreating.json (recreate.py) and stopped.json
(volumexfer.py). It can't see the user's terminal, Compose on the user's computer or another Pierside.
"""

import time
from contextlib import contextmanager
from dataclasses import dataclass, field


class Busy(Exception):
    """Something else is going on with it. The message is for the user."""

    status = 409


@dataclass
class _Volume:
    kind: str  # "read" | "replaced"
    why: str  # "a backup", "a restore", "a copy to x"
    since: float = field(default_factory=time.time)


@dataclass
class _Container:
    kind: str  # "replaced" | "stopped"
    name: str
    owner: str = ""  # replaced: the id of the container whose replacement it belongs to
    why: list[str] = field(default_factory=list)  # stopped: one for each transfer that needs it stopped
    down: bool = False  # stopped: a transfer has sent the stop
    since: float = field(default_factory=time.time)


_volumes: dict[tuple[str, str], list[_Volume]] = {}
_containers: dict[tuple[str, str], _Container] = {}


def _at(since: float) -> str:
    """For how long, not since when: the backend's clock may be in another time zone than the user."""
    minutes = int((time.time() - since) // 60)
    return "just now" if minutes < 1 else f"{minutes} minute{'' if minutes == 1 else 's'} ago"


# ---- volumes -------------------------------------------------------------------------------------------


def _volume_error(name: str, held: _Volume) -> Busy:
    doing = "read for" if held.kind == "read" else "replaced by"
    return Busy(f"The volume {name} is being {doing} {held.why} (started {_at(held.since)}). Wait until that is done, or cancel it. Nothing was changed.")


def check_volume(engine: str, name: str, change: bool = False) -> None:
    """Raises Busy while the volume is being replaced; with `change` False also while it is read. `change`: for a
    change to files in it, which a backup only sees or doesn't see."""
    for held in _volumes.get((engine, name)) or []:
        if held.kind == "replaced" or not change:
            raise _volume_error(name, held)


@contextmanager
def volumes(engine: str, name: str, kind: str, why: str):
    """Hold a volume for the block: `kind` "read" or "replaced"."""
    key = (engine, name)
    for held in _volumes.get(key) or []:
        if kind == "replaced" or held.kind == "replaced":
            raise _volume_error(name, held)
    mine = _Volume(kind, why)
    _volumes.setdefault(key, []).append(mine)
    try:
        yield
    finally:
        left = [h for h in _volumes.get(key) or [] if h is not mine]
        if left:
            _volumes[key] = left
        else:
            _volumes.pop(key, None)


# ---- containers ----------------------------------------------------------------------------------------


def _container_error(c: _Container) -> Busy:
    name = c.name or "The container"
    if c.kind == "stopped":
        return Busy(f"{name} is stopped for {c.why[0]} (started {_at(c.since)}) and starts again after it. Wait until that is done, or cancel it. Nothing was changed.")
    return Busy(f"{name} is being replaced by a new container (started {_at(c.since)}). Wait until that is done. Nothing was changed.")


def _find(engine: str, ref: str) -> _Container | None:
    """By id, the start of one (12 characters or more), or name."""
    ref = (ref or "").lstrip("/")
    if held := _containers.get((engine, ref)):
        return held
    if not ref:
        return None
    return next((c for (e, cid), c in _containers.items() if e == engine and ((len(ref) >= 12 and cid.startswith(ref)) or c.name == ref)), None)


def check_containers(engine: str, *refs: str) -> None:
    """Raises Busy when one of these (ids or names) is being replaced or kept stopped. Asked for all of
    them before the first one is changed."""
    for ref in refs:
        if held := _find(engine, ref):
            raise _container_error(held)


def held(engine: str, ref: str) -> bool:
    return _find(engine, ref) is not None


def is_replaced(engine: str, cid: str) -> bool:
    c = _containers.get((engine, cid))
    return c is not None and c.kind == "replaced"


@contextmanager
def replacing(engine: str, cid: str, name: str = ""):
    """Hold a container for its replacement, with what `extend` adds to it."""
    if c := _containers.get((engine, cid)):
        raise _container_error(c)
    _containers[(engine, cid)] = _Container("replaced", name, owner=cid)
    try:
        yield
    finally:
        for key in [k for k, c in _containers.items() if k[0] == engine and c.kind == "replaced" and c.owner == cid]:
            del _containers[key]


def extend(engine: str, owner: str, more: dict[str, str]) -> None:
    """More containers (id -> name) that belong to the replacement of `owner`: those that share its network, the
    new one. All or none. Nothing happens when nobody holds `owner` (a replacement outside `replacing`)."""
    if not is_replaced(engine, owner):
        return
    for cid in more:
        c = _containers.get((engine, cid))
        if c is not None and not (c.kind == "replaced" and c.owner == owner):
            raise _container_error(c)
    for cid, name in more.items():
        c = _containers.setdefault((engine, cid), _Container("replaced", name, owner=owner))
        c.name = name


# Kept stopped: `join` before the first stop, `leave` after the last use. The stop and the start themselves are
# volumexfer's, under a lock per container.


def join(engine: str, containers: dict[str, str], why: str) -> None:
    """A transfer needs these (id -> name) stopped. All or none."""
    for cid in containers:
        c = _containers.get((engine, cid))
        if c is not None and c.kind == "replaced":
            raise _container_error(c)
    for cid, name in containers.items():
        _containers.setdefault((engine, cid), _Container("stopped", name)).why.append(why)


def stop_sent(engine: str, cid: str) -> bool:
    """Whether a transfer has stopped it already; from now on, yes."""
    c = _containers[(engine, cid)]
    was, c.down = c.down, True
    return was


def leave(engine: str, cid: str, why: str) -> bool:
    """One transfer less that needs it stopped. True: it was the last, and the container has to be started
    (call `started` when it was; until then it stays held)."""
    c = _containers[(engine, cid)]
    c.why.remove(why)
    if c.why:
        return False
    if not c.down:  # cancelled before it was stopped
        del _containers[(engine, cid)]
        return False
    c.why.append(why)  # still told as the reason while it starts
    return True


def started(engine: str, cid: str, why: str) -> None:
    c = _containers.get((engine, cid))
    if c is None:
        return
    c.why.remove(why)
    c.down = False
    if not c.why:
        del _containers[(engine, cid)]


def kept_stopped(engine: str) -> dict[str, str]:
    """id -> name of the containers transfers keep stopped on this engine."""
    return {cid: c.name for (e, cid), c in _containers.items() if e == engine and c.kind == "stopped"}
