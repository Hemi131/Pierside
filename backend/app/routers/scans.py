"""Vulnerability scans of images (services/scanner.py, scanjobs.py, scanstore.py)."""

import asyncio
import re
from urllib.parse import quote

import aiodocker
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from app.services import scanjobs, scanner, scanstore
from app.services.docker_client import get_docker, query_json
from app.services.engines import engines
from app.services.scanner import ScanError

router = APIRouter(prefix="/scans", tags=["scans"])


def _image_id(image_id: str) -> str:
    try:
        return f"sha256:{scanstore._hex(image_id)}"
    except ValueError:
        raise HTTPException(400, "Not an image id") from None


@router.get("/summary")
async def summary():
    """image id -> {counts, scannedAt, dbUpdatedAt, staleDb, fixable, eosl, outdated}."""
    return scanstore.summaries()


@router.get("/scanner")
async def scanner_state():
    """What a first scan on the active engine would download (for the UI's first-use question)."""
    docker = get_docker()
    present, volume, mount = await asyncio.gather(
        scanner.scanner_present(docker),
        _volume_exists(),
        scanner.supports_image_mount(docker),
        return_exceptions=True,
    )
    return {
        "image": f"{scanner.SCANNER_REPO}:{scanner.SCANNER_TAG}",
        "scannerPresent": present is True,
        "databasePresent": volume is True,
        "imageMount": mount is True,
    }


async def _volume_exists() -> bool:
    try:
        await query_json(f"volumes/{scanner.CACHE_VOLUME}")
        return True
    except aiodocker.DockerError as e:
        if e.status == 404:
            return False
        raise


@router.get("/jobs")
async def list_jobs():
    return scanjobs.jobs()


class StartScans(BaseModel):
    images: list[str]  # refs or ids on the active engine


@router.post("")
async def start_scans(body: StartScans):
    engine_id = engines.active_id
    name = scanjobs.engine_name(engine_id)
    started, errors = [], []
    for ref in dict.fromkeys(body.images):
        try:
            info = await query_json(f"images/{quote(ref, safe='')}/json")
        except aiodocker.DockerError as e:
            errors.append({"ref": ref, "error": "No such image" if e.status == 404 else scanner._docker_message(e)})
            continue
        tags = [t for t in (info.get("RepoTags") or []) if t != "<none>:<none>"]
        shown = ref if not re.match(r"^(sha256:)?[0-9a-f]{12,64}$", ref) else (tags[0] if tags else info["Id"][7:19])
        started.append(scanjobs.start(engine_id, name, info["Id"], shown))
    return {"jobs": started, "errors": errors}


@router.get("/database")
async def database():
    """The active engine's vulnerability database ({updatedAt, downloadedAt}, epoch seconds, or null), when
    the newest published one was built (`published`, null if the registry didn't answer), and whether that
    one is newer (`newer`)."""
    docker = get_docker()

    async def local() -> dict | None:
        if not await scanner.scanner_present(docker) or not await _volume_exists():
            return None
        return await scanjobs.database_info(docker, engines.active_id)

    info, published = await asyncio.gather(local(), scanner.published_db())
    return {
        "database": info,
        "published": published,
        "publishedCheckedAt": scanner.published_checked_at if published is not None else None,
        "newer": scanner.newer_published(info, published),
    }


@router.post("/database")
async def update_database():
    """Download the newest published vulnerability database to the active engine now (a job, like a scan)."""
    engine_id = engines.active_id
    return scanjobs.update_database(engine_id, scanjobs.engine_name(engine_id))


@router.delete("/jobs")
async def cancel_all():
    return {"cancelled": scanjobs.cancel()}


@router.delete("/jobs/{jid}")
async def cancel_job(jid: str):
    return {"cancelled": scanjobs.cancel(jid)}


@router.get("/{image_id}")
async def result(image_id: str):
    image_id = _image_id(image_id)
    found = await asyncio.to_thread(scanstore.load, image_id)
    if found is None:
        raise HTTPException(404, "Not scanned yet")
    return {**found, "outdated": scanstore.outdated(found)}


@router.get("/{image_id}/sbom")
async def sbom(image_id: str, format: str = "cyclonedx"):
    """An SBOM from the stored report, written by the scanner on the active engine (no network)."""
    image_id = _image_id(image_id)
    if format not in scanner.SBOM_FORMATS:
        raise HTTPException(400, "format: cyclonedx or spdx-json")
    report = await asyncio.to_thread(scanstore.report, image_id)
    if report is None:
        raise HTTPException(404, "Not scanned yet")
    docker = get_docker()
    try:
        await scanner.ensure_scanner(docker)
        data = await scanner.convert(docker, report, format)
    except ScanError as e:
        raise HTTPException(502, str(e)) from None
    found = await asyncio.to_thread(scanstore.load, image_id)
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", (found or {}).get("ref") or image_id[7:19]).strip("_")
    filename = f"{base}.{scanner.SBOM_FORMATS[format]}"
    return Response(
        data,
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )
