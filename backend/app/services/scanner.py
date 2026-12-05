"""Vulnerability scans of images with Trivy, in short-lived containers on the image's own engine.

No Docker socket is ever given to the scanner. Two kinds of runs, with different rights:

- **Database update**: network, the cache volume writable, no image. Downloads Trivy's vulnerability
  database into the volume `pierside-scan-cache` (one per engine, about 2 GB unpacked).
- **Scan**: no network, the cache volume read-only, the image read-only. Engines with API >= 1.48
  (Docker Engine 28) mount the image itself (`Mounts: Type=image`) and Trivy scans it as a root
  filesystem; older ones get `docker save` unpacked into the container (an OCI layout) through the
  archive API, and Trivy reads that. Verified: both give the same findings as `trivy image`.

So the container that sees an image's content can never reach the network. Every run is created,
given its input, started, waited for, read (stdout = JSON) and removed by the caller; leftovers carry
`com.pierside.helper=scan` (not `true`: an engine switch's remove_all_helpers must not kill a scan
running on its own connection) and are removed by `sweep`.

Every function takes the engine's client: the UI's jobs open their own (scanjobs), the AI's tools pass
their call's.
"""

import asyncio
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import struct
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable
from datetime import datetime
from typing import TypeVar
from urllib.parse import quote

import aiodocker
import aiohttp

from app.services import hostenv
from app.services.docker_client import STREAM_TIMEOUT
from app.services.engines import DATA_DIR
from app.services.helper import HELPER_LABEL, OWNER_LABEL, install_id
from app.services.scanstore import SEVERITIES
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.scanner")

# Pinned by digest (the multi-arch index of the tag); bump with dev/RELEASING.md "Trivy".
SCANNER_REPO = "ghcr.io/aquasecurity/trivy"
SCANNER_TAG = "0.77.0"
SCANNER_DIGEST = "sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"
SCANNER_IMAGE = f"{SCANNER_REPO}@{SCANNER_DIGEST}"  # the default source; what runs is scanner_image()

CACHE_VOLUME = hostenv.SCAN_CACHE_VOLUME  # protected: hostenv.is_extension_name
CACHE_LABEL = "com.pierside.scan-cache"
SCAN_LABEL = "scan"  # HELPER_LABEL's value on scanner containers
CACHE = "/cache"
IMAGE_MOUNT_API = (1, 48)

DB_MAX_AGE_S = 24 * 3600  # update the database before a scan when it is older than this

API_S = 30  # one Docker API call
PULL_S = 600  # the scanner image (about 90 MB to download)
DB_S = 600  # the database download
SCAN_S = 900  # one scan, including an older engine's image transfer
CONVERT_S = 120  # an SBOM from a stored report

SBOM_FORMATS = {"cyclonedx": "cdx.json", "spdx-json": "spdx.json"}

T = TypeVar("T")


class ScanError(Exception):
    """A scan step failed; the message is for the user."""


async def bounded(aw: Awaitable[T], seconds: float, what: str) -> T:
    try:
        return await asyncio.wait_for(aw, seconds)
    except TimeoutError:
        raise ScanError(f"The engine took too long {what}") from None


async def _call(docker: aiodocker.Docker, path: str, method: str = "POST", params: dict | None = None) -> None:
    """A Docker call whose answer has no body (start, tag, delete)."""
    async with docker._query(path, method=method, params=params):
        pass


def _docker_message(e: aiodocker.DockerError) -> str:
    return (e.message.get("message") if isinstance(e.message, dict) else str(e.message)) or str(e)


# ---- where Trivy comes from (the user's own registry, e.g. a company mirror) ---------------------------

# Per engine (engines reach different registries): /data/scanner.json = {"engines": {<engine id>:
# {dbRepository, scannerRepository, insecure}}}; an engine not in it uses Trivy's defaults and ghcr.io.
# The scanner image is always the pinned digest, from whichever repository; the engine pulls it, so the
# engine itself must trust that registry. `insecure` is for what Pierside and Trivy fetch themselves: the
# database download (Trivy --insecure) and the check for a newer one. Every function that runs the
# scanner or reads the database therefore takes the engine's id.
SETTINGS_FILE = os.path.join(DATA_DIR, "scanner.json")
DB_TAG = "2"  # the database's schema version, Trivy's own default tag
_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")
_PATH_PART = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_TAG = re.compile(r"^\w[\w.-]{0,127}$")
_DEFAULTS = {"dbRepository": None, "scannerRepository": None, "insecure": False}
_settings: dict[str, dict] | None = None  # engine id -> its settings (only engines with their own)


