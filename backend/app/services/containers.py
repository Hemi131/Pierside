"""Container listing, normalised for the UI (Docker Desktop–style columns)."""

import asyncio
import re
from typing import Any

from app.services import composelabels, hostenv
from app.services.composelabels import CONFIG_FILES_LABEL, PROJECT_LABEL, WORKDIR_LABEL  # noqa: F401 (also imported from here)
from app.services.docker_client import get_docker, query_json

HELPER_LABEL = "com.pierside.helper"  # helper.HELPER_LABEL (which imports a lot)
SERVICE_LABEL = "com.docker.compose.service"
ONEOFF_LABEL = "com.docker.compose.oneoff"
NUMBER_LABEL = "com.docker.compose.container-number"

# id -> subset of inspect data that list/json doesn't provide (StartedAt etc.).
# Invalidated by EngineHub on every container event for that id.
_inspect_cache: dict[str, dict[str, Any]] = {}
_inspect_sem = asyncio.Semaphore(16)
# Docker holds a container while its archive is read or written (`docker cp` of a big folder): its inspect waits as long.
INSPECT_S = 5
# Bumped by every invalidation: an answer asked for before an event and arriving after it is not cached.
_generation = 0

_HEALTH_RE = re.compile(r"\((healthy|unhealthy|health: starting)\)")


def invalidate(container_id: str | None = None) -> None:
    global _generation
    _generation += 1
    if container_id is None:
        _inspect_cache.clear()
    else:
        _inspect_cache.pop(container_id, None)


async def _inspect_extra(cid: str) -> dict[str, Any]:
    cached = _inspect_cache.get(cid)
    if cached is not None:
        return cached
    generation = _generation
    async with _inspect_sem:
        try:
            data = await asyncio.wait_for(query_json(f"containers/{cid}/json"), INSPECT_S)
        except Exception:  # also no answer in time: the row comes without these details, and is asked again
            return {}
    state = data.get("State") or {}
    extra = {
        "startedAt": _nz_time(state.get("StartedAt")),
        "finishedAt": _nz_time(state.get("FinishedAt")),
        "exitCode": state.get("ExitCode"),
        "restartCount": data.get("RestartCount", 0),
        "oomKilled": bool(state.get("OOMKilled")),
    }
    if generation == _generation:
        _inspect_cache[cid] = extra
    return extra


def _nz_time(t: str | None) -> str | None:
    # Docker uses 0001-01-01T00:00:00Z for "never".
    if not t or t.startswith("0001-"):
        return None
    return t


def _ports(raw: list[dict]) -> list[dict]:
    seen = set()
    out = []
    # One of a port published on two addresses: rather the one that isn't the engine's own localhost.
    for p in sorted(raw or [], key=lambda p: str(p.get("IP") or "").startswith("127.") or p.get("IP") == "::1"):
        public = p.get("PublicPort")
        key = (public, p.get("PrivatePort"), p.get("Type"))
        # Docker lists 0.0.0.0 and :: bindings separately; show one.
        if key in seen:
            continue
        seen.add(key)
        out.append({"ip": p.get("IP"), "private": p.get("PrivatePort"), "public": public, "type": p.get("Type", "tcp")})
    out.sort(key=lambda p: (p["public"] is None, p["public"] or 0, p["private"] or 0))
    return out


def is_system(name: str, labels: dict) -> bool:
    """Kubernetes' own containers."""
    return hostenv.is_kubernetes(labels) or name.startswith("k8s_")


def is_extension(labels: dict) -> bool:
    """An extension's container (Pierside's own backend included) or one of Pierside's helpers."""
    return hostenv.is_extension_project(labels.get(PROJECT_LABEL)) or hostenv.EXTENSION_LABEL in labels or HELPER_LABEL in labels


def _normalise(c: dict, extra: dict) -> dict:
    labels = c.get("Labels") or {}
    status = c.get("Status") or ""
    m = _HEALTH_RE.search(status)
    name = hostenv.own_name(c)
    return {
        "id": c["Id"],
        "name": name,
        "image": c.get("Image"),
        "imageId": c.get("ImageID"),
        "command": c.get("Command"),
        "created": c.get("Created"),
        "state": c.get("State"),  # created|running|paused|restarting|removing|exited|dead
        "status": status,
        "health": m.group(1).replace("health: ", "") if m else None,
        "ports": _ports(c.get("Ports")),
        "project": labels.get(PROJECT_LABEL),
        "service": labels.get(SERVICE_LABEL),
        "containerNumber": labels.get(NUMBER_LABEL),
        "projectWorkingDir": labels.get(WORKDIR_LABEL),
        "projectConfigFiles": labels.get(CONFIG_FILES_LABEL),
        # Swarm task containers (grouped under their stack / service in the UI).
        "stack": labels.get("com.docker.stack.namespace"),
        "swarmService": labels.get("com.docker.swarm.service.name"),
        "swarmServiceId": labels.get("com.docker.swarm.service.id"),
        "swarmTaskId": labels.get("com.docker.swarm.task.id"),
        # Hidden by default in the UI, like Docker Desktop's "show system/extension containers".
        "isSystem": is_system(name, labels),
        "isExtension": is_extension(labels),
        "mounts": [
            {"type": m.get("Type"), "name": m.get("Name"), "source": m.get("Source"), "destination": m.get("Destination"), "rw": m.get("RW")}
            for m in c.get("Mounts") or []
        ],
        **extra,
    }


async def _nothing() -> dict:
    return {}


def finished_one_off(c: dict) -> bool:
    """A `docker compose run` container that has ended, of a raw listing: its command ran once and isn't one
    of the project's services, so starting or restarting the project leaves it alone (as Compose does)."""
    return (c.get("Labels") or {}).get(ONEOFF_LABEL) == "True" and c.get("State") not in ("running", "paused", "restarting")


async def list_containers(all: bool = True) -> list[dict]:
    from app.services.engines import engines  # late: it imports hostenv's users

    engine, docker = engines.active_id, get_docker()  # one client: a switch meanwhile can't make another engine answer
    raw = await docker._query_json("containers/json", params={"all": "1" if all else "0"})
    # Pierside's helpers are listed (the UI hides them) but never inspected: a volume transfer's doesn't answer until it ends.
    extras = await asyncio.gather(*(_nothing() if HELPER_LABEL in (c.get("Labels") or {}) else _inspect_extra(c["Id"]) for c in raw))
    locations = await asyncio.gather(*(composelabels.location(docker._query_json, c, engine) for c in raw))
    live_ids = {c["Id"] for c in raw}
    for cid in list(_inspect_cache):
        if cid not in live_ids:
            _inspect_cache.pop(cid, None)
    return [{**_normalise(c, e), "projectLocation": loc} for c, e, loc in zip(raw, extras, locations)]


async def project_containers(project: str) -> list[dict]:
    raw = await query_json(
        "containers/json",
        params={"all": "1", "filters": f'{{"label":["{PROJECT_LABEL}={project}"]}}'},
    )
    return raw
