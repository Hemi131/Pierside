"""Files on the active SSH engine's server ("Server files").

Everything first runs over the engine's SSH connection as its SSH user, with that user's rights:
the same shell scripts as the container file browser (fsbrowse), plus cat / mkdir / rm / chmod for
changes. When the user may not read or change something, and the user agreed to it for this server,
the same operation runs in a short-lived helper container on that server instead, with the folder
bind-mounted (read-only for browsing; a separate writable helper only for changes, as for volumes).
Being allowed to use Docker is as good as root on the server, so that works where SSH doesn't.

Other users of that server can change their own folders at any moment, and Docker follows symbolic links
in what it mounts. So the folder is resolved link by link (`_FOLLOW`: another user's link counts only when it
leads to that user's own folder), and a new helper is used only once its mount table shows exactly that
folder (`_holds`). A helper for changes always mounts the very folder that holds the target.

Never mounted: the root folder itself, and /proc, /sys, /dev. A Docker engine that runs rootless or
with user-namespace remapping gives the helper no more rights than the user, so the fallback is
reported as unavailable there.
"""

import asyncio
import contextlib
import logging
import os
import posixpath
import re
import secrets
import shlex
import time
from collections.abc import AsyncIterator, Awaitable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TypeVar

import aiodocker
from app.lazy import asyncssh

from app.services import fsbrowse, fswrite, sshrun
from app.services.docker_client import get_docker, query_json
from app.services.engines import DATA_DIR, SessionRefused, engines
from app.services.fsbrowse import FsError
from app.services.helper import HELPER_IMAGE, HELPER_LABEL, KEEP_CMD, _ensure_image, _remove, busy, helper_labels, lease, remove_when_idle, renew
from app.services.store import read_json, write_json

log = logging.getLogger("pierside.hostfs")
T = TypeVar("T")

STORE = os.path.join(DATA_DIR, "hostfs.json")  # engine id -> true/false: use Docker where SSH is denied
MOUNT = "/h"  # where the host folder appears inside a helper
NEVER_MOUNTED = ("/proc", "/sys", "/dev")
HELPER_IDLE_S = 60
SSH_TIMEOUT_S = 60
# The server's Docker can stop answering while SSH still works (a stuck daemon, a dead forwarded
# channel); every Docker step of the fallback is bounded so a request fails instead of waiting forever.
DOCKER_TIMEOUT_S = 30  # one API call: inspect, create, start, info, remove
PULL_TIMEOUT_S = 180  # the helper image, the first time on this server
OP_TIMEOUT_S = SSH_TIMEOUT_S  # one operation in a helper (a listing, a save), as over SSH
ALIVE_S = 30  # work without a time limit (delete, chmod -R) in a helper: how often Docker is asked if it's there
UNWATCHED_S = 3600  # and how long such work keeps its helper after Docker stopped answering

# (engine, host folder, writable) -> (container, last used). The folder is as asked for when reading, and the
# real one for changes.
_helpers: dict[tuple[str, str, bool], tuple[str, float]] = {}
_places: dict[str, "Place"] = {}  # container -> what it has mounted
# Helpers being created, so two requests for the same mount share one. No lock is held while Docker is
# asked anything: one stuck call would otherwise hold up every other request that needs a helper.
_creating: dict[tuple[str, str, bool], asyncio.Task] = {}
_reaper: asyncio.Task | None = None
_capable: dict[str, str | None] = {}  # engine id -> why Docker can't help (None: it can)
_checking: dict[str, asyncio.Task] = {}  # engine id -> docker_problem's check under way
PAGE_WAIT_S = 3  # how long a page waits for that check


class NeedsConsent(FsError):
    """SSH was denied and the user hasn't said yet whether Docker may be used on this server."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Your SSH user has no permission for {path}", 403)
        self.path = path


# ---- where we are -------------------------------------------------------------------------------------


# The engine a request is meant for. A file or process action takes several steps, and an engine switch can
# land between two of them: engine_id() and tunnel() then refuse, so the next step can't run on the other
# server. A step already running stays on its own connection. Requests are bound by bind_request; other
# callers (background clean-up) aren't.
_request_engine: ContextVar[str | None] = ContextVar("hostfs_request_engine", default=None)


async def bind_request(engine: str | None = None) -> None:
    """FastAPI dependency of the Server files, performance and disk routers. `?engine=` is the server the
    page shows: a second window can still show the old one after a switch, and its request must not run on
    the new one. Without it, the engine active now. Async on purpose: it runs in the request's own task,
    where the value stays for the handler and its streamed answer."""
    _request_engine.set(engine or (None if engines.is_local else engines.active_id))


def engine_id() -> str:
    if engines.is_local or engines.tunnel is None:
        raise FsError("Server files are for SSH engines: switch to one first", 409)
    bound = _request_engine.get()
    if bound is not None and bound != engines.active_id:
        raise FsError("The active engine changed, so this stopped here. Look at the page again, and check the previous server if this was already running.", 409)
    return engines.active_id


def tunnel():
    """The active engine's tunnel, for the engine this request started on."""
    engine_id()
    return engines.tunnel


def ssh_user() -> str:
    return engines.tunnel.cfg.user if engines.tunnel else ""


def _norm(path: str) -> str:
    return posixpath.normpath("/" + (path or "/").lstrip("/"))


# ---- the user's choice per server ---------------------------------------------------------------------


def _load() -> dict:
    return read_json(STORE, dict, {})


def consent() -> bool | None:
    """Whether Docker may be used on this server where SSH is denied (None: not asked yet)."""
    value = _load().get(engine_id())
    return value if isinstance(value, bool) else None