class SettingsError(ValueError):
    """A setting that can't be used; the message is for the user."""


def _split_repo(text: str, what: str, tag_allowed: bool) -> tuple[str, str, str | None]:
    """"host[:port]/path[:tag]" -> (host, path, tag or None). The registry's address is required."""
    ref = text.strip()
    if "@" in ref:
        raise SettingsError(f"{what}: give a repository, without a digest.")
    tag = None
    head, sep, tail = ref.rpartition(":")
    if sep and "/" not in tail:  # a registry port is not a tag
        ref, tag = head, tail
    host, slash, path = ref.partition("/")
    if not slash or not path or not _HOST.match(host) or not ("." in host or ":" in host or host.split(":")[0] == "localhost"):
        raise SettingsError(f"{what}: start with the registry's address, e.g. nexus.example.com:8443/{'aquasec/trivy-db' if tag_allowed else 'aquasecurity/trivy'}.")
    if not all(_PATH_PART.match(p) for p in path.split("/")):
        raise SettingsError(f"{what}: a repository name has lower-case letters, digits and . _ - between slashes.")
    if tag is not None and not tag_allowed:
        raise SettingsError(f"{what}: give the repository without a tag; Pierside pulls the scanner version it was tested with ({SCANNER_TAG}).")
    if tag is not None and not _TAG.match(tag):
        raise SettingsError(f"{what}: {tag!r} is not a tag.")
    return host, path, tag


def _clean(raw: dict) -> dict:
    """Settings as given (or stored) -> normalised: the database's repository with its tag, empty -> None.
    Raises SettingsError."""
    db = str(raw.get("dbRepository") or "").strip() or None
    image = str(raw.get("scannerRepository") or "").strip() or None
    if db:
        host, path, tag = _split_repo(db, "Database repository", True)
        db = f"{host}/{path}:{tag or DB_TAG}"
    if image:
        host, path, _ = _split_repo(image, "Scanner image repository", False)
        image = f"{host}/{path}"
    return {"dbRepository": db, "scannerRepository": image, "insecure": bool(raw.get("insecure"))}


