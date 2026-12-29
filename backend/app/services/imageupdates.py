"""Image update checks: is a newer image out for the tag a running container was created from?

For each running container (not Pierside's own, extensions' or Kubernetes'), the reference it was
created from (Config.Image) is compared:
  * locally: the tag already points to another image than the container's ("pulled": a newer image
    was pulled or built, the container wasn't recreated); no network needed;
  * with the registry: the digest the registry has for the tag now (a manifest HEAD, registry.py) is
    not among the RepoDigests of the container's image ("update").
Other states: "current", "pinned" (created from a digest), "local" (an image with no registry digest:
built or loaded here, or from an image id), "unknown" with a reason (auth / noLogin / authFailed /
loginsOff / noHost: a private image Pierside couldn't read with the engine's login, see
services/credentials.py; notFound; rateLimited; unreachable).

The registry is asked by the backend, never by the engine, at most every CHECK_EVERY_S per reference
(ERROR_RETRY_S after a failure), whichever engines use it; the answers are kept in
/data/image-updates.json across restarts, with the switch (About) and which updates were already
alerted. The active engine is checked by the hub while a UI is connected (hub._image_updates_loop),
watched engines with image update alerts by services/watch.py.
"""

import asyncio
import json
import logging
import os
import time

import aiodocker
import aiohttp

from app.services import credentials, registry
from app.services.engines import DATA_DIR, LOCAL_ID
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.imageupdates")

STATE_FILE = os.path.join(DATA_DIR, "image-updates.json")
CHECK_EVERY_S = 6 * 3600  # a registry's answer is used this long
ERROR_RETRY_S = 3600  # a failed answer this long
FORCE_MIN_S = 60  # "Check now" asks a registry again only after this long
RECHECK_S = 15 * 60  # the hub looks again this often (cheap: mostly local inspects and cached answers)
DEBOUNCE_S = 2.0
REGISTRY_CONCURRENCY = 4
REQUEST_TIMEOUT_S = 8
KEEP_ANSWERS_S = 7 * 24 * 3600

_state: dict | None = None
_created_from: dict[tuple[str, str], str] = {}  # (engine id, container id) -> Config.Image (never changes)
_results: dict[str, dict] = {}  # engine id -> {"checkedAt", "containers": {id: status}}
_locks: dict[str, asyncio.Lock] = {}
_inflight: dict[str, asyncio.Future] = {}
_wake: asyncio.Event | None = None


# ---- stored state ----------------------------------------------------------------------------------


def _load() -> dict:
    global _state
    if _state is None:
        raw: dict = {}
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as e:
            keep_unreadable(STATE_FILE, e)
            raw = {}
        remote = raw.get("remote") if isinstance(raw.get("remote"), dict) else {}
        alerted = raw.get("alerted") if isinstance(raw.get("alerted"), dict) else {}
        _state = {
            "enabled": raw.get("enabled", True) is not False,
            "remote": {str(k): v for k, v in remote.items() if isinstance(v, dict) and isinstance(v.get("at"), (int, float))},
            "alerted": {str(e): {str(r): str(d) for r, d in (refs or {}).items()} for e, refs in alerted.items() if isinstance(refs, dict)},
        }
    return _state


def _save() -> None:
    s = _load()
    now = time.time()
    s["remote"] = {k: v for k, v in s["remote"].items() if now - v["at"] < KEEP_ANSWERS_S}
    try:
        write_json(STATE_FILE, s, indent=None)
    except OSError as e:
        log.warning("can't write %s: %s", STATE_FILE, e)


def enabled() -> bool:
    return _load()["enabled"]


def set_enabled(on: bool) -> None:
    _load()["enabled"] = bool(on)
    _save()
    if not on:
        _results.clear()
    poke()


def forget_engine(engine_id: str) -> None:
    """An engine removed from Pierside."""
    _results.pop(engine_id, None)
    for key in [k for k in _auth_misses if k[0] == engine_id]:
        _auth_misses.pop(key, None)
    if _load()["alerted"].pop(engine_id, None) is not None:
        _save()
    for key in [k for k in _created_from if k[0] == engine_id]:
        _created_from.pop(key, None)


def result(engine_id: str) -> dict:
    return _results.get(engine_id) or {"checkedAt": None, "containers": {}}


# ---- waking the active engine's check (hub) ---------------------------------------------------------


def wake_event() -> asyncio.Event:
    global _wake
    if _wake is None:
        _wake = asyncio.Event()
    return _wake


def poke() -> None:
    """Something changed (an image pulled or tagged, a container started or removed): look again soon."""
    wake_event().set()


def recreated(engine_id: str, ref: str | None) -> None:
    """A container was recreated (Pull & recreate, MCP): its status changes now, not at the next round."""
    poke()


# ---- the registry's answers ----------------------------------------------------------------------------


AUTH_REASONS = {"auth", "authFailed", "noLogin", "noHost", "loginsOff", "plainHttp", "redirected"}
_auth_misses: dict[tuple[str, str], tuple[dict, int]] = {}  # (engine, ref) -> (answer, credentials generation)