def set_consent(allow: bool) -> None:
    data = _load()
    data[engine_id()] = allow
    write_json(STORE, data, indent=None)


def root_terminal() -> bool:
    """Whether this server's terminal opens as root, through a privileged helper (off unless switched on).
    Separate from consent(): that one lets helpers read and change files, this one is the whole server."""
    value = _load().get("rootTerminal")
    return isinstance(value, dict) and value.get(engine_id()) is True


def set_root_terminal(on: bool) -> None:
    data = _load()
    chosen = data.get("rootTerminal")
    chosen = chosen if isinstance(chosen, dict) else {}
    chosen[engine_id()] = on
    data["rootTerminal"] = chosen
    write_json(STORE, data, indent=None)


def forget_engine(eid: str) -> None:
    """The engine was removed: its permissions go too, or an import that brings its id back would bring
    them back unasked."""
    data = _load()
    chosen = data.get("rootTerminal")
    had = data.pop(eid, None) is not None
    if isinstance(chosen, dict):
        had = chosen.pop(eid, None) is not None or had
    if had:
        write_json(STORE, data, indent=None)
    _capable.pop(eid, None)


async def _check_capable(eid: str) -> None:
    info = await bounded(query_json("info"))
    engine_id()  # still the engine asked about
    options = " ".join(info.get("SecurityOptions") or [])
    if "name=rootless" in options:
        _capable[eid] = "Docker runs rootless on this server, so its containers have no more rights than you"
    elif "name=userns" in options:
        _capable[eid] = "Docker remaps users on this server (userns-remap), so its containers have no more rights than you"
    else:
        _capable[eid] = None


def _checked(eid: str, task: asyncio.Task) -> None:
    if _checking.get(eid) is task:
        _checking.pop(eid, None)
    if not task.cancelled():
        task.exception()  # retrieved: a check nobody waits for any more fails quietly


async def docker_problem(wait: float | None = None) -> str | None:
    """Why the Docker fallback can't help on this server for good (rootless, userns-remap), or None.
    Raises FsError (504) when Docker doesn't answer, within `wait` seconds if given: that is never
    remembered as the answer, and one check per engine goes on in the background meanwhile."""
    eid = engine_id()
    if eid in _capable:
        return _capable[eid]
    task = _checking.get(eid)
    if task is None or task.done():  # done: it failed, its callback just hasn't run yet
        task = _checking[eid] = asyncio.ensure_future(_check_capable(eid))
        task.add_done_callback(lambda t, eid=eid: _checked(eid, t))
    await bounded(asyncio.shield(task), DOCKER_TIMEOUT_S if wait is None else wait)
    return _capable[eid]


async def docker_problem_for_page() -> str | None:
    """docker_problem() for a page: answers within PAGE_WAIT_S. Not knowing yet (Docker slow or not
    answering) is no reason to switch the Docker choice off; an action then says what is wrong."""
    try:
        return await docker_problem(PAGE_WAIT_S)
    except FsError:
        return None


# ---- over SSH -----------------------------------------------------------------------------------------


async def ssh_run(cmd: list[str], data: bytes | None = None, limited: bool = True, changes: bool = False) -> tuple[int, bytes, bytes]:
    """`changes`: it changes something, so it isn't killed when it is cut off. `limited=False`: work that takes as long as it takes (a delete, chmod -R). The connection's keepalive
    ends it when the server is gone."""
    try:
        code, out, err = await tunnel().session(lambda conn: sshrun.run(conn, shlex.join(cmd), data, SSH_TIMEOUT_S if limited else None, kill=not changes))
        if code is None and not limited:
            raise ConnectionError("no exit code")
    except SessionRefused as e:
        raise FsError(str(e), 503) from None
    except asyncio.TimeoutError:
        raise FsError(f"The server didn't answer within {SSH_TIMEOUT_S} seconds", 504)
    except (OSError, asyncssh.Error):
        if limited:
            raise
        raise FsError("The connection to the server was lost. This may still be going on there: look at the folder again in a while.", 504)
    except sshrun.TooMuch as e:
        raise FsError(f"The server sent {e}, so Pierside stopped reading", 502)
    return code if code is not None else -1, out, err


async def _process(cmd: list[str], **kw):
    """A command whose input or output is streamed; the caller closes it (`proc.close()` in a `finally`)."""
    kw.setdefault("encoding", None)
    try:
        return await tunnel().session(lambda conn: conn.create_process(shlex.join(cmd), **kw))
    except SessionRefused as e:
        raise FsError(str(e), 503) from None


def _ssh_failed(path: str, code: int, err: bytes, what: str) -> FsError:
    text = err.decode("utf-8", "replace").strip()
    if code == fsbrowse.DENIED or "Permission denied" in text or "Operation not permitted" in text:
        return fsbrowse.denied(path)
    return FsError(fsbrowse._brief(text) or f"{what} failed ({code})", 404 if "No such file" in text else 409)


# ---- through Docker -----------------------------------------------------------------------------------


async def bounded(aw: Awaitable[T], seconds: float | None = None, what: str = "") -> T:
    """`aw`, or a 504 FsError when the server's Docker doesn't answer within `seconds` (DOCKER_TIMEOUT_S)."""
    seconds = DOCKER_TIMEOUT_S if seconds is None else seconds
    try:
        return await asyncio.wait_for(aw, seconds)
    except asyncio.TimeoutError:
        raise FsError(f"Docker on the server didn't answer within {seconds:g} seconds{what}", 504)


def _mountable(folder: str) -> None:
    if folder == "/":
        raise FsError("Pierside doesn't mount the server's root folder; the files directly in / can only be reached with your own rights", 403)
    if any(folder == p or folder.startswith(p + "/") for p in NEVER_MOUNTED):
        raise FsError(f"{folder} is a system folder that Pierside doesn't mount", 403)


