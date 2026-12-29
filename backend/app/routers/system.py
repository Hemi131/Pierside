"""Disk usage (docker system df) per category, with one-click cleanup per category."""

import asyncio
import json
from pathlib import Path
from typing import Literal

import aiodocker
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.routers.images import is_system as is_system_image
from app.routers.images import split_ref
from app.services import containers as containers_svc
from app.services import busy, hostenv, updates
from app.services.docker_client import query_json
from app.services.engines import engines

router = APIRouter(prefix="/system", tags=["system"])

TOP = 8  # largest items listed per category


def _name(c: dict) -> str:
    return hostenv.own_name(c)


def _image_name(i: dict) -> str:
    tags = [t for t in i.get("RepoTags") or [] if t != "<none>:<none>"]
    if tags:
        return tags[0]
    digests = i.get("RepoDigests") or []
    if digests:
        return digests[0].split("@", 1)[0] + ":<none>"
    return i["Id"].removeprefix("sha256:")[:12]


def _hidden_container(c: dict) -> bool:
    labels = c.get("Labels") or {}
    return containers_svc.is_system(_name(c), labels) or containers_svc.is_extension(labels)


def _hidden_image(i: dict) -> bool:
    """As the Images list: hidden when every tag is a system image's (an untagged image never is)."""
    labels = i.get("Labels") or {}
    tags = [t for t in i.get("RepoTags") or [] if t != "<none>:<none>"]
    return bool(tags) and all(is_system_image(split_ref(t)[0], labels) for t in tags)


def _hidden_volume(v: dict) -> bool:
    return hostenv.is_extension_project((v.get("Labels") or {}).get(containers_svc.PROJECT_LABEL)) or hostenv.is_extension_name(v.get("Name"))


def _size(v) -> int:
    return v if isinstance(v, int) and v > 0 else 0


def _daemon_totals(df: dict, key: str, fallback: dict) -> dict:
    """Newer engines (API >= 1.52) compute totals themselves (`ImageUsage` etc.); prefer those."""
    u = df.get(key)
    if not isinstance(u, dict) or "TotalSize" not in u:
        return fallback
    return {"count": u.get("TotalCount", fallback["count"]), "active": u.get("ActiveCount", 0), "size": u.get("TotalSize", 0), "reclaimable": u.get("Reclaimable", 0)}


@router.get("/host")
async def host_info():
    """Where Pierside runs and what the local engine is (services/hostenv.py), for the UI's wording."""
    return hostenv.info()


@router.get("/version")
async def version():
    """This build's version and, unless switched off, whether a newer release exists."""
    return await updates.version_info()


class UpdateCheck(BaseModel):
    check: bool


@router.put("/version")
async def set_update_check(body: UpdateCheck):
    updates.set_check_enabled(body.check)
    return await updates.version_info()


LICENSES_DIR = Path("/licenses")  # filled at image build time (Dockerfile)
_LICENSE_TITLES = {
    "LICENSE": "Pierside (Apache-2.0)",
    "NOTICE": "Pierside NOTICE",
    "THIRD_PARTY_NOTICES.md": "Overview of third-party components",
    "ui.txt": "Web UI: bundled libraries",
    "backend.txt": "Backend: Python packages",
    "backend-native.txt": "Backend: libraries compiled into the Python packages",
    "python.txt": "Backend: the Python interpreter",
    "debian.txt": "Backend: Debian packages of the base image",
    "go.txt": "Setup helper: Go standard library and runtime",
}


def _license_files() -> dict[str, Path]:
    """Only the files the image ships, by name: nothing outside /licenses can be asked for."""
    if not LICENSES_DIR.is_dir():
        return {}
    return {p.name: p for p in sorted(LICENSES_DIR.iterdir()) if p.is_file()}


@router.get("/licenses")
async def licenses():
    """The licence texts shipped in this image (About → Open-source licenses)."""
    files = _license_files()
    order = list(_LICENSE_TITLES)
    names = sorted(files, key=lambda n: (order.index(n) if n in order else len(order), n))
    return [{"name": n, "title": _LICENSE_TITLES.get(n, n), "size": files[n].stat().st_size} for n in names]


@router.get("/licenses/{name}")
async def license_text(name: str):
    path = _license_files().get(name)
    if path is None:
        raise HTTPException(404, "No such licence file")
    return {"name": name, "text": path.read_text(encoding="utf-8", errors="replace")}


@router.get("/df")
async def disk_usage():
    """Slow on big engines (walks container layers and volumes); the UI shows a spinner."""
    return summarise_df(await query_json("system/df"))