def _load() -> dict[str, dict]:
    global _settings
    if _settings is None:
        raw: dict = {}
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict) or not isinstance(raw.get("engines", {}), dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as e:
            keep_unreadable(SETTINGS_FILE, e)
            raw = {}
        _settings = {}
        for engine_id, s in (raw.get("engines") or {}).items():
            try:
                _settings[str(engine_id)] = _clean(s if isinstance(s, dict) else {})
            except SettingsError as e:
                log.error("ignoring the scanner source of engine %s in %s: %s", engine_id, SETTINGS_FILE, e)
    return _settings


def settings(engine_id: str) -> dict:
    """The engine's scanner source settings (the defaults when it has none of its own)."""
    return _load().get(engine_id) or dict(_DEFAULTS)


def save_settings(engine_id: str, raw: dict) -> dict:
    """Check, store and use the engine's new settings (the defaults: forgotten). Raises SettingsError."""
    clean = _clean(raw)
    stored = dict(_load())
    if clean == _DEFAULTS:
        stored.pop(engine_id, None)
    else:
        stored[engine_id] = clean
    write_json(SETTINGS_FILE, {"engines": stored})
    _settings.clear()
    _settings.update(stored)
    return dict(clean)


def forget_engine(engine_id: str) -> None:
    """An engine removed from Pierside: its settings go too."""
    if engine_id in _load():
        save_settings(engine_id, {})


def scanner_repo(engine_id: str) -> str:
    return settings(engine_id)["scannerRepository"] or SCANNER_REPO


def scanner_image(engine_id: str) -> str:
    """What runs on the engine: the pinned digest, from its configured repository."""
    return f"{scanner_repo(engine_id)}@{SCANNER_DIGEST}"


def db_source_name(engine_id: str) -> str:
    """Where the engine's database comes from, for messages."""
    db = settings(engine_id)["dbRepository"]
    return db.split("/", 1)[0] if db else "mirror.gcr.io / ghcr.io"


def _db_args(engine_id: str) -> list[str]:
    s = settings(engine_id)
    return [*(["--db-repository", s["dbRepository"]] if s["dbRepository"] else []), *(["--insecure"] if s["insecure"] else [])]


# ---- engine facts ------------------------------------------------------------------------------------


async def api_version(docker: aiodocker.Docker) -> tuple[int, int]:
    v = await bounded(docker.version(), API_S, "to answer")
    try:
        major, minor = (int(x) for x in str(v.get("ApiVersion", "0.0")).split(".")[:2])
        return major, minor
    except ValueError:
        return 0, 0


async def supports_image_mount(docker: aiodocker.Docker) -> bool:
    return await api_version(docker) >= IMAGE_MOUNT_API


# ---- scanner image and cache volume ------------------------------------------------------------------


async def scanner_present(docker: aiodocker.Docker, engine_id: str) -> bool:
    try:
        await bounded(docker._query_json(f"images/{quote(scanner_image(engine_id), safe='')}/json"), API_S, "to answer")
        return True
    except aiodocker.DockerError as e:
        if e.status == 404:
            return False
        raise


async def ensure_scanner(docker: aiodocker.Docker, engine_id: str) -> bool:
    """Pull the scanner by digest if it isn't there, and tag it (so the Images list names it). True if pulled."""
    if await scanner_present(docker, engine_id):
        return False
    repo, image = scanner_repo(engine_id), scanner_image(engine_id)
    try:
        await bounded(docker.images.pull(repo, tag=SCANNER_DIGEST), PULL_S, f"to download the scanner ({repo})")
    except aiodocker.DockerError as e:
        raise ScanError(f"Can't download the scanner {repo}:{SCANNER_TAG}: {_docker_message(e)}") from None
    if not await scanner_present(docker, engine_id):  # a failed pull can end without an error status
        raise ScanError(f"Can't download the scanner {repo}:{SCANNER_TAG} (does the engine reach {repo.split('/', 1)[0]}?)")
    try:
        await bounded(
            _call(docker, f"images/{quote(image, safe='')}/tag", params={"repo": repo, "tag": SCANNER_TAG}),
            API_S,
            "to tag the scanner",
        )
    except (aiodocker.DockerError, ScanError) as e:  # cosmetic: the digest is what runs
        log.debug("can't tag the scanner: %s", e)
    return True


async def ensure_volume(docker: aiodocker.Docker) -> bool:
    """Create the cache volume if it isn't there. True if it was created (so it holds no database)."""
    try:
        await bounded(docker._query_json(f"volumes/{CACHE_VOLUME}"), API_S, "to answer")
        return False
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise
        await bounded(
            docker._query_json("volumes/create", method="POST", data=json.dumps({"Name": CACHE_VOLUME, "Labels": {CACHE_LABEL: "true"}})),
            API_S,
            "to create the scanner's cache volume",
        )
        return True


# ---- one run -----------------------------------------------------------------------------------------


def demux(raw: bytes) -> tuple[bytes, bytes]:
    """A non-TTY container's log stream -> (stdout, stderr): 8-byte header per frame."""
    out, err = bytearray(), bytearray()
    i = 0
    while i + 8 <= len(raw):
        kind, size = raw[i], struct.unpack(">I", raw[i + 4 : i + 8])[0]
        chunk = raw[i + 8 : i + 8 + size]
        (err if kind == 2 else out).extend(chunk)
        i += 8 + size
    return bytes(out), bytes(err)


def _dir_tar(path: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(path.strip("/"))
        info.type, info.mode = tarfile.DIRTYPE, 0o755
        t.addfile(info)
    return buf.getvalue()


def file_tar(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _base(engine_id: str, cmd: list[str], *, network: bool, mounts: list[dict], read_only: bool) -> dict:
    host = {
        "Mounts": mounts,
        "CapDrop": ["ALL"],
        "CapAdd": ["DAC_READ_SEARCH"],  # read an image's files whatever their owner and mode
        "SecurityOpt": ["no-new-privileges"],
        "PidsLimit": 256,
        "ReadonlyRootfs": read_only,
    }
    if read_only:
        host["Tmpfs"] = {"/tmp": "size=1g"}  # Trivy's temporary files
    if not network:
        host["NetworkMode"] = "none"
    return {
        "Image": scanner_image(engine_id),
        "Cmd": cmd,
        "Labels": {HELPER_LABEL: SCAN_LABEL, OWNER_LABEL: install_id()},
        "NetworkDisabled": not network,
        "HostConfig": host,
    }


def _cache(read_only: bool) -> dict:
    return {"Type": "volume", "Source": CACHE_VOLUME, "Target": CACHE, "ReadOnly": read_only}


async def _remove(docker: aiodocker.Docker, cid: str) -> None:
    try:
        await asyncio.wait_for(_call(docker, f"containers/{cid}", "DELETE", {"force": "true", "v": "true"}), API_S)
    except (aiodocker.DockerError, TimeoutError, OSError) as e:
        if not isinstance(e, aiodocker.DockerError) or e.status not in (404, 409):
            log.warning("can't remove scanner container %s: %s", cid[:12], e)


async def run(
    docker: aiodocker.Docker,
    config: dict,
    timeout: float,
    what: str,
    uploads: list[tuple[str, bytes | AsyncIterator[bytes]]] = (),  # type: ignore[assignment]
) -> tuple[int, bytes, bytes]:
    """Create, give `uploads` (tar data, extracted at the path) through the archive API, start, wait,
    read the output, remove. (exit code, stdout, stderr). The container is removed also when cancelled."""
    # Named before it exists: cancelled while the engine creates it, it is removed by that name.
    name = f"pierside-scan-{secrets.token_hex(4)}"
    cid = None
    try:
        created = await bounded(
            docker._query_json("containers/create", method="POST", params={"name": name}, data=json.dumps(config)),
            API_S,
            "to create the scanner container",
        )
        cid = created["Id"]

        async def work() -> tuple[int, bytes, bytes]:
            for path, data in uploads:
                async with docker._query(
                    f"containers/{cid}/archive",
                    method="PUT",
                    params={"path": path},
                    data=data,
                    headers={"Content-Type": "application/x-tar"},
                    timeout=STREAM_TIMEOUT,
                ):
                    pass
            await _call(docker, f"containers/{cid}/start")
            async with docker._query(f"containers/{cid}/wait", method="POST", timeout=STREAM_TIMEOUT) as resp:
                code = int((await resp.json()).get("StatusCode", -1))
            async with docker._query(f"containers/{cid}/logs", params={"stdout": "1", "stderr": "1"}, timeout=STREAM_TIMEOUT) as resp:
                raw = await resp.read()
            out, err = demux(raw)
            return code, out, err

        return await bounded(work(), timeout, what)
    finally:
        await asyncio.shield(_remove(docker, cid or name))


def _trivy_error(err: bytes) -> str:
    """Trivy's FATAL line, without its log prefix; else the last line of stderr."""
    lines = [ln.strip() for ln in err.decode("utf-8", "replace").splitlines() if ln.strip()]
    for ln in lines:
        if "FATAL" in ln:
            msg = ln.split("FATAL", 1)[1].strip()
            return msg.removeprefix("Fatal error").strip() or ln
    return lines[-1] if lines else "no output"


# ---- database ----------------------------------------------------------------------------------------


def _ts(value) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


async def db_info(docker: aiodocker.Docker, engine_id: str) -> dict | None:
    """{updatedAt, downloadedAt} of the database in the cache volume (epoch seconds); None if there is none."""
    code, out, err = await run(
        docker,
        _base(engine_id, ["version", "--format", "json", "--cache-dir", CACHE], network=False, mounts=[_cache(True)], read_only=True),
        API_S * 2,
        "to read the scanner's database",
    )
    if code != 0:
        raise ScanError(f"Can't read the scanner's database: {_trivy_error(err)}")
    try:
        db = json.loads(out).get("VulnerabilityDB") or {}
    except ValueError:
        return None
    updated = _ts(db.get("UpdatedAt"))
    return {"updatedAt": updated, "downloadedAt": _ts(db.get("DownloadedAt"))} if updated else None


def db_fresh(info: dict | None, now: float | None = None) -> bool:
    return bool(info) and (now or time.time()) - info["updatedAt"] < DB_MAX_AGE_S


# Trivy skips the download until the database's own NextUpdate (a day after it was built). Forced: into a
# folder of its own, swapped in only when complete, so a failed download keeps the old database.
def _forced_update(args: list[str]) -> str:
    return f"""set -e
rm -rf {CACHE}/next
trivy image --download-db-only --quiet --cache-dir {CACHE}/next {" ".join(shlex.quote(a) for a in args)}
rm -rf {CACHE}/db
mv {CACHE}/next/db {CACHE}/db
rm -rf {CACHE}/next
"""


async def update_db(docker: aiodocker.Docker, engine_id: str, force: bool = False) -> None:
    """Download the vulnerability database into the cache volume (needs the engine to reach mirror.gcr.io /
    ghcr.io, or its configured repository). Without `force`, Trivy downloads only when its database is due;
    with it, always (the newest published one)."""
    args = _db_args(engine_id)
    config = _base(engine_id, ["image", "--download-db-only", "--cache-dir", CACHE, "--quiet", *args], network=True, mounts=[_cache(False)], read_only=True)
    if force:
        config["Entrypoint"] = ["sh", "-c"]
        config["Cmd"] = [_forced_update(args)]
    code, _out, err = await run(docker, config, DB_S, "to download the vulnerability database")
    if code != 0:
        raise ScanError(f"Can't download the vulnerability database: {_trivy_error(err)}")


# ---- the newest published database (without downloading it) ------------------------------------------

# Trivy's database is an OCI artifact (tag 2 = schema 2); its manifest (about 1 KB) names when it was built.
# Read by the backend itself, never on the engine: only when the Vulnerabilities tab asks, cached.
# In Trivy's own order (its default --db-repository): mirror.gcr.io first. It picks up a push to ghcr.io
# some minutes late (seen: half an hour), and asking ghcr.io first called a database "out" that a
# download right then didn't get, because the download came from the mirror.
DB_ARTIFACTS = ("https://mirror.gcr.io/v2/aquasec/trivy-db/manifests/2", "https://ghcr.io/v2/aquasecurity/trivy-db/manifests/2")
PUBLISHED_TTL_S = 1800
NEWER_SLACK_S = 1800  # the artifact is pushed some minutes after the database inside it was built
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
# (first manifest URL, TLS checked) -> (monotonic time of the check, wall clock of it, the newest's build time)
_published: dict[tuple[str, bool], tuple[float, float, float]] = {}


def _http_allowed(host: str) -> bool:
    """Where Trivy's registry library (go-containerregistry) falls back to plain http by itself, without
    --insecure: localhost, loopback and private addresses (verified with Trivy 0.77.0 on 172.17.0.1)."""
    name = host[1:].split("]", 1)[0] if host.startswith("[") else host.split(":", 1)[0]
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_private
    except ValueError:
        return False


def db_manifest_urls(engine_id: str) -> tuple[str, ...]:
    """Where to read the newest database's manifest: the engine's configured repository (plain http too
    where Trivy would use it: TLS not checked, or a local / private address), else Trivy's defaults in
    Trivy's order."""
    s = settings(engine_id)
    if not s["dbRepository"]:
        return DB_ARTIFACTS
    host, path, tag = _split_repo(s["dbRepository"], "Database repository", True)
    url = f"{host}/v2/{path}/manifests/{tag or DB_TAG}"
    return (f"https://{url}", f"http://{url}") if s["insecure"] or _http_allowed(host) else (f"https://{url}",)


async def _manifest(http: aiohttp.ClientSession, url: str) -> dict:
    headers = {"Accept": _MANIFEST, "User-Agent": "Pierside"}
    async with http.get(url, headers=headers) as resp:
        if resp.status == 401:  # anonymous pull token, as the registry's challenge says
            challenge = dict(re.findall(r'(\w+)="([^"]*)"', resp.headers.get("WWW-Authenticate", "")))
            if not challenge.get("realm"):
                resp.raise_for_status()
            params = {k: challenge[k] for k in ("service", "scope") if k in challenge}
            async with http.get(challenge["realm"], params=params, headers={"User-Agent": "Pierside"}) as t:
                t.raise_for_status()
                token = (await t.json()).get("token")
            async with http.get(url, headers={**headers, "Authorization": f"Bearer {token}"}) as again:
                again.raise_for_status()
                return await again.json(content_type=None)
        resp.raise_for_status()
        return await resp.json(content_type=None)


async def published_db(engine_id: str) -> tuple[float, float] | None:
    """(when the newest database at the engine's source was built, when that was checked), epoch seconds;
    None if no registry answers. Kept PUBLISHED_TTL_S per source, so engines sharing one ask once."""
    urls = db_manifest_urls(engine_id)
    insecure = settings(engine_id)["insecure"]
    key = (urls[0], not insecure)
    cached = _published.get(key)
    if cached and time.monotonic() - cached[0] < PUBLISHED_TTL_S:
        return cached[2], cached[1]
    connector = aiohttp.TCPConnector(ssl=False) if insecure else None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), connector=connector) as http:
        for url in urls:
            try:
                created = _ts(((await _manifest(http, url)).get("annotations") or {}).get("org.opencontainers.image.created"))
            except (aiohttp.ClientError, TimeoutError, ValueError) as e:
                log.debug("can't read %s: %s", url, e)
                continue
            if created:
                _published[key] = (time.monotonic(), time.time(), created)
                return created, _published[key][1]
    return None


def newer_published(local: dict | None, published: float | None) -> bool:
    """A database clearly newer than the engine's is out (or the engine has none)."""
    if published is None:
        return False
    return local is None or published > local["updatedAt"] + NEWER_SLACK_S


# ---- scan --------------------------------------------------------------------------------------------

# Trivy identifies Java archives through its Java DB; without it, one JAR anywhere in the image fails
# the whole scan ("--skip-java-db-update cannot be specified on the first run", verified on 0.77.0), so
# they are skipped (verified for both the image mount and the docker save path).
JAVA_ARCHIVES = ("jar", "war", "ear", "par", "jpi", "hpi")

_COMMON = [
    "--cache-dir", CACHE,
    "--cache-backend", "memory",
    "--skip-db-update",
    "--skip-java-db-update",  # the Java DB is a second, large download: Java archives are skipped below
    *(a for ext in JAVA_ARCHIVES for a in ("--skip-files", f"**/*.{ext}")),
    "--offline-scan",
    "--scanners", "vuln",
    "--list-all-pkgs",
    "--format", "json",
    "--quiet",
    "--timeout", f"{SCAN_S // 60 - 1}m",
]  # fmt: skip


async def scan(docker: aiodocker.Docker, engine_id: str, image_id: str, image_mount: bool) -> bytes:
    """Trivy's JSON report for the image (by id) on this engine."""
    if image_mount:
        config = _base(
            engine_id,
            ["rootfs", "/img", *_COMMON],
            network=False,
            mounts=[_cache(True), {"Type": "image", "Source": image_id, "Target": "/img", "ReadOnly": True}],
            read_only=True,
        )
        uploads: list = []
    else:
        # `docker save` is a tar (OCI layout on current engines, also Docker's manifest.json): unpacked
        # into the container's own filesystem by the archive API, which needs it writable.
        config = _base(engine_id, ["image", "--input", "/scratch/img", *_COMMON], network=False, mounts=[_cache(True)], read_only=False)

        async def saved() -> AsyncIterator[bytes]:
            async with docker._query(f"images/{quote(image_id, safe='')}/get", timeout=STREAM_TIMEOUT) as resp:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    yield chunk

        uploads = [("/", _dir_tar("scratch/img")), ("/scratch/img", saved())]
    code, out, err = await run(docker, config, SCAN_S, "to scan the image", uploads)
    if code != 0 or not out.strip():
        raise ScanError(f"The scan failed: {_trivy_error(err)}")
    return out


async def convert(docker: aiodocker.Docker, engine_id: str, report: bytes, fmt: str) -> bytes:
    """An SBOM (CycloneDX or SPDX JSON) from a stored report, in a container with no network."""
    if fmt not in SBOM_FORMATS:
        raise ScanError("Unknown SBOM format")
    config = _base(engine_id, ["convert", "--quiet", "--format", fmt, "/tmp/report.json"], network=False, mounts=[], read_only=False)
    code, out, err = await run(docker, config, CONVERT_S, "to write the SBOM", [("/tmp", file_tar("report.json", report))])
    if code != 0 or not out.strip():
        raise ScanError(f"Can't write the SBOM: {_trivy_error(err)}")
    return out


def name_report(report: bytes, name: str) -> bytes:
    """The report with the image's name instead of the mount's ("localhost"), for the SBOM's subject."""
    d = json.loads(report)
    d["ArtifactName"] = name
    d["ArtifactType"] = "container_image"
    return json.dumps(d).encode()


# ---- report -> stored result --------------------------------------------------------------------------

_RANK = {s: i for i, s in enumerate(SEVERITIES)}


def parse_report(report: bytes | dict) -> dict:
    """Trivy's JSON report -> {counts, fixable, packages, os, eosl, trivyVersion, vulns[]} (vulns sorted
    by severity, then id; one row per finding, as Trivy counts them)."""
    d = json.loads(report) if isinstance(report, (bytes, str)) else report
    meta_os = (d.get("Metadata") or {}).get("OS") or {}
    os_name = " ".join(x for x in (meta_os.get("Family"), meta_os.get("Name")) if x) or None
    counts = dict.fromkeys(SEVERITIES, 0)
    vulns: list[dict] = []
    packages = 0
    for r in d.get("Results") or []:
        packages += len(r.get("Packages") or [])
        # The OS target is "<artifact name> (<os>)", the artifact being the mount: name it by its OS.
        target = f"{os_name or 'OS'} packages" if r.get("Class") == "os-pkgs" else (r.get("Target") or "")
        for v in r.get("Vulnerabilities") or []:
            sev = str(v.get("Severity") or "UNKNOWN").lower()
            if sev not in counts:
                sev = "unknown"
            counts[sev] += 1
            vulns.append(
                {
                    "id": v.get("VulnerabilityID") or "",
                    "severity": sev,
                    "pkg": v.get("PkgName") or "",
                    "installed": v.get("InstalledVersion") or "",
                    "fixed": v.get("FixedVersion") or None,
                    "status": v.get("Status") or None,
                    "title": (v.get("Title") or (v.get("Description") or "")[:200]) or None,
                    "url": v.get("PrimaryURL") or None,
                    "target": target,
                    "type": r.get("Type") or None,
                }
            )
    vulns.sort(key=lambda v: (_RANK[v["severity"]], v["id"], v["pkg"]))
    return {
        "counts": counts,
        "fixable": sum(1 for v in vulns if v["fixed"]),
        "packages": packages,
        "os": os_name,
        "eosl": bool(meta_os.get("EOSL")),
        "trivyVersion": (d.get("Trivy") or {}).get("Version"),
        "vulns": vulns,
    }


# ---- leftovers ---------------------------------------------------------------------------------------


async def sweep(docker: aiodocker.Docker) -> None:
    """Remove scanner containers this install left behind (a backend stopped mid-scan), and unlabelled old ones."""
    try:
        found = await bounded(
            docker._query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [f"{HELPER_LABEL}={SCAN_LABEL}"]})}),
            API_S,
            "to list containers",
        )
    except Exception as e:  # never hold anything up for this
        log.debug("can't sweep scanner containers: %s", e)
        return
    for c in found:
        if (c.get("Labels") or {}).get(OWNER_LABEL) in (None, install_id()):
            await _remove(docker, c["Id"])