async def _create(folder: str, writable: bool) -> str:
    engine_id()
    await bounded(_ensure_image(), PULL_TIMEOUT_S, " (checking or pulling the helper image)")
    config = {
        "Image": HELPER_IMAGE,
        "Cmd": KEEP_CMD,
        "User": "0:0",
        "Labels": helper_labels(**{f"{HELPER_LABEL}.host": folder, f"{HELPER_LABEL}.mode": "rw" if writable else "ro"}),
        "NetworkDisabled": True,
        # A bind mount through Mounts (not Binds) fails for a missing folder instead of creating it.
        "HostConfig": {"AutoRemove": True, "NetworkMode": "none", "Mounts": [{"Type": "bind", "Source": folder, "Target": MOUNT, "ReadOnly": not writable}]},
    }
    engine_id()  # no await between this and using the client below
    try:
        # A create that answers after the time limit leaves a helper nobody uses: labelled, it is swept
        # on the next engine switch, and ends with its `sleep` (AutoRemove) otherwise.
        c = await bounded(get_docker().containers.create(config, name=f"pierside-helper-{secrets.token_hex(4)}"), what=" (creating a helper)")
    except aiodocker.DockerError as e:
        if "does not exist" in str(e.message):
            raise FsError(f"{folder} doesn't exist on the server", 404)
        raise
    try:
        await bounded(c.start(), what=" (starting a helper)")
    except BaseException as e:
        asyncio.ensure_future(_remove(c.id))
        if isinstance(e, aiodocker.DockerError) and "mount" in str(e.message):  # it was there a moment ago
            raise FsError(f"{folder} changed while Pierside was opening it, so nothing was done. Try again.", 409)
        raise
    return c.id


# Where a folder really is. Follows path "$1" below "$2" ("" on the server itself, a helper's mount in it) one
# name at a time. A symbolic link counts only when it belongs to root, to the SSH user ("$3", its uid; ""
# = whoever runs this) or to the owner of what it leads to: with anyone else's, a user of the server could
# point Pierside, which works as root here, at a folder of their choice. Its owner and its text are read
# between two looks at it, so they belong together. With "$4", where the user can't get to the folder, the
# nearest one above it that can be resolved. Prints words ended by NUL: "ok", the folder resolved, its real
# path, the uid, then the server's mount table; or what is wrong.
_FOLLOW = r"""NL='
'; B=$2; U=${3:-$(id -u)}
walk() {
  rest=$1; R=$B; n=0
  while [ -n "$rest" ]; do
    c=${rest%%/*}
    case $rest in */*) rest=${rest#*/} ;; *) rest= ;; esac
    case $c in
      ''|.) continue ;;
      ..) if [ "$R" != "$B" ]; then R=${R%/*}; elif [ -n "$B" ]; then return 6; fi; continue ;;
    esac
    p=$R/$c
    if [ -L "$p" ]; then
      n=$((n + 1)); [ "$n" -le 40 ] || return 4
      s=$(stat -c '%u %i %z' -- "$p" 2>/dev/null) || return 5
      t=$(readlink -- "$p" && echo x)
      case $t in *"$NL"x) t=${t%"$NL"x} ;; *) return 5 ;; esac
      [ "$(stat -c '%u %i %z' -- "$p" 2>/dev/null)" = "$s" ] || return 5
      case $t in /*) [ -z "$B" ] || return 6; q=$t ;; *) q=$R/$t ;; esac
      o=${s%% *}
      if [ "$o" != 0 ] && [ "$o" != "$U" ]; then
        w=$(stat -L -c %u -- "$q" 2>/dev/null) || return 1
        [ "$w" = "$o" ] || return 3
      fi
      case $t in /*) R= ;; esac
      rest=$t${rest:+/$rest}
    elif [ -e "$p" ]; then R=$p
    elif [ -x "${R:-/}" ] || [ ! -d "${R:-/}" ]; then return 2
    else return 1
    fi
  done
  return 0
}
C=$1
while :; do walk "$C"; r=$?; [ "$r" = 1 ] && [ -n "$4" ] && [ -n "$C" ] || break; C=${C%/*}; done
case $r in
  0) printf 'ok\0%s\0%s\0%s\0' "${C:-/}" "${R:-/}" "$U"; [ -n "$B" ] || cat /proc/self/mountinfo ;;
  1) printf 'denied\0' ;;
  2) printf 'missing\0' ;;
  3) printf 'link\0%s\0%s\0' "$p" "$t" ;;
  4) printf 'loop\0' ;;
  5) printf 'changed\0' ;;
  6) printf 'outside\0' ;;
esac"""


@dataclass(frozen=True)
class Place:
    """A folder of the server to bind-mount."""

    asked: str  # the folder asked for, or the nearest one above it that the SSH user can resolve
    real: str  # where it really is, no symbolic link left in it
    uid: str  # the SSH user's
    mounts: bytes  # the server's mount table (/proc/self/mountinfo)


def _followed(out: bytes, folder: str) -> list[bytes]:
    """_FOLLOW's answer for `folder`: the words after "ok"; FsError for the others."""
    word, _, rest = out.partition(b"\0")
    if word == b"ok":
        return rest.split(b"\0", 3)
    if word == b"link":
        link, target = (w.decode("utf-8", "replace") for w in rest.split(b"\0")[:2])
        if link.startswith(MOUNT + "/"):  # as the helper sees it
            link = posixpath.basename(link)
        raise FsError(f"{link} is a link to {target} that belongs to another user of the server, so Pierside doesn't follow it with Docker's rights. Open the folder it leads to instead.", 403)
    if word == b"missing":
        raise FsError(f"{folder} doesn't exist on the server", 404)
    if word == b"outside":
        raise FsError(f"{folder} is a link that leads outside the folder Pierside could mount, so it can't be followed here", 403)
    if word == b"changed":
        raise FsError(f"{folder} changed while Pierside was opening it, so nothing was done. Try again.", 409)
    if word == b"loop":
        raise FsError(f"{folder} is a chain of links without an end", 409)
    raise FsError("Pierside can't tell where this folder really is, so it doesn't mount it", 403)


