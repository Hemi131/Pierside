"""Stored vulnerability scan results, in /data/scans, keyed by image id and architecture.

An image id stands for the image's content, so results are shared across engines. But with the containerd
image store it is the digest of the whole multi-platform index, the same on an amd64 and an arm64 engine,
which run different contents: so a result counts only for engines of the architecture it was made on. Two
files each: `<hex>-<arch>.json.gz` (the compact result the UI and the AI read) and
`<hex>-<arch>.report.json.gz` (Trivy's whole report, for SBOM downloads). Those without an architecture are
from before results had one; they count for the local engine's. `index.json` holds the summaries the lists show.
"""

import gzip
import json
import logging
import os
import re
import threading
import time

from app.services import hostenv, store
from app.services.engines import DATA_DIR

log = logging.getLogger("pierside.scanstore")

SCANS_DIR = os.path.join(DATA_DIR, "scans")
INDEX = os.path.join(SCANS_DIR, "index.json")
KEEP_S = 30 * 24 * 3600  # results older than this are dropped
KEEP_MAX = 500  # and at most this many (the newest)
OUTDATED_S = 7 * 24 * 3600  # a result whose database is older than this is shown as outdated

_ID = re.compile(r"^(sha256:)?([0-9a-f]{64})$")

_index: dict[str, dict] | None = None  # image id (+ "@<arch>") -> summary
# Scans of two engines end in two threads (scanjobs), beside the event loop's own reads. Held for the index and the small
# files' removal only, never while a result is packed and written.
_guard = threading.RLock()
_writing = threading.Lock()  # two engines may scan the same image: one result at a time


def _hex(image_id: str) -> str:
    m = _ID.match(image_id or "")
    if not m:
        raise ValueError("not an image id")
    return m.group(2)


def _path(image_id: str, kind: str = "", arch: str = "") -> str:
    return os.path.join(SCANS_DIR, f"{_hex(image_id)}{'-' + arch if arch else ''}{kind}.json.gz")


def _key(image_id: str, arch: str) -> str:
    return f"{image_id}@{arch}" if arch else image_id


def _found(image_id: str, arch: str, kind: str = "") -> str:
    """The file that counts for an engine of this architecture (it may not be there)."""
    path = _path(image_id, kind, arch)
    if arch == hostenv.local_arch() and not os.path.exists(path):
        return _path(image_id, kind)  # from before results had an architecture
    return path


def _summary(result: dict) -> dict:
    # javaArchives None: not counted (a result from before Pierside counted them, or the count failed)
    return {k: result.get(k) for k in ("counts", "scannedAt", "dbUpdatedAt", "staleDb", "fixable", "eosl", "javaSkipped", "javaArchives")}


def _load_index() -> dict[str, dict]:
    """Change it, or go through it, only with `_guard`."""
    global _index
    with _guard:
        if _index is not None:
            return _index
        try:
            with open(INDEX, encoding="utf-8") as f:
                _index = {k: v for k, v in json.load(f).items() if isinstance(v, dict)}
        except FileNotFoundError:
            _index = _rebuild()
        except (OSError, ValueError) as e:
            log.warning("scan index unreadable (%s); rebuilding it", e)
            _index = _rebuild()
        return _index


def _rebuild() -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        names = os.listdir(SCANS_DIR)
    except FileNotFoundError:
        return out
    for name in names:
        m = re.match(r"^([0-9a-f]{64})(?:-([a-z0-9]+))?\.json\.gz$", name)
        if not m:
            continue
        try:
            with gzip.open(os.path.join(SCANS_DIR, name), "rt", encoding="utf-8") as f:
                out[_key(f"sha256:{m.group(1)}", m.group(2) or "")] = _summary(json.load(f))
        except (OSError, ValueError) as e:
            log.warning("dropping unreadable scan result %s: %s", name, e)
    return out


def _save_index() -> None:
    store.write_json(INDEX, _load_index(), indent=None)


def _remove(key: str) -> None:
    image_id, _, arch = key.partition("@")
    for kind in ("", ".report"):
        try:
            os.remove(_path(image_id, kind, arch))
        except FileNotFoundError:
            pass
    _load_index().pop(key, None)


def outdated(summary: dict, now: float | None = None) -> bool:
    """The database a result was made with is a week old or more: a rescan would likely find more."""
    db = summary.get("dbUpdatedAt") or summary.get("scannedAt") or 0
    return (now or time.time()) - db >= OUTDATED_S


def save(image_id: str, arch: str, result: dict, report: bytes) -> None:
    """Blocking (gzip + fsync): call through asyncio.to_thread."""
    image_id = f"sha256:{_hex(image_id)}"
    packed, packed_report = gzip.compress(json.dumps(result, separators=(",", ":")).encode(), 6), gzip.compress(report, 6)
    with _writing:
        store.write_bytes(_path(image_id, ".report", arch), packed_report)
        store.write_bytes(_path(image_id, "", arch), packed)
        with _guard:
            _load_index()[_key(image_id, arch)] = _summary(result)
            if arch == hostenv.local_arch():
                _remove(image_id)  # the one without an architecture that counted until now
            prune(save_index=False)
            _save_index()


def load(image_id: str, arch: str) -> dict | None:
    try:
        with gzip.open(_found(image_id, arch), "rt", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None
    except OSError as e:
        log.warning("scan result for %s unreadable: %s", image_id, e)
        return None


def report(image_id: str, arch: str) -> bytes | None:
    try:
        with gzip.open(_found(image_id, arch, ".report"), "rb") as f:
            return f.read()
    except (FileNotFoundError, ValueError):
        return None


def summaries(arch: str) -> dict[str, dict]:
    """image id -> summary, of the results that count for an engine of this architecture."""
    now = time.time()
    out: dict[str, dict] = {}
    with _guard:
        index = dict(_load_index())
    for key, v in index.items():
        image_id, _, made_on = key.partition("@")
        if made_on == arch or (not made_on and arch == hostenv.local_arch() and _key(image_id, arch) not in index):
            out[image_id] = {**v, "outdated": outdated(v, now)}
    return out


def prune(save_index: bool = True) -> int:
    """Drop results older than KEEP_S, then all but the KEEP_MAX newest."""
    with _guard:
        now = time.time()
        by_age = sorted(_load_index().items(), key=lambda kv: kv[1].get("scannedAt") or 0, reverse=True)
        drop = [k for i, (k, v) in enumerate(by_age) if i >= KEEP_MAX or now - (v.get("scannedAt") or 0) > KEEP_S]
        for k in drop:
            _remove(k)
        if drop and save_index:
            _save_index()
        return len(drop)


def forget_cache() -> None:
    """Tests: read the index from disk again."""
    global _index
    _index = None
