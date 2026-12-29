"""Vulnerability scans of images with Trivy, in short-lived containers on the image's own engine.

No Docker socket is ever given to the scanner. Two kinds of runs, with different rights:

- **Database update**: network, the cache volume writable, no image. Downloads Trivy's vulnerability
  database into the volume `pierside-scan-cache` (one per engine, about 2 GB unpacked).
- **Scan**: no network, the cache volume read-only, the image read-only. Engines with API >= 1.48
  (Docker Engine 28) mount the image itself (`Mounts: Type=image`) and Trivy scans it as a root
  filesystem; older ones get `docker save` unpacked into the container (an OCI layout) through the
  archive API, and Trivy reads that. Verified: both give the same findings as `trivy image`.

Java archives need Trivy's second database, the Java DB (an index of Maven Central): without it one JAR
fails the whole scan, so they are skipped unless the user switched Java on for the engine (`java` in the
settings). Measured 2026-12-07 with Trivy 0.77.0: a 1.01 GB download, `java-db/trivy-java.db` 1.6 GB
unpacked; the download stages about 1.9 GB in TMPDIR, so an update peaks near 3.4 GB on top of the old
copy (TMPDIR is put on the volume: the scanner's /tmp tmpfs is 1 GB); Trivy skips it until its NextUpdate
(3 days after the build), so a refresh goes into a folder of its own and is swapped in. A scan with it
takes seconds more (Jenkins: 5 s instead of 1, also within 128 MB). A missing Java DB fails the scan
("Unable to initialize the Java DB"), so such a scan is repeated without Java; a truncated one scans.
Every scan also counts the image's Java archives (shown when they weren't checked).

So the container that sees an image's content can never reach the network. Every run is created,
given its input, started, waited for, read (stdout = JSON) and removed by the caller; leftovers carry
`com.pierside.helper=scan` (not `true`: an engine switch's remove_all_helpers must not kill a scan
running on its own connection) and are removed by `sweep`.

Every function takes the engine's client: the UI's jobs open their own (scanjobs), the AI's tools pass
their call's.
"""

import asyncio
import base64
import io
import json
import logging
import os
import re
import secrets
import shlex
import struct
import sys
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable
from datetime import datetime
from typing import NamedTuple, TypeVar
from urllib.parse import quote, urlsplit

import aiodocker
import aiohttp

from app.services import credentials, hostenv, registry, scanreport
from app.services.docker_client import STREAM_TIMEOUT
from app.services.engines import DATA_DIR, LOCAL_ID
from app.services.helper import HELPER_LABEL, OWNER_LABEL, install_id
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
JAVA_DB_MAX_AGE_S = 7 * 24 * 3600  # the Java DB (1 GB to download): weekly
JAVA_DB_FORCED_AGE_S = 24 * 3600  # Update database refreshes it only when older (it is built once a day)

API_S = 30  # one Docker API call
PULL_S = 600  # the scanner image (about 90 MB to download)
DB_S = 600  # the database download
JAVA_DB_S = 1800  # the Java DB download (about 1 GB; 90 s on a fast line, much longer on a small server's)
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
# {dbRepository, scannerRepository, insecure, java, javaDbRepository}}}; an engine not in it uses Trivy's
# defaults and ghcr.io, without Java. The scanner image is always the pinned digest, from whichever
# repository; the engine pulls it, so the engine itself must trust that registry. `insecure` is for what
# Pierside and Trivy fetch themselves: the database downloads (Trivy --insecure) and the check for a newer
# one. `java`: also check Java archives, with Trivy's Java DB in the cache volume (see "Java" below).
# Every function that runs the scanner or reads the database therefore takes the engine's id.
SETTINGS_FILE = os.path.join(DATA_DIR, "scanner.json")
DB_TAG = "2"  # the database's schema version, Trivy's own default tag
JAVA_DB_TAG = "1"  # the Java DB's schema version, Trivy's own default tag
_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")
_PATH_PART = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_TAG = re.compile(r"^\w[\w.-]{0,127}$")
_DEFAULTS = {"dbRepository": None, "scannerRepository": None, "insecure": False, "java": False, "javaDbRepository": None}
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
    java_db = str(raw.get("javaDbRepository") or "").strip() or None
    if db:
        host, path, tag = _split_repo(db, "Database repository", True)
        db = f"{host}/{path}:{tag or DB_TAG}"
    if image:
        host, path, _ = _split_repo(image, "Scanner image repository", False)
        image = f"{host}/{path}"
    if java_db:
        host, path, tag = _split_repo(java_db, "Java database repository", True)
        java_db = f"{host}/{path}:{tag or JAVA_DB_TAG}"
    return {
        "dbRepository": db,
        "scannerRepository": image,
        "insecure": bool(raw.get("insecure")),
        "java": bool(raw.get("java")),
        "javaDbRepository": java_db,
    }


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