def _text(name: bytes) -> str:
    try:
        return name.decode("utf-8")
    except UnicodeDecodeError:
        raise FsError("The folder's real path isn't UTF-8 text, so Docker can't mount it", 409)


async def _mount_point(folder: str) -> Place:
    """What to bind-mount for `folder`. Docker follows symbolic links in a bind source, so a link to / (say
    in another user's home) would mount the whole server: the resolved path is checked and mounted.
    Where the SSH user can't resolve the folder (a parent it may not enter), a folder above it is mounted
    instead; the rest of the path is then followed inside the helper, where a link leads into the
    helper's own filesystem, not the server's."""
    _mountable(folder)
    _code, out, _err = await ssh_run(["sh", "-c", _FOLLOW, "sh", folder, "", "", "up"])
    asked, real, uid, mounts = _followed(out, folder)
    place = Place(_text(asked), _text(real), uid.decode(), mounts)
    _mountable(place.asked)
    _mountable(place.real)
    return place


# ---- is it mounted? /proc/self/mountinfo names every mount's filesystem and the folder of it that is
# mounted, so the server's table and the helper's say the same of the same folder.

_ESCAPE = re.compile(rb"\\([0-7]{3})")


def _mount_table(text: bytes) -> list[tuple[bytes, bytes, bytes, bytes, bytes]]:
    """(id, parent id, filesystem, its folder, where) of each mount."""
    rows = []
    for line in text.split(b"\n"):
        f = line.split(b" ")
        if len(f) > 5:
            folder, where = (_ESCAPE.sub(lambda m: bytes([int(m[1], 8) & 255]), x) for x in f[3:5])
            rows.append((f[0], f[1], f[2], folder, where))
    return rows


def _above(where: bytes, path: bytes) -> bool:
    return where in (b"/", path) or path.startswith(where + b"/")


def _location(mounts: bytes, path: str) -> tuple[bytes, bytes] | None:
    """(filesystem, folder in it) of a real path on the server: down from the root mount, each time into the
    mount that is met first on the way to `path`."""
    want = path.encode()
    rows = _mount_table(mounts)
    ids = {r[0] for r in rows}
    at = next((r for r in rows if r[4] == b"/" and (r[1] not in ids or r[1] == r[0])), None)
    if at is None:
        return None
    for _ in rows:  # at most once each
        below = [r for r in rows if r[1] == at[0] and r[0] != at[0] and _above(r[4], want)]
        if not below:
            break
        at = min(below, key=lambda r: len(r[4]))
    rest = want if at[4] == b"/" else want[len(at[4]) :]
    return at[2], (at[3].rstrip(b"/") + rest).rstrip(b"/") or b"/"


async def _holds(cid: str, place: Place) -> bool:
    """Whether the helper has mounted exactly `place`: Docker resolves the path itself, a moment later, and
    somebody could have put a link there meanwhile."""
    _code, out, _err = await bounded(fsbrowse._exec(cid, ["cat", "/proc/self/mountinfo"]), what=" (in a helper)")
    mounted = [(r[2], r[3]) for r in _mount_table(out) if r[4] == MOUNT.encode()]
    return bool(mounted) and mounted[-1] == _location(place.mounts, place.real)


async def _running_helper(eid: str, folder: str) -> tuple[str, str] | None:
    """An existing helper for reading that has `folder` or a folder above it mounted."""
    candidates = [
        (key, cid)
        for key, (cid, _last) in sorted(_helpers.items(), key=lambda kv: -len(kv[0][1]))
        if key[0] == eid and not key[2] and (folder == key[1] or folder.startswith(key[1] + "/"))
    ]
    for key, cid in candidates:
        try:
            running = ((await bounded(query_json(f"containers/{cid}/json"), what=" (checking a helper)")).get("State") or {}).get("Running")
        except aiodocker.DockerError:
            running = False
        if running:
            if _known(key, cid):  # not reaped meanwhile
                _helpers[key] = (cid, time.monotonic())
                return cid, key[1]
            continue
        if _known(key, cid):  # only the one checked, not a newer one
            _forget(key)
    return None


def _known(key: tuple[str, str, bool], cid: str) -> bool:
    return key in _helpers and _helpers[key][0] == cid


def _forget(key: tuple[str, str, bool]) -> str:
    cid, _last = _helpers.pop(key)
    _places.pop(cid, None)
    return cid


async def _new_helper(key: tuple[str, str, bool], place: Place) -> str:
    if _location(place.mounts, place.real) is None:
        raise FsError("Pierside can't check on this server what Docker mounts, so it doesn't open folders through it", 403)
    cid = await _create(place.real, key[2])
    try:
        if not await _holds(cid, place):
            raise FsError(f"What Docker opened isn't {place.asked}: the folder may have been replaced at that moment. Nothing was done; look at it again.", 409)
    except BaseException:
        asyncio.ensure_future(_remove(cid))
        raise
    _places[cid] = place
    _helpers[key] = (cid, time.monotonic())
    _start_reaper()  # only now: it ends when there is no helper
    return cid