async def _remote(ref: registry.Ref, http: aiohttp.ClientSession, sem: asyncio.Semaphore, force: bool,
                  engine_id: str = LOCAL_ID, ssh: credentials.SshProvider | None = None, wait: float = 0.0) -> dict:
    """{"digest", "at"} or {"error": reason, "at"}: from the stored answers while fresh, else asked.
    A registry that wants a login is asked with the engine's (services/credentials.py); such a failure
    is kept per engine in memory only, and only until a login arrives or changes."""
    key = ref.canonical
    s = _load()
    miss = _auth_misses.get((engine_id, key))
    # A miss is kept until a login arrives (the generation moves); one where nobody could be asked
    # ("auth": no Pierside window was open) only until a window is there to ask.
    if (miss and miss[1] == credentials.generation() and time.time() - miss[0]["at"] < (FORCE_MIN_S if force else ERROR_RETRY_S)
            and not (miss[0]["error"] == credentials.UNASKED and credentials.can_ask(engine_id))):
        return miss[0]
    old = s["remote"].get(key)
    if old and old.get("error") not in AUTH_REASONS:
        age = time.time() - old["at"]
        if age < (FORCE_MIN_S if force else (ERROR_RETRY_S if old.get("error") else CHECK_EVERY_S)):
            return old
    flight = f"{engine_id}\0{key}"
    running = _inflight.get(flight)
    if running is not None:
        return await asyncio.shield(running)
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _inflight[flight] = fut
    try:
        async with sem:
            try:
                digest = await credentials.with_login(
                    engine_id, credentials.server_of(ref), lambda cred: registry.remote_digest(ref, http, cred=cred), wait=wait, ssh=ssh)
                answer = {"digest": digest, "at": time.time()}
            except registry.RegistryError as e:
                log.info("can't read %s from its registry: %s", key, e)
                answer = {"error": e.reason, "at": time.time()}
            except (aiohttp.ClientError, TimeoutError, OSError) as e:
                log.info("can't read %s from its registry: %s", key, e)
                answer = {"error": "unreachable", "at": time.time()}
        if answer.get("error") in AUTH_REASONS:
            _auth_misses[(engine_id, key)] = (answer, credentials.generation())
            s["remote"].pop(key, None)
        else:
            _auth_misses.pop((engine_id, key), None)
            s["remote"][key] = answer
        fut.set_result(answer)
        return answer
    except BaseException as e:
        if isinstance(e, asyncio.CancelledError):
            fut.cancel()
        else:
            fut.set_exception(e)
            fut.exception()  # read, so an answer nobody else waited for isn't reported as never retrieved
        raise
    finally:
        _inflight.pop(flight, None)


# ---- one engine ------------------------------------------------------------------------------------


def _repo_digests(image: dict | None, ref: registry.Ref) -> set[str]:
    """The image's digests in the reference's repository (RepoDigests are "repo@sha256:…")."""
    out = set()
    for rd in (image or {}).get("RepoDigests") or []:
        repo, _, digest = rd.partition("@")
        parsed = registry.parse_ref(repo)
        if digest and parsed and parsed.name == ref.name:
            out.add(digest)
    return out


def decide(ref_text: str, container_image_id: str, tag_image: dict | None, own_image: dict | None, remote: dict | None) -> dict:
    """One container's status from what is known (pure: tested in dev/tests/test_imageupdates.py).
    `tag_image`: the image the reference's tag points to on the engine now (None: no such tag any more);
    `own_image`: the container's own image; `remote`: the registry's answer (None: not asked)."""
    ref = registry.parse_ref(ref_text)
    if ref is None:
        return {"state": "local", "ref": ref_text}
    if ref.digest:
        return {"state": "pinned", "ref": ref_text}
    if tag_image and tag_image.get("Id") and tag_image["Id"] != container_image_id:
        return {"state": "pulled", "ref": ref_text}
    digests = _repo_digests(own_image, ref)
    if not digests:
        return {"state": "local", "ref": ref_text}
    if remote is None:
        return {"state": "unknown", "ref": ref_text, "reason": "unreachable"}
    if remote.get("error"):
        return {"state": "unknown", "ref": ref_text, "reason": remote["error"], "checkedAt": remote["at"]}
    if remote.get("digest") in digests:
        return {"state": "current", "ref": ref_text, "checkedAt": remote["at"]}
    return {"state": "update", "ref": ref_text, "digest": remote.get("digest"), "checkedAt": remote["at"]}


def needs_registry(ref_text: str, container_image_id: str, tag_image: dict | None, own_image: dict | None) -> registry.Ref | None:
    """The reference to ask the registry about, or None when the local facts decide."""
    ref = registry.parse_ref(ref_text)
    if ref is None or ref.digest:
        return None
    if tag_image and tag_image.get("Id") and tag_image["Id"] != container_image_id:
        return None
    return ref if _repo_digests(own_image, ref) else None


