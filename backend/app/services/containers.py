"""Container listing, normalised for the UI (Docker Desktop–style columns)."""

import asyncio
import re
from typing import Any

from app.services import composelabels, hostenv
from app.services.composelabels import CONFIG_FILES_LABEL, PROJECT_LABEL, WORKDIR_LABEL  # noqa: F401 (also imported from here)
from app.services.docker_client import query_json

SERVICE_LABEL = "com.docker.compose.service"
NUMBER_LABEL = "com.docker.compose.container-number"

# id -> subset of inspect data that list/json doesn't provide (StartedAt etc.).
# Invalidated by EngineHub on every container event for that id.
_inspect_cache: dict[str, dict[str, Any]] = {}
_inspect_sem = asyncio.Semaphore(16)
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
            data = await query_json(f"containers/{cid}/json")
        except Exception:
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
    for p in raw or []:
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
    return hostenv.is_extension_project(labels.get(PROJECT_LABEL)) or hostenv.EXTENSION_LABEL in labels or "com.pierside.helper" in labels


def _normalise(c: dict, extra: dict) -> dict:
    labels = c.get("Labels") or {}
    status = c.get("Status") or ""
    m = _HEALTH_RE.search(status)
    name = (c.get("Names") or ["/"])[0].lstrip("/")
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


async def list_containers(all: bool = True) -> list[dict]:
    raw = await query_json("containers/json", params={"all": "1" if all else "0"})
    extras = await asyncio.gather(*(_inspect_extra(c["Id"]) for c in raw))
    locations = await asyncio.gather(*(composelabels.location(query_json, c) for c in raw))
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