async def _made(key: tuple[str, str, bool], place: Place) -> str:
    """A new helper, shared by every request for this mount until it is done; shielded, so a request that
    gives up doesn't cancel the creation another one is waiting for."""
    task = _creating.get(key)
    if task is None:
        task = _creating[key] = asyncio.ensure_future(_new_helper(key, place))
        task.add_done_callback(lambda t, key=key: _creating.pop(key, None) if _creating.get(key) is t else None)
    return await asyncio.shield(task)


async def _follow_inside(cid: str, mounted: str, folder: str) -> str:
    """Where `folder`, below the mounted one, really is inside a helper (a path from its mount). A link there
    that leads out of the mount would show the helper's own files as if they were the server's."""
    place = _places.get(cid)
    _code, out, _err = await bounded(fsbrowse._exec(cid, ["sh", "-c", _FOLLOW, "sh", _inside(mounted, folder), MOUNT, place.uid if place else "0", ""]), what=" (in a helper)")
    return _text(_followed(out, folder)[1])[len(MOUNT) :]


async def _for_reading(eid: str, folder: str) -> tuple[tuple[str, str, bool], str]:
    found = await _running_helper(eid, folder)
    if found is None:
        place = await _mount_point(folder)
        found = await _running_helper(eid, folder)  # made by another request meanwhile?
        if found is None:
            found = await _made((eid, place.asked, False), place), place.asked
    return (eid, found[1], False), found[0]


async def _for_changes(eid: str, folder: str) -> tuple[tuple[str, str, bool], str]:
    """A writable helper mounts `folder` itself, never one above it: the way down from there could be changed
    under it by whoever owns a folder on it. One already there is used only if it still has that folder."""
    place = await _mount_point(folder)
    if place.asked != folder:  # the SSH user can't get there: look from inside a helper for reading
        async with _helper(folder, False) as (reader, mounted):
            above = _places[reader]
            real = above.real if mounted == folder else above.real + await _follow_inside(reader, mounted, folder)
        _mountable(real)
        place = replace(place, asked=folder, real=real)
    key = (eid, place.real, True)
    if key in _helpers:
        cid = _helpers[key][0]
        try:
            holds = await _holds(cid, place)
        except aiodocker.DockerError:  # it ended
            holds = False
        if holds and _known(key, cid):
            _helpers[key] = (cid, time.monotonic())
            return key, cid
        if not holds and _known(key, cid):
            remove_when_idle(_forget(key))
    return key, await _made(key, place)


@asynccontextmanager
async def _helper(folder: str, writable: bool, kind: str = "transfer"):
    """A running helper that has `folder` (for reading also: a folder above it) mounted, held until the work
    with it is done: (container id, mounted folder). The idle clean-up and Server disk's cancel leave a held
    helper alone."""
    _mountable(folder)
    eid = engine_id()
    for _ in range(3):
        key, cid = await (_for_changes if writable else _for_reading)(eid, folder)
        if _known(key, cid):  # no await from here to the lease; removed in between: once more
            break
    else:
        raise FsError("Pierside's helper on the server went away; try again", 409)
    async with lease(cid, kind):
        mounted = folder if writable else key[1]
        if mounted != folder:
            await _follow_inside(cid, mounted, folder)
        yield cid, mounted


_unwatched: set[asyncio.Task] = set()


async def _until_done(cid: str, work: Coroutine) -> None:
    """Work in a helper that takes as long as it takes. While it runs Docker is asked now and then whether it
    is still there; when it isn't, the request ends, but the work keeps its helper: it may well be going on."""

    async def held() -> None:
        async with lease(cid):
            await work

    task = asyncio.ensure_future(held())
    missed = 0
    try:
        while not (await asyncio.wait({task}, timeout=ALIVE_S))[0]:
            try:
                await bounded(query_json(f"containers/{cid}/json"))
                missed = 0
            except aiodocker.DockerError as e:
                if e.status == 404:
                    task.cancel()
                    raise FsError("Pierside's helper on the server was removed before this was done. Look at the folder again.", 409)
            except Exception:
                missed += 1
                if missed >= 2:
                    raise FsError("Docker on the server stopped answering. This may still be going on there: look at the folder again in a while.", 504)
        await task
    finally:
        if not task.done():
            _unwatched.add(task)
            task.add_done_callback(lambda t: (_unwatched.discard(t), t.cancelled() or t.exception()))
            asyncio.get_running_loop().call_later(UNWATCHED_S, task.cancel)


def _inside(mounted: str, path: str) -> str:
    """A host path as the helper sees it, relative to its mount (fsbrowse/fswrite add MOUNT)."""
    return "/" + posixpath.relpath(path, mounted) if path != mounted else "/"


def _start_reaper() -> None:
    global _reaper
    if _reaper is None or _reaper.done():
        _reaper = asyncio.create_task(_reap(), name="hostfs-reaper")


async def _reap() -> None:
    while _helpers:
        await asyncio.sleep(10)
        now = time.monotonic()
        for key, (cid, last) in list(_helpers.items()):
            if key[0] == engines.active_id and busy(cid):
                _helpers[key] = (cid, now)  # a download, upload or measurement is using it
                await renew(get_docker(), cid)
                continue
            # Helpers on another engine than the active one can't be reached; they remove themselves.
            if now - last > HELPER_IDLE_S or key[0] != engines.active_id:
                _forget(key)
                if key[0] == engines.active_id:
                    await _remove(cid)