async def _inspect_image(docker: aiodocker.Docker, ref: str) -> dict | None:
    try:
        return await docker._query_json(f"images/{ref}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise


async def check_engine(engine_id: str, docker: aiodocker.Docker, force: bool = False,
                       ssh: credentials.SshProvider | None = None, wait: float = 0.0) -> dict:
    """Every running container's status on this engine; kept for GET /image-updates and announced to
    the UI when it changed. `ssh`: the engine's server for its logins (None: the active engine's);
    `wait`: how long a registry that wants a login may wait for it."""
    from app.services.mcp_tools import _name, _protected  # late: the tools module is large

    if not enabled():
        return result(engine_id)
    lock = _locks.setdefault(engine_id, asyncio.Lock())
    async with lock:
        raw = await docker._query_json("containers/json", params={"filters": json.dumps({"status": ["running"]})})
        mine = [c for c in raw if not _protected(c)]
        alive = {c["Id"] for c in mine}
        for key in [k for k in _created_from if k[0] == engine_id and k[1] not in alive]:
            _created_from.pop(key, None)
        for c in mine:
            if (engine_id, c["Id"]) not in _created_from:
                try:
                    info = await docker._query_json(f"containers/{c['Id']}/json")
                except aiodocker.DockerError:
                    continue
                _created_from[(engine_id, c["Id"])] = str((info.get("Config") or {}).get("Image") or "")
        images: dict[str, dict | None] = {}  # by reference or id, for this round only

        async def image(ref: str) -> dict | None:
            if ref not in images:
                images[ref] = await _inspect_image(docker, ref)
            return images[ref]

        facts = []  # (container, ref text, tag image, own image)
        for c in mine:
            ref_text = _created_from.get((engine_id, c["Id"]))
            if not ref_text:
                continue
            parsed = registry.parse_ref(ref_text)
            tag_image = await image(ref_text) if parsed and not parsed.digest else None
            own = await image(c.get("ImageID") or "") if c.get("ImageID") else None
            facts.append((c, ref_text, tag_image, own))
        asked = {}
        sem = asyncio.Semaphore(REGISTRY_CONCURRENCY)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)) as http:
            refs = {r.canonical: r for c, t, tag, own in facts if (r := needs_registry(t, c.get("ImageID") or "", tag, own))}
            answers = await asyncio.gather(*(_remote(r, http, sem, force, engine_id, ssh, wait) for r in refs.values()))
            asked = dict(zip(refs, answers))
        out = {}
        for c, ref_text, tag_image, own in facts:
            r = needs_registry(ref_text, c.get("ImageID") or "", tag_image, own)
            status = decide(ref_text, c.get("ImageID") or "", tag_image, own, asked.get(r.canonical) if r else None)
            labels = c.get("Labels") or {}
            status["name"] = _name(c)
            if labels.get("com.docker.compose.project"):
                status["project"] = labels["com.docker.compose.project"]
                status["service"] = labels.get("com.docker.compose.service") or ""
            out[c["Id"]] = status
        _save()
        previous = (_results.get(engine_id) or {}).get("containers")
        _results[engine_id] = {"checkedAt": time.time(), "containers": out}
        if previous != out:
            _announce(engine_id)
        return _results[engine_id]


def _announce(engine_id: str) -> None:
    from app.services.engines import engines
    from app.services.hub import hub  # late: hub imports this module

    if engine_id == engines.active_id:
        hub.broadcast({"type": "event", "event": {"type": "imageUpdates", "action": "checked", "id": engine_id}})


# ---- alerts (watched engines) ----------------------------------------------------------------------


def new_updates(engine_id: str, checked: dict) -> list[dict]:
    """Updates on this engine not alerted before (once per reference and registry digest), as
    {"ref", "digest", "names", "containerId"}; recorded as alerted."""
    by_ref: dict[str, dict] = {}
    for cid, st in (checked.get("containers") or {}).items():
        if st.get("state") != "update" or not st.get("digest"):
            continue
        ref = registry.parse_ref(st["ref"])
        key = ref.canonical if ref else st["ref"]
        entry = by_ref.setdefault(key, {"ref": st["ref"], "digest": st["digest"], "names": [], "containerId": cid})
        entry["names"].append(st.get("name") or cid[:12])
    told = _load()["alerted"].setdefault(engine_id, {})
    out = []
    for key, entry in by_ref.items():
        if told.get(key) != entry["digest"]:
            told[key] = entry["digest"]
            out.append(entry)
    if out:
        _save()
    return out


def alert_problem(update: dict) -> dict:
    """An alert (services/alerts.py shape) for watch.emit."""
    names = ", ".join(sorted(update["names"])[:5]) + (f" and {len(update['names']) - 5} more" if len(update["names"]) > 5 else "")
    return {
        "kind": "image-update",
        "severity": "info",
        "name": update["ref"],
        "containerId": update["containerId"],
        "message": f"Newer image for {update['ref']} ({names})",
        "at": time.time(),
    }