def java_db_source_name(engine_id: str) -> str:
    db = settings(engine_id)["javaDbRepository"]
    return db.split("/", 1)[0] if db else "mirror.gcr.io / ghcr.io"


def java_on(engine_id: str) -> bool:
    """The user asked for Java archives to be checked on this engine."""
    return settings(engine_id)["java"]


def _db_args(engine_id: str) -> list[str]:
    s = settings(engine_id)
    return [*(["--db-repository", s["dbRepository"]] if s["dbRepository"] else []), *(["--insecure"] if s["insecure"] else [])]


def _java_db_args(engine_id: str) -> list[str]:
    s = settings(engine_id)
    return [*(["--java-db-repository", s["javaDbRepository"]] if s["javaDbRepository"] else []), *(["--insecure"] if s["insecure"] else [])]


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


_arch: dict[str, tuple[float, str]] = {}  # engine id -> (asked at, architecture)
ARCH_TTL_S = 600  # an engine's address can be changed to another server


async def engine_arch(docker: aiodocker.Docker, engine_id: str) -> str:
    """The engine's architecture (amd64, arm64, …): what its images' results are kept under."""
    known = _arch.get(engine_id)
    if known and time.monotonic() - known[0] < ARCH_TTL_S:
        return known[1]
    v = await bounded(docker.version(), API_S, "to answer")
    arch = hostenv.arch_name({"Architecture": v.get("Arch")})
    _arch[engine_id] = (time.monotonic(), arch)
    if engine_id == LOCAL_ID:
        hostenv.set_local_arch(arch)
    return arch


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
    from app.ws.pull import PullError, pull_with_progress  # late: ws.pull imports the routers

    repo, image = scanner_repo(engine_id), scanner_image(engine_id)

    async def ignore(_msg: dict) -> None:
        return None

    try:
        # With the engine's docker login when the scanner repository wants one (services/credentials.py).
        await bounded(pull_with_progress(image, ignore, docker=docker, engine_id=engine_id), PULL_S, f"to download the scanner ({repo})")
    except PullError as e:
        raise ScanError(f"Can't download the scanner {repo}:{SCANNER_TAG}: {e}") from None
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


def file_tar(name: str, data: bytes, mode: int = 0o644) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = len(data), mode, int(time.time())
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


SCAN_MEMORY = 3 * 1024**3  # what an image lists is its own choice: without a limit it could use up the engine's
MAX_OUTPUT = 64 * 1024 * 1024  # of a report: a big image's has a few MB
SMALL_REPORT = 1024 * 1024
PARSE_S = 120