async def _fallback(path: str) -> None:
    """SSH was denied for `path`: may Docker take over? Raises if not."""
    allowed = consent()
    if allowed is None:
        raise NeedsConsent(path)
    if not allowed:
        raise FsError(f"Your SSH user ({ssh_user()}) has no permission for {path}. Using Docker for such files is switched off for this server.", 403)
    try:
        problem = await docker_problem()
    except FsError as e:
        raise FsError(f"Your SSH user ({ssh_user()}) has no permission for {path}, and {e}.", e.status)
    if problem:
        raise FsError(f"Your SSH user ({ssh_user()}) has no permission for {path}, and Docker can't help: {problem}.", 403)


# ---- operations: each returns its result with "via": "ssh" | "docker" ---------------------------------


async def home() -> str:
    code, out, _err = await ssh_run(["sh", "-c", 'printf %s "$HOME"'])
    return out.decode("utf-8", "replace") if code == 0 and out.startswith(b"/") else "/"


# getent also knows the users of a company network (LDAP), one by one; BusyBox systems often have none, but the files.
_OWNERS = (
    'if command -v getent >/dev/null 2>&1; then U=$1; G=$2; [ -z "$U" ] || getent passwd $U; echo "@@"; [ -z "$G" ] || getent group $G; '
    'else cat /etc/passwd; echo "@@"; cat /etc/group; fi; true'
)