def summarise_df(df: dict) -> dict:
    """`GET /system/df` -> per category: count, active, size, reclaimable (as `docker system df`) and the largest items.

    Totals are the whole engine's; the largest items leave out what the lists hide by default (system and
    extension containers, Pierside's own included; system images; extension volumes)."""
    images = df.get("Images") or []
    containers = df.get("Containers") or []
    volumes = df.get("Volumes") or []
    cache = df.get("BuildCache") or []

    # Fallback for older engines: the same arithmetic the docker CLI used.
    img_total = _size(df.get("LayersSize"))
    img_used = sum(_size(i.get("Size")) - _size(i.get("SharedSize")) for i in images if i.get("Containers"))
    ctr_total = sum(_size(c.get("SizeRw")) for c in containers)
    ctr_reclaim = sum(_size(c.get("SizeRw")) for c in containers if c.get("State") != "running")
    vol_size = lambda v: _size((v.get("UsageData") or {}).get("Size"))  # noqa: E731
    vol_refs = lambda v: (v.get("UsageData") or {}).get("RefCount") or 0  # noqa: E731
    cache_own = [b for b in cache if not b.get("Shared")]

    return {
        "images": {
            **_daemon_totals(
                df,
                "ImageUsage",
                {
                    "count": len(images),
                    "active": sum(1 for i in images if i.get("Containers")),
                    "size": img_total,
                    "reclaimable": max(img_total - img_used, 0),
                },
            ),
            "top": [
                {"id": i["Id"], "name": _image_name(i), "size": _size(i.get("Size")), "inUse": bool(i.get("Containers"))}
                for i in sorted((i for i in images if not _hidden_image(i)), key=lambda i: _size(i.get("Size")), reverse=True)[:TOP]
            ],
        },
        "containers": {
            **_daemon_totals(
                df,
                "ContainerUsage",
                {
                    "count": len(containers),
                    "active": sum(1 for c in containers if c.get("State") == "running"),
                    "size": ctr_total,
                    "reclaimable": ctr_reclaim,
                },
            ),
            "top": [
                {"id": c["Id"], "name": _name(c), "size": _size(c.get("SizeRw")), "inUse": c.get("State") == "running", "state": c.get("State")}
                for c in sorted((c for c in containers if not _hidden_container(c)), key=lambda c: _size(c.get("SizeRw")), reverse=True)[:TOP]
            ],
        },
        "volumes": {
            **_daemon_totals(
                df,
                "VolumeUsage",
                {
                    "count": len(volumes),
                    "active": sum(1 for v in volumes if vol_refs(v)),
                    "size": sum(vol_size(v) for v in volumes),
                    "reclaimable": sum(vol_size(v) for v in volumes if not vol_refs(v)),
                },
            ),
            "top": [
                {"id": v["Name"], "name": v["Name"], "size": vol_size(v), "inUse": bool(vol_refs(v))}
                for v in sorted((v for v in volumes if not _hidden_volume(v)), key=vol_size, reverse=True)[:TOP]
            ],
        },
        "buildCache": {
            **_daemon_totals(
                df,
                "BuildCacheUsage",
                {
                    "count": len(cache),
                    "active": sum(1 for b in cache if b.get("InUse")),
                    "size": sum(_size(b.get("Size")) for b in cache_own),
                    "reclaimable": sum(_size(b.get("Size")) for b in cache_own if not b.get("InUse")),
                },
            ),
            "top": [
                {
                    "id": b.get("ID"),
                    "name": (b.get("Description") or b.get("Type") or b.get("ID") or "")[:120],
                    "size": _size(b.get("Size")),
                    "inUse": bool(b.get("InUse")),
                    "lastUsed": b.get("LastUsedAt"),
                }
                for b in sorted(cache_own, key=lambda b: _size(b.get("Size")), reverse=True)[:TOP]
            ],
        },
    }


_STOPPED = ("created", "exited", "dead")


async def _prune_containers() -> dict:
    """The stopped containers, one by one like the engine's prune (unnamed volumes stay), except Pierside's
    own, extensions' and Kubernetes': the pages hide those, and a stopped extension needs its container."""
    raw = await query_json("containers/json", params={"all": "1", "size": "1", "filters": json.dumps({"status": list(_STOPPED)})})
    targets = [c for c in raw if c.get("State") in _STOPPED and not hostenv.is_protected(c.get("Labels"), _name(c))]
    kept = [_name(c) for c in targets if busy.held(engines.active_id, c["Id"])]  # stopped by Pierside itself, for a moment
    targets = [c for c in targets if not busy.held(engines.active_id, c["Id"])]
    limit = asyncio.Semaphore(8)

    async def remove(c: dict) -> int | None:
        async with limit:
            if busy.held(engines.active_id, c["Id"]):
                kept.append(_name(c))
                return None
            try:
                await query_json(f"containers/{c['Id']}", method="DELETE")  # not forced: one started meanwhile stays
            except aiodocker.DockerError:
                return None
        return _size(c.get("SizeRw"))

    sizes = [s for s in await asyncio.gather(*(remove(c) for c in targets)) if s is not None]
    containers_svc.invalidate()
    return {"deleted": len(sizes), "spaceReclaimed": sum(sizes), "kept": kept}


@router.post("/prune/{kind}")
async def prune(kind: Literal["containers", "images", "volumes", "buildCache"]):
    if kind == "containers":
        return await _prune_containers()
    if kind == "images":
        from app.routers.images import prune_images

        res = await prune_images("unused")  # never images of extensions or Kubernetes
        return {"deleted": len(res["deleted"]), "spaceReclaimed": res["spaceReclaimed"]}
    if kind == "volumes":
        from app.routers.volumes import prune_unused

        res = await prune_unused()  # never extension volumes
        return {"deleted": len(res["deleted"]), "spaceReclaimed": res["spaceReclaimed"]}
    res = await query_json("build/prune", method="POST", params={"all": "true"})
    return {"deleted": len(res.get("CachesDeleted") or []), "spaceReclaimed": res.get("SpaceReclaimed", 0)}