def _base(engine_id: str, cmd: list[str], *, network: bool, mounts: list[dict], read_only: bool) -> dict:
    host = {
        "Mounts": mounts,
        "CapDrop": ["ALL"],
        "CapAdd": ["DAC_READ_SEARCH"],  # read an image's files whatever their owner and mode
        "SecurityOpt": ["no-new-privileges"],
        "PidsLimit": 256,
        "Memory": SCAN_MEMORY,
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
            from app.services import scanjobs  # late: it imports this module

            scanjobs.sweep_again()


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
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    raw += chunk
                    if len(raw) > MAX_OUTPUT:
                        resp.close()
                        raise ScanError(f"The scanner wrote more than {MAX_OUTPUT // (1024 * 1024)} MB, so Pierside stopped reading. The image may list an unusual number of packages.")
            if code == 137:
                raise ScanError(f"The scanner was stopped, probably because it needed more than {SCAN_MEMORY // 1024**3} GB of memory")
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


def _dates(block) -> dict | None:
    block = block if isinstance(block, dict) else {}
    updated = _ts(block.get("UpdatedAt"))
    return {"updatedAt": updated, "downloadedAt": _ts(block.get("DownloadedAt"))} if updated else None


def parse_version(out: bytes) -> dict | None:
    """`trivy version --format json` -> {updatedAt, downloadedAt, java: {updatedAt, downloadedAt} | None}
    (epoch seconds), None without a vulnerability database."""
    try:
        d = json.loads(out)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    info = _dates(d.get("VulnerabilityDB"))
    return {**info, "java": _dates(d.get("JavaDB"))} if info else None


async def db_info(docker: aiodocker.Docker, engine_id: str) -> dict | None:
    """{updatedAt, downloadedAt, java} of the databases in the cache volume (epoch seconds; `java` the Java
    DB's, or None); None if there is no vulnerability database."""
    code, out, err = await run(
        docker,
        _base(engine_id, ["version", "--format", "json", "--cache-dir", CACHE], network=False, mounts=[_cache(True)], read_only=True),
        API_S * 2,
        "to read the scanner's database",
    )
    if code != 0:
        raise ScanError(f"Can't read the scanner's database: {_trivy_error(err)}")
    return parse_version(out)


def db_fresh(info: dict | None, now: float | None = None) -> bool:
    return bool(info) and (now or time.time()) - info["updatedAt"] < DB_MAX_AGE_S


def java_db_age(info: dict | None, now: float | None = None) -> float | None:
    """Seconds since the engine's Java DB was built; None when it has none."""
    java = (info or {}).get("java")
    return (now or time.time()) - java["updatedAt"] if java else None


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


AUTH_DIR = "/pierside-auth"  # an anonymous volume of the run's own, removed with it
LOGIN_WAIT_S = 20


def docker_config(server: str, cred: registry.Credential) -> bytes:
    """A config.json holding one login, as Trivy's registry library reads it (DOCKER_CONFIG)."""
    entry = {"identitytoken": cred.secret} if cred.kind == "identitytoken" else {
        "auth": base64.b64encode(f"{cred.username}:{cred.secret}".encode()).decode()}
    return json.dumps({"auths": {credentials.helper_key(server): entry}}).encode()


def _repo_server(repo: str | None) -> str | None:
    """The registry of a configured repository ("host[:port]/path[:tag]"), or None (Trivy's defaults)."""
    if not repo:
        return None
    host = repo.split("/", 1)[0]
    return host if "/" in repo and credentials.valid_server(host) else None


async def _run_with_login(docker: aiodocker.Docker, engine_id: str, repo: str | None, config: dict, timeout: float, what: str) -> tuple[int, bytes, bytes]:
    """`run` a database download; when its configured repository wants a login, once more with the
    engine's (services/credentials.py). The login goes in as a config.json on an anonymous volume of the
    run's own (the archive API doesn't reach a tmpfs, the root is read-only), never in Env, which
    `docker inspect` shows; the volume goes with the container."""
    server = _repo_server(repo)
    cred = credentials.cached(engine_id, server) if server else None
    for attempt in range(2):
        conf = json.loads(json.dumps(config))
        uploads = []
        if cred is not None and server:
            conf["HostConfig"]["Mounts"] = [*conf["HostConfig"]["Mounts"], {"Type": "volume", "Target": AUTH_DIR}]
            conf["Env"] = [*(conf.get("Env") or []), f"DOCKER_CONFIG={AUTH_DIR}"]
            uploads = [(AUTH_DIR, file_tar("config.json", docker_config(server, cred), 0o600))]
        code, out, err = await run(docker, conf, timeout, what, uploads)
        if code == 0 or not server or attempt or not credentials.AUTH_ERROR.search(_trivy_error(err)):
            if code != 0 and cred is not None and server and credentials.AUTH_ERROR.search(_trivy_error(err)):
                credentials.refused(engine_id, server, cred)
            return code, out, err
        if cred is not None:
            credentials.refused(engine_id, server, cred)
        cred = await credentials.get(engine_id, server, wait=LOGIN_WAIT_S)
        if cred is None:
            return code, out, err
    return code, out, err


async def update_db(docker: aiodocker.Docker, engine_id: str, force: bool = False) -> None:
    """Download the vulnerability database into the cache volume (needs the engine to reach mirror.gcr.io /
    ghcr.io, or its configured repository). Without `force`, Trivy downloads only when its database is due;
    with it, always (the newest published one)."""
    args = _db_args(engine_id)
    config = _base(engine_id, ["image", "--download-db-only", "--cache-dir", CACHE, "--quiet", *args], network=True, mounts=[_cache(False)], read_only=True)
    if force:
        config["Entrypoint"] = ["sh", "-c"]
        config["Cmd"] = [_forced_update(args)]
    code, _out, err = await _run_with_login(docker, engine_id, settings(engine_id)["dbRepository"], config, DB_S, "to download the vulnerability database")
    if code != 0:
        raise ScanError(f"Can't download the vulnerability database: {_trivy_error(err)}")


# The Java DB: always into a folder of its own, swapped in only when complete (Trivy itself skips it until
# its NextUpdate, 3 days after the build). Trivy stages the download in TMPDIR (about 1.9 GB, more than the
# scanner's /tmp tmpfs), so that goes on the volume too; leftovers of a cancelled run go at the next one.
JAVA_NEXT = f"{CACHE}/next-java"
JAVA_TMP = f"{CACHE}/tmp-java"


def _java_update(args: list[str]) -> str:
    return f"""set -e
rm -rf {JAVA_NEXT} {JAVA_TMP}
mkdir -p {JAVA_TMP}
TMPDIR={JAVA_TMP} trivy image --download-java-db-only --quiet --cache-dir {JAVA_NEXT} {" ".join(shlex.quote(a) for a in args)}
test -s {JAVA_NEXT}/java-db/trivy-java.db
rm -rf {CACHE}/java-db
mv {JAVA_NEXT}/java-db {CACHE}/java-db
rm -rf {JAVA_NEXT} {JAVA_TMP}
"""


async def update_java_db(docker: aiodocker.Docker, engine_id: str) -> None:
    """Download the newest Java DB into the cache volume (about 1 GB; the engine must reach mirror.gcr.io /
    ghcr.io, or its configured repository). A failed download keeps the old one."""
    config = _base(engine_id, [_java_update(_java_db_args(engine_id))], network=True, mounts=[_cache(False)], read_only=True)
    config["Entrypoint"] = ["sh", "-c"]
    code, _out, err = await _run_with_login(docker, engine_id, settings(engine_id)["javaDbRepository"], config, JAVA_DB_S, "to download the Java database")
    if code != 0:
        raise ScanError(f"Can't download the Java database: {_trivy_error(err)}")


async def remove_java_db(docker: aiodocker.Docker, engine_id: str) -> None:
    """Delete the Java DB (and a cancelled download's leftovers) from the cache volume."""
    config = _base(engine_id, [f"rm -rf {CACHE}/java-db {JAVA_NEXT} {JAVA_TMP}"], network=False, mounts=[_cache(False)], read_only=True)
    config["Entrypoint"] = ["sh", "-c"]
    code, _out, err = await run(docker, config, API_S * 4, "to remove the Java database")
    if code != 0:
        raise ScanError(f"Can't remove the Java database: {_trivy_error(err)}")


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
    return registry.http_allowed(host)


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


async def _manifest(http: aiohttp.ClientSession, url: str, engine_id: str | None = None) -> dict:
    """A database artifact's manifest; from a configured repository with the engine's login when it
    wants one (only a login already read: this check never waits for one)."""
    host = urlsplit(url).netloc
    if engine_id is None or not settings(engine_id)["dbRepository"] or not credentials.valid_server(host):
        return await registry.get_manifest(http, url, _MANIFEST)
    return await credentials.with_login(engine_id, host, lambda cred: registry.get_manifest(http, url, _MANIFEST, cred), wait=0)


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
                created = _ts(((await _manifest(http, url, engine_id)).get("annotations") or {}).get("org.opencontainers.image.created"))
            except (aiohttp.ClientError, TimeoutError, ValueError, registry.RegistryError) as e:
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
# they are skipped unless the scan is given the Java DB (verified for both the image mount and the
# docker save path).
JAVA_ARCHIVES = ("jar", "war", "ear", "par", "jpi", "hpi")

_COMMON = [
    "--cache-dir", CACHE,
    "--cache-backend", "memory",
    "--skip-db-update",
    "--skip-java-db-update",  # never downloads during a scan (no network): the Java DB is there or not
    "--offline-scan",
    "--scanners", "vuln",
    "--list-all-pkgs",
    "--format", "json",
    "--quiet",
    "--timeout", f"{SCAN_S // 60 - 1}m",
]  # fmt: skip
_SKIP_JAVA = [a for ext in JAVA_ARCHIVES for a in ("--skip-files", f"**/*.{ext}")]
JAVA_SAMPLE = 5  # paths of Java archives kept with a result


class JavaDbError(ScanError):
    """The scan failed on the Java DB (missing or unreadable): it can be repeated without Java."""


class ScanOutput(NamedTuple):
    report: bytes
    java_archives: int | None  # Java archive files in the image; None when they couldn't be counted
    java_sample: list[str]  # the first few of their paths


# Before Trivy, the same container counts the image's Java archive files, so a result can say whether
# skipping them mattered. Its lines go to stderr (stdout is Trivy's report), each starting with a token
# made for this run ($M, in the environment): file names come from the image, so they can't forge one.
_FIND_EXPR = " -o ".join(f"-iname '*.{ext}'" for ext in JAVA_ARCHIVES)
_EXT_RE = "|".join(JAVA_ARCHIVES)

# The mounted image: one walk, names NUL-separated, a newline inside a name made "?" so one line is one file.
_COUNT_MOUNTED = rf"""find /img -xdev -type f \( {_FIND_EXPR} \) -print0 2>/dev/null | tr '\n\000' '?\n' > /tmp/.pierside-jars
echo "$M:jars $(wc -l < /tmp/.pierside-jars)" >&2
head -n {JAVA_SAMPLE} /tmp/.pierside-jars | sed "s|^/img|$M:jar |" >&2
rm -f /tmp/.pierside-jars
"""

# `docker save` (engines before Docker 28): the layers' listings, OCI blobs or older layer.tar files.
# Approximate: a whiteout removes its path whatever the layers' order, and zstd layers aren't read.
_COUNT_SAVED = rf"""find /scratch/img -type f \( -path '*/blobs/sha256/*' -o -name layer.tar \) 2>/dev/null | while read -r b; do
  tar -tzf "$b" 2>/dev/null || tar -tf "$b" 2>/dev/null
done | awk -v m="$M" '
{{ p = $0; sub(/^\.\//, "", p) }}
p ~ /(^|\/)\.wh\./ {{ sub(/\.wh\./, "", p); gone[p] = 1; next }}
tolower(p) ~ /\.({_EXT_RE})$/ {{ have[p] = 1 }}
END {{ c = 0; for (k in have) if (!(k in gone)) {{ c++; if (c <= {JAVA_SAMPLE}) print m ":jar /" k }}; print m ":jars " c }}' >&2
"""


def _with_count(count: str, trivy: list[str]) -> str:
    return f"{count}exec trivy {' '.join(shlex.quote(a) for a in trivy)}\n"


def split_markers(err: bytes, token: str) -> tuple[int | None, list[str], bytes]:
    """stderr -> (Java archives counted or None, their sample paths, the rest of stderr)."""
    count, sample, rest = None, [], []
    for line in err.decode("utf-8", "replace").splitlines():
        if not line.startswith(token + ":"):
            rest.append(line)
            continue
        kind, _, value = line[len(token) + 1 :].partition(" ")
        if kind == "jars" and value.strip().isdigit():
            count = int(value.strip())
        elif kind == "jar" and value and len(sample) < JAVA_SAMPLE:
            sample.append(value)
    return count, sample, "\n".join(rest).encode()


async def scan(docker: aiodocker.Docker, engine_id: str, image_id: str, image_mount: bool, java: bool = False) -> ScanOutput:
    """Trivy's JSON report for the image (by id) on this engine, and how many Java archives it has. With
    `java`, they are scanned with the cache volume's Java DB; JavaDbError when that DB can't be used."""
    flags = [*_COMMON, *([] if java else _SKIP_JAVA)]
    if image_mount:
        config = _base(
            engine_id,
            [_with_count(_COUNT_MOUNTED, ["rootfs", "/img", *flags])],
            network=False,
            mounts=[_cache(True), {"Type": "image", "Source": image_id, "Target": "/img", "ReadOnly": True}],
            read_only=True,
        )
        uploads: list = []
    else:
        # `docker save` is a tar (OCI layout on current engines, also Docker's manifest.json): unpacked
        # into the container's own filesystem by the archive API, which needs it writable.
        config = _base(engine_id, [_with_count(_COUNT_SAVED, ["image", "--input", "/scratch/img", *flags])], network=False, mounts=[_cache(True)], read_only=False)

        async def saved() -> AsyncIterator[bytes]:
            async with docker._query(f"images/{quote(image_id, safe='')}/get", timeout=STREAM_TIMEOUT) as resp:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    yield chunk

        uploads = [("/", _dir_tar("scratch/img")), ("/scratch/img", saved())]
    token = secrets.token_hex(12)
    config["Entrypoint"] = ["sh", "-c"]
    config["Env"] = [f"M={token}"]
    code, out, err = await run(docker, config, SCAN_S, "to scan the image", uploads)
    count, sample, err = split_markers(err, token)
    if code != 0 or not out.strip():
        message = _trivy_error(err)
        if java and "Java DB" in message:
            raise JavaDbError(f"The scan failed: {message}")
        raise ScanError(f"The scan failed: {message}")
    return ScanOutput(out, count, sample)


async def convert(docker: aiodocker.Docker, engine_id: str, report: bytes, fmt: str) -> bytes:
    """An SBOM (CycloneDX or SPDX JSON) from a stored report, in a container with no network."""
    if fmt not in SBOM_FORMATS:
        raise ScanError("Unknown SBOM format")
    config = _base(engine_id, ["convert", "--quiet", "--format", fmt, "/tmp/report.json"], network=False, mounts=[], read_only=False)
    code, out, err = await run(docker, config, CONVERT_S, "to write the SBOM", [("/tmp", file_tar("report.json", report))])
    if code != 0 or not out.strip():
        raise ScanError(f"Can't write the SBOM: {_trivy_error(err)}")
    return out


async def read_report(report: bytes, name: str) -> tuple[dict, bytes]:
    """(parse_report, name_report) of a scan. What is in it is the image's choice, and reading a big one
    takes seconds and several times its size in memory: that happens in a process of its own, so the
    backend goes on, and ends alone if it needs too much."""
    if len(report) < SMALL_REPORT:
        return scanreport.parse_report(report), scanreport.name_report(report, name)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.services.scanreport", name, cwd=root,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(report), PARSE_S)
    except TimeoutError:
        raise ScanError("The scan's report is too large to read") from None
    finally:
        if proc.returncode is None:
            proc.kill()
    parsed, sep, named = out.partition(b"\n")
    if proc.returncode != 0 or not sep:
        log.warning("reading a scan report of %d MB failed (%s): %s", len(report) // 1024 // 1024, proc.returncode, err[-300:].decode("utf-8", "replace"))
        raise ScanError("The scan's report is too large to read, or damaged")
    return await asyncio.to_thread(json.loads, parsed), named


# ---- leftovers ---------------------------------------------------------------------------------------


async def stale(docker: aiodocker.Docker) -> list[str]:
    """The ids of scanner containers of this install (and unlabelled old ones)."""
    found = await bounded(
        docker._query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [f"{HELPER_LABEL}={SCAN_LABEL}"]})}),
        API_S,
        "to list containers",
    )
    return [c["Id"] for c in found if (c.get("Labels") or {}).get(OWNER_LABEL) in (None, install_id())]


async def sweep(docker: aiodocker.Docker, only: list[str] | None = None) -> None:
    """Remove scanner containers this install left behind (a backend stopped mid-scan), and unlabelled old ones.
    `only`: just these (found by `stale` at startup), so a scan started since goes on."""
    if only is None:
        try:
            only = await stale(docker)
        except Exception as e:  # never hold anything up for this
            log.debug("can't sweep scanner containers: %s", e)
            return
    for cid in only:
        await _remove(docker, cid)