async def owner_names(users: set[str], groups: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """What the server calls these users and groups, asked over SSH: the helper that listed the files has another list.
    Those it doesn't tell stay numbers."""
    ask = [" ".join(sorted(x for x in ids if x.isdigit())) for ids in (users, groups)]
    try:
        _code, out, _err = await ssh_run(["sh", "-c", _OWNERS, "sh", *ask])
    except FsError as e:
        log.info("can't read the server's user names: %s", e)
        return {}, {}
    found: tuple[dict[str, str], dict[str, str]] = {}, {}
    part = 0
    for line in out.decode("utf-8", "backslashreplace").splitlines():
        fields = line.split(":")
        if line == "@@":
            part = 1
        elif len(fields) > 2 and fields[0]:
            found[part].setdefault(fields[2], fields[0])
    return found


async def list_dir(path: str) -> dict:
    path = _norm(path)
    try:
        return {**await fsbrowse.list_dir(None, "/", path, run=ssh_run), "via": "ssh"}
    except FsError as e:
        if e.status != 403:
            raise
    await _fallback(path)
    async with _helper(path, False) as (cid, mounted):
        r = await bounded(fsbrowse.list_dir(cid, MOUNT, _inside(mounted, path), names=owner_names), OP_TIMEOUT_S, " (in a helper)")
    for entry in r["entries"]:
        entry["path"] = posixpath.join(mounted, entry["path"].lstrip("/")) if entry["path"] != "/" else mounted
    return {**r, "path": path, "via": "docker"}


async def search_names(path: str, query: str) -> dict:
    """Names below `path`. As the SSH user first; where that user can't read the folder, or (with
    Docker allowed for this server) had to skip folders, through a helper instead."""
    path = _norm(path)
    result = None
    try:
        result = {**await fsbrowse.search_names(None, "/", path, query, run=ssh_run), "via": "ssh"}
        if not result["skipped"] or consent() is not True or path == "/":
            return result
        try:
            if await docker_problem():
                return result
        except FsError:
            return result  # Docker not answering: keep what the user could see
    except FsError as e:
        if e.status != 403:
            raise
        await _fallback(path)
    try:
        async with _helper(path, False) as (cid, mounted):
            r = await bounded(fsbrowse.search_names(cid, MOUNT, _inside(mounted, path), query, names=owner_names), OP_TIMEOUT_S, " (in a helper)")
    except FsError:
        if result is None:
            raise
        return result  # a folder Pierside doesn't mount, or Docker not answering: keep what the user could see
    for entry in r["entries"]:
        entry["path"] = posixpath.join(mounted, entry["path"].lstrip("/")) if entry["path"] != "/" else mounted
    return {**r, "path": path, "via": "docker"}


async def read_preview(path: str) -> dict:
    path = _norm(path)
    try:
        return {**await fsbrowse.read_preview(None, "/", path, run=ssh_run), "via": "ssh"}
    except FsError as e:
        if e.status != 403:
            raise
    await _fallback(path)
    async with _helper(posixpath.dirname(path), False) as (cid, mounted):
        return {**await bounded(fsbrowse.read_preview(cid, MOUNT, _inside(mounted, path)), OP_TIMEOUT_S, " (in a helper)"), "path": path, "via": "docker"}


# Saving over SSH, as the SSH user: the "$2" bytes of the input go to a private temporary file first
# in a private folder (mktemp -d: the folder itself need not be writable to edit a file in it, and in /tmp a name
# others can work out would let them be there first), so a connection lost while they
# arrive leaves file "$1" as it was. Then they are copied into it locally: an existing file in place
# (fswrite.OVERWRITE; also through a link to it), a new one created (`set -C`: never
# one that appeared meanwhile). The private folder stays only when it holds old contents that couldn't be put
# back. Prints 1 for created, 0 for changed. Exit 3: not permitted.
_SSH_SAVE = (
    'F="$1"; D=$(mktemp -d) || exit 1; T="$D/new"; trap \'rm -f -- "$T"; rmdir -- "$D" 2>/dev/null\' EXIT; trap \'exit 1\' HUP INT TERM; '
    '( umask 077; head -c "$2" > "$T" ) || exit 1; '
    'if [ "$(wc -c < "$T")" -ne "$2" ]; then echo "The file didn\'t arrive whole" >&2; exit 1; fi; '
    'if [ -e "$F" ]; then [ -f "$F" ] || { echo "not a regular file" >&2; exit 2; }; [ -w "$F" ] || exit 3; '
    'P="$T"; B="$D/old"; ' + fswrite.OVERWRITE + 'echo 0; '
    'else [ -w "$(dirname "$F")" ] || exit 3; ( set -C; cat -- "$T" > "$F" ) || exit 1; echo 1; fi'
)


async def save_text(path: str, content: str, version: str | None = None) -> dict:
    path = _norm(path)
    raw = content.encode("utf-8")
    if len(raw) > fswrite.MAX_EDIT:
        raise FsError("Edited files are limited to 1 MB", 413)
    await fswrite.check_version(version, lambda: read_preview(path))
    code, out, err = await ssh_run(["sh", "-c", _SSH_SAVE, "sh", path, str(len(raw))], raw, changes=True)
    if code == 0:
        return {"path": path, "size": len(raw), "created": out.strip() == b"1", "version": fsbrowse.version_of(raw), "via": "ssh"}
    failure = _ssh_failed(path, code, err, "Saving")
    if failure.status != 403:
        raise failure
    await _fallback(path)
    async with _helper(posixpath.dirname(path), True) as (cid, mounted):
        inner = _inside(mounted, path)
        owner = await bounded(fswrite.owner_of(cid, posixpath.dirname(inner) or "/", MOUNT), OP_TIMEOUT_S, " (in a helper)")
        return {**await bounded(fswrite.save_text(cid, inner, content, root=MOUNT, owner=owner), OP_TIMEOUT_S, " (in a helper)"), "path": path, "via": "docker"}


async def make_dir(path: str) -> dict:
    path = _norm(path)
    code, _out, err = await ssh_run(["sh", "-c", '[ -w "$(dirname "$1")" ] || exit 3; mkdir -- "$1"', "sh", path], changes=True)
    if code == 0:
        return {"path": path, "via": "ssh"}
    failure = _ssh_failed(path, code, err, "Creating the folder")
    if failure.status != 403:
        raise failure
    await _fallback(path)
    async with _helper(posixpath.dirname(path), True) as (cid, mounted):
        inner = _inside(mounted, path)
        owner = await bounded(fswrite.owner_of(cid, posixpath.dirname(inner) or "/", MOUNT), OP_TIMEOUT_S, " (in a helper)")
        await bounded(fswrite.make_dir(cid, inner, root=MOUNT, owner=owner), OP_TIMEOUT_S, " (in a helper)")
    return {"path": path, "via": "docker"}


_going: dict[object, dict] = {}  # changes under way that take as long as they take: an engine switch cuts them off


def _long(what: str, path: str):
    @contextlib.contextmanager
    def listed():
        key = object()
        _going[key] = {"kind": what, "name": path}
        try:
            yield
        finally:
            del _going[key]

    return listed()


def under_way() -> list[dict]:
    return list(_going.values())


async def delete(path: str) -> dict:
    path = _norm(path)
    if path == "/":
        raise FsError("The root folder can't be deleted")
    with _long("delete", path):
        return await _delete(path)


async def _delete(path: str) -> dict:
    code, _out, err = await ssh_run(["sh", "-c", '[ -w "$(dirname "$1")" ] || exit 3; ' + fswrite.DELETE, "sh", path, "", fswrite.NOT_THERE], limited=False, changes=True)
    if code == 0:
        return {"path": path, "via": "ssh"}
    failure = _ssh_failed(path, code, err, "Deleting")
    if failure.status != 403:
        raise failure
    # Whatever SSH could delete is gone already; Docker deletes the rest.
    await _fallback(path)
    async with _helper(posixpath.dirname(path), True) as (cid, mounted):
        await _until_done(cid, fswrite.delete(cid, _inside(mounted, path), root=MOUNT))
    return {"path": path, "via": "docker"}


async def chmod(path: str, mode: str, recursive: bool) -> dict:
    path = _norm(path)
    mode = mode.strip()
    if not (3 <= len(mode) <= 4) or any(ch not in "01234567" for ch in mode):
        raise FsError("Permissions must be 3 or 4 octal digits, like 644 or 0755")
    with _long("chmod", path) if recursive else contextlib.nullcontext():
        return await _chmod(path, mode, recursive)


async def _chmod(path: str, mode: str, recursive: bool) -> dict:
    code, _out, err = await ssh_run(["chmod", *(["-R"] if recursive else []), mode, "--", path], limited=not recursive, changes=True)
    if code == 0:
        return {"path": path, "mode": mode, "via": "ssh"}
    failure = _ssh_failed(path, code, err, "Changing permissions")
    if failure.status != 403:
        raise failure
    await _fallback(path)
    async with _helper(posixpath.dirname(path), True) as (cid, mounted):
        change = fswrite.chmod(cid, _inside(mounted, path), mode, recursive, root=MOUNT)
        await (_until_done(cid, change) if recursive else bounded(change, OP_TIMEOUT_S, " (in a helper)"))
    return {"path": path, "mode": mode, "via": "docker"}


# Uploading over SSH, as the SSH user, in folder "$1": the "$3" bytes of the input go to part "$2" next to
# the target "$4" (never an existing file: `set -C`), so an upload that breaks off leaves the target as it
# was; the part is removed whenever it isn't put in place, also when the connection is lost (HUP).
# A new target: the part moved into place (owner and mode as `cat >` gave them: the SSH user, its umask).
# An existing regular file: the part gets its owner and mode and replaces it (`mv`: the old file's ACLs,
# extended attributes and hard links don't carry over, and there must be room for both while it runs);
# when the owner can't be given (it is someone else's, and the SSH user isn't root), or the target is a
# link, the part is copied into the existing file in place instead, as a writable file was written
# before (keeps owner, mode, hard links and the link). That copy runs on the server, so a lost
# connection can't cut it short, and a full disk doesn't (fswrite.OVERWRITE, which needs room for the old
# contents too). The part is open as fd 9 throughout, see fswrite. Exit 3: not permitted.
_SSH_RECEIVE = (
    'cd -- "$1" || exit 1; F="$4"; P=/proc/self/fd/9; trap \'rm -f -- "$2"\' EXIT; trap \'exit 1\' HUP INT TERM; '
    # What replaces a file isn't readable for others before it has that file's owner and mode.
    'if [ -e "$F" ]; then umask 077; fi; set -C; { set +C; head -c "$3" >&9 || exit 1; '
    'if [ "$(wc -c < "$P")" -ne "$3" ]; then echo "The upload didn\'t arrive whole" >&2; exit 1; fi; '
    'if [ -d "$F" ]; then echo "$F is a folder" >&2; exit 1; '
    'elif [ -L "$F" ] && [ ! -e "$F" ]; then echo "$F is a link to something that isn\'t there" >&2; exit 1; '
    'elif [ ! -e "$F" ]; then mv -f -- "$2" "$F" || exit 1; exit 0; '
    'elif [ ! -f "$F" ]; then echo "$F is not a regular file" >&2; exit 1; '
    'elif [ ! -L "$F" ] && ' + fswrite.LIKE_OLD + '; then mv -f -- "$2" "$F" || exit 1; exit 0; fi; '
    '[ -w "$F" ] || exit 3; B="${2%.part}.old"; ' + fswrite.OVERWRITE + '} 9> "$2" || exit 1'
)


_CAN_UPLOAD = 'P="$1"; [ -d "$P" ] || ' + fsbrowse._MISSING_OR_DENIED + '; [ -w "$P" ] && [ -x "$P" ] || exit 3'


async def upload_target(directory: str) -> str:
    """How an upload into `directory` goes: "ssh" or "docker". Checked before the body is read, as a stream
    can't be sent twice."""
    directory = _norm(directory)
    code, _out, err = await ssh_run(["sh", "-c", _CAN_UPLOAD, "sh", directory, "", fswrite.NOT_THERE])
    if code == 0:
        return "ssh"
    if code != fsbrowse.DENIED:
        raise _ssh_failed(directory, code, err, "Uploading")
    await _fallback(directory)
    return "docker"


async def upload(directory: str, name: str, size: int, body: AsyncIterator[bytes]) -> dict:
    directory = _norm(directory)
    fswrite._check_name(name)
    via = await upload_target(directory)
    target = posixpath.join(directory, name)
    if via == "docker":
        async with _helper(directory, True) as (cid, mounted):
            inner = _inside(mounted, directory)
            owner = await bounded(fswrite.owner_of(cid, inner, MOUNT), OP_TIMEOUT_S, " (in a helper)")
            await fswrite.upload(cid, inner, name, size, body, root=MOUNT, owner=owner, archive=False)
        return {"path": target, "via": "docker"}
    cmd = ["sh", "-c", _SSH_RECEIVE, "sh", directory, fswrite._temp_name("part"), str(size), name]
    proc = await _process(cmd)
    # _Body fails on a short or oversized upload and holds each chunk back until the next one (or the end)
    # has arrived, so the script never gets all `size` bytes of an upload that fails.
    chunks = fswrite._Body(body, size)
    failed: Exception | None = None
    try:
        try:
            async for chunk in chunks:
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        except FsError as e:
            failed = e  # the upload broke off: the script sees its input end short and removes the part
        except (OSError, asyncssh.Error):
            pass  # the script stopped reading (it failed); its exit code and stderr say why
        try:
            proc.stdin.write_eof()
        except (OSError, asyncssh.Error):
            pass
        result = await proc.wait(check=False)
    finally:
        proc.close()
    if failed is not None:
        raise failed
    if result.exit_status == 0:
        return {"path": target, "via": "ssh"}
    if result.exit_status == fsbrowse.DENIED:
        raise fsbrowse.denied(target)
    err = result.stderr.decode("utf-8", "replace").strip() if isinstance(result.stderr, bytes) else ""
    raise FsError(fsbrowse._brief(err) or "The upload failed", 409)


async def download(path: str) -> AsyncIterator[bytes]:
    """The file's bytes; the caller has checked with readable() first."""
    path = _norm(path)
    code, _out, _err = await ssh_run(["sh", "-c", '[ -f "$1" ] && [ -r "$1" ]', "sh", path])
    if code != 0:
        await _fallback(path)
        async with _helper(posixpath.dirname(path), False) as (cid, mounted):
            async for chunk in fsbrowse.stream_file(cid, MOUNT, _inside(mounted, path)):
                yield chunk
        return
    proc = await _process(["cat", "--", path])
    try:
        while chunk := await proc.stdout.read(65536):
            yield chunk
        await proc.wait()
    finally:  # broken off: `cat` would wait for a reader, and hold one of the connection's few sessions
        if proc.exit_status is None:
            sshrun.stop(proc)
        proc.close()


async def readable(path: str) -> int:
    """Raise now (before a download starts streaming) if the file can't be read either way; else its size."""
    path = _norm(path)
    try:
        return await fsbrowse.file_size(None, "/", path, run=ssh_run)
    except FsError as e:
        if e.status != 403:
            raise
    await _fallback(path)
    async with _helper(posixpath.dirname(path), False) as (cid, mounted):
        return await bounded(fsbrowse.file_size(cid, MOUNT, _inside(mounted, path)), OP_TIMEOUT_S, " (in a helper)")


async def release_all() -> None:
    """Remove this feature's helpers on the active engine (backend shutdown, engine switch)."""
    for key, (cid, _last) in list(_helpers.items()):
        _forget(key)
        if key[0] == engines.active_id:
            await _remove(cid)
