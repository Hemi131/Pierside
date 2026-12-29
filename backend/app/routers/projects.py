"""Compose projects, derived from container labels (no compose CLI needed)."""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from app.services import busy, containers as svc, hostenv
from app.services.conflicts import safe_start
from app.services.containers import PROJECT_LABEL
from app.services.docker_client import query_json
from app.services.engines import engines
from app.services.pageengine import EngineChanged

router = APIRouter(prefix="/projects", tags=["projects"])


async def _containers(name: str) -> list[dict]:
    raw = await svc.project_containers(name)
    if not raw:
        raise HTTPException(404, f"No containers found for project '{name}'")
    return raw


async def _each(ids: list[str], fn) -> dict:
    results = await asyncio.gather(*(fn(cid) for cid in ids), return_exceptions=True)
    for cid in ids:
        svc.invalidate(cid)
    # A port conflict keeps its details (which container holds the port) so the UI can offer to stop it.
    for r in results:
        if isinstance(r, EngineChanged) or (isinstance(r, HTTPException) and r.status_code == 409):
            raise r
    errors = [f"{cid[:12]}: {getattr(r, 'detail', r)}" for cid, r in zip(ids, results) if isinstance(r, Exception)]
    if errors:
        raise HTTPException(500, "; ".join(errors))
    return {"ok": True, "count": len(ids)}


@router.get("")
async def list_projects():
    projects: dict[str, dict] = {}
    for c in await svc.list_containers(all=True):
        p = c.get("project")
        if not p:
            continue
        entry = projects.setdefault(p, {"name": p, "workingDir": c.get("projectWorkingDir"), "configFiles": c.get("projectConfigFiles"), "containers": []})
        entry["containers"].append(c)
    for p in projects.values():
        p["running"] = sum(1 for c in p["containers"] if c["state"] == "running")
        p["total"] = len(p["containers"])
    return sorted(projects.values(), key=lambda p: p["name"])


@router.post("/{name}/{action}")
async def project_action(name: str, action: Literal["start", "stop", "restart", "pause", "unpause"]):
    raw = await _containers(name)
    busy.check_containers(engines.active_id, *(c["Id"] for c in raw))  # all of them, before the first one is changed
    if action == "start":
        ids = [c["Id"] for c in raw if c["State"] in ("created", "exited", "dead") and not svc.finished_one_off(c)]
    elif action == "stop":
        ids = [c["Id"] for c in raw if c["State"] in ("running", "paused", "restarting")]
    elif action == "pause":
        ids = [c["Id"] for c in raw if c["State"] == "running"]
    elif action == "unpause":
        ids = [c["Id"] for c in raw if c["State"] == "paused"]
    else:
        ids = [c["Id"] for c in raw if not svc.finished_one_off(c)]
    if action in ("start", "restart"):
        return await _each(ids, lambda cid: safe_start(cid, action))
    return await _each(ids, lambda cid: query_json(f"containers/{cid}/{action}", method="POST"))


@router.delete("/{name}")
async def delete_project(name: str, volumes: bool = False, seen: list[str] | None = Query(None)):
    """Like `compose down`: force-remove the project's containers, then its networks. `seen`: the ids (or
    their first 12 characters) the user was asked about; another container in it by now refuses. The answer's
    `networksLeft`: those Docker wouldn't delete (another container uses them), and why."""
    raw = await _containers(name)
    if seen is not None:
        new = [(hostenv.own_name(c) or c["Id"][:12]) for c in raw if not any(len(s) >= 12 and c["Id"].startswith(s) for s in seen)]
        if new:
            raise HTTPException(409, f"The project has containers you weren't asked about ({', '.join(new[:5])}{', …' if len(new) > 5 else ''}). Nothing was deleted; look at it again.")
    busy.check_containers(engines.active_id, *(c["Id"] for c in raw))
    result = await _each(
        [c["Id"] for c in raw],
        lambda cid: query_json(f"containers/{cid}", method="DELETE", params={"force": "true", "v": str(volumes).lower()}),
    )
    nets = await query_json("networks", params={"filters": json.dumps({"label": [f"{PROJECT_LABEL}={name}"]})})
    gone = await asyncio.gather(*(query_json(f"networks/{n['Id']}", method="DELETE") for n in nets), return_exceptions=True)
    left = [{"name": n["Name"], "error": str(getattr(e, "detail", e))} for n, e in zip(nets, gone) if isinstance(e, Exception) and getattr(e, "status_code", None) != 404]
    return {**result, "networksLeft": left}
