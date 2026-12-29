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
from app.services.engines import LOCAL_ID, engines
from app.services.scanner import ScanError

router = APIRouter(prefix="/scans", tags=["scans"])


def _image_id(image_id: str) -> str:
    try:
        return f"sha256:{scanstore._hex(image_id)}"
    except ValueError:
        raise HTTPException(400, "Not an image id") from None


async def _arch() -> str:
    return await scanner.engine_arch(get_docker(), engines.active_id)


@router.get("/summary")
async def summary():
    """image id -> {counts, scannedAt, dbUpdatedAt, staleDb, fixable, eosl, outdated}, for the active engine's
    architecture (an id can stand for another content on another one)."""
    return scanstore.summaries(await _arch())


@router.get("/scanner")
async def scanner_state():
    """What a first scan on the active engine would download (for the UI's first-use question)."""
    docker, engine_id = get_docker(), engines.active_id
    present, volume, mount = await asyncio.gather(
        scanner.scanner_present(docker, engine_id),
        _volume_exists(),
        scanner.supports_image_mount(docker),
        return_exceptions=True,
    )
    java = scanner.java_on(engine_id)
    java_present = False
    if java and present is True and volume is True:
        java_present = ((await scanjobs.database_info(docker, engine_id)) or {}).get("java") is not None
    return {
        "image": f"{scanner.scanner_repo(engine_id)}:{scanner.SCANNER_TAG}",
        "scannerPresent": present is True,
        "databasePresent": volume is True,
        "imageMount": mount is True,
        "java": java,  # Java archives are checked on this engine
        "javaDbPresent": java_present,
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
    docker, engine_id = get_docker(), engines.active_id

    async def local() -> dict | None:
        if not await scanner.scanner_present(docker, engine_id) or not await _volume_exists():
            return None
        return await scanjobs.database_info(docker, engine_id)

    info, published = await asyncio.gather(local(), scanner.published_db(engine_id))
    built, checked = published or (None, None)
    java = (info or {}).get("java")
    return {
        "database": {k: v for k, v in info.items() if k != "java"} if info else None,
        "java": {"on": scanner.java_on(engine_id), "database": java},  # the Java DB's dates, null when it has none
        "published": built,
        "publishedCheckedAt": checked,
        "newer": scanner.newer_published(info, built),
        "source": scanner.settings(engine_id)["dbRepository"],  # the engine's own repository, else null (Trivy's defaults)
    }


class ScannerSettings(BaseModel):
    """What is given changes; what is left out stays."""

    engine: str  # named, so a switch meanwhile can't put them on another engine
    dbRepository: str | None = None
    scannerRepository: str | None = None
    insecure: bool = False
    java: bool = False
    javaDbRepository: str | None = None


def _known(engine_id: str) -> str:
    if engine_id != LOCAL_ID and engine_id not in engines.registry.engines:
        raise HTTPException(404, "No such engine")
    return engine_id


def _settings_out(engine_id: str, s: dict) -> dict:
    return {
        **s,
        "engine": engine_id,
        "engineName": scanjobs.engine_name(engine_id),
        "defaults": {
            "dbRepository": "mirror.gcr.io/aquasec/trivy-db:2, then ghcr.io/aquasecurity/trivy-db:2",
            "scannerRepository": scanner.SCANNER_REPO,
            "scannerTag": scanner.SCANNER_TAG,
            "scannerDigest": scanner.SCANNER_DIGEST,
            "javaDbRepository": "mirror.gcr.io/aquasec/trivy-java-db:1, then ghcr.io/aquasecurity/trivy-java-db:1",
        },
    }


@router.get("/settings")
async def get_settings(engine: str | None = None):
    """Where an engine (default: the active one) gets the scanner and its database from (empty: the
    defaults), and those defaults."""
    engine_id = _known(engine or engines.active_id)
    return _settings_out(engine_id, scanner.settings(engine_id))


@router.put("/settings")
async def put_settings(body: ScannerSettings):
    engine_id = _known(body.engine)
    merged = {**scanner.settings(engine_id), **body.model_dump(exclude_unset=True, exclude={"engine"})}
    try:
        return _settings_out(engine_id, await asyncio.to_thread(scanner.save_settings, engine_id, merged))
    except scanner.SettingsError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/database")
async def update_database():
    """Download the newest published vulnerability database to the active engine now (a job, like a scan)."""
    engine_id = engines.active_id
    return scanjobs.update_database(engine_id, scanjobs.engine_name(engine_id))


class JavaDatabase(BaseModel):
    engine: str


def _active(engine_id: str) -> str:
    """Jobs run on the active engine: one named by an older window is refused once another is active."""
    if _known(engine_id) != engines.active_id:
        raise HTTPException(409, "Another engine is active now")
    return engine_id


@router.post("/database/java")
async def add_java_database(body: JavaDatabase):
    """Java scanning was switched on: download the Java DB to the engine now (about 1 GB), a job."""
    engine_id = _active(body.engine)
    return scanjobs.java_database(engine_id, scanjobs.engine_name(engine_id), True)


@router.delete("/database/java")
async def remove_java_database(engine: str):
    """Remove the Java DB from the engine (1.6 GB), a job."""
    engine_id = _active(engine)
    return scanjobs.java_database(engine_id, scanjobs.engine_name(engine_id), False)


@router.delete("/jobs")
async def cancel_all():
    return {"cancelled": scanjobs.cancel()}


@router.delete("/jobs/{jid}")
async def cancel_job(jid: str):
    return {"cancelled": scanjobs.cancel(jid)}


@router.get("/{image_id}")
async def result(image_id: str):
    image_id = _image_id(image_id)
    found = await asyncio.to_thread(scanstore.load, image_id, await _arch())
    if found is None:
        raise HTTPException(404, "Not scanned yet")
    return {**found, "outdated": scanstore.outdated(found)}


@router.get("/{image_id}/sbom")
async def sbom(image_id: str, format: str = "cyclonedx"):
    """An SBOM from the stored report, written by the scanner on the active engine (no network)."""
    image_id = _image_id(image_id)
    if format not in scanner.SBOM_FORMATS:
        raise HTTPException(400, "format: cyclonedx or spdx-json")
    arch = await _arch()
    report = await asyncio.to_thread(scanstore.report, image_id, arch)
    if report is None:
        raise HTTPException(404, "Not scanned yet")
    docker, engine_id = get_docker(), engines.active_id
    try:
        await scanner.ensure_scanner(docker, engine_id)
        data = await scanner.convert(docker, engine_id, report, format)
    except ScanError as e:
        raise HTTPException(502, str(e)) from None
    found = await asyncio.to_thread(scanstore.load, image_id, arch)
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", (found or {}).get("ref") or image_id[7:19]).strip("_")
    filename = f"{base}.{scanner.SBOM_FORMATS[format]}"
    return Response(
        data,
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )
