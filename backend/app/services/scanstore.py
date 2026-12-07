"""Stored vulnerability scan results, in /data/scans, keyed by image id.

An image id is the digest of the image's configuration, so the same id on two engines is the same
content and has the same vulnerabilities: results are shared across engines. Per image two files:
`<hex>.json.gz` (the compact result the UI and the AI read) and `<hex>.report.json.gz` (Trivy's
whole report, for SBOM downloads). `index.json` holds the summaries the lists show.
"""

import gzip
import json
import logging
import os
import re
import time

from app.services import store
from app.services.engines import DATA_DIR

log = logging.getLogger("pierside.scanstore")

SCANS_DIR = os.path.join(DATA_DIR, "scans")
INDEX = os.path.join(SCANS_DIR, "index.json")
KEEP_S = 30 * 24 * 3600  # results older than this are dropped
KEEP_MAX = 500  # and at most this many (the newest)
OUTDATED_S = 7 * 24 * 3600  # a result whose database is older than this is shown as outdated

SEVERITIES = ("critical", "high", "medium", "low", "unknown")
_ID = re.compile(r"^(sha256:)?([0-9a-f]{64})$")

_index: dict[str, dict] | None = None  # image id -> summary


def _hex(image_id: str) -> str:
    m = _ID.match(image_id or "")
    if not m:
        raise ValueError("not an image id")
    return m.group(2)


def _path(image_id: str, kind: str = "") -> str:
    return os.path.join(SCANS_DIR, f"{_hex(image_id)}{kind}.json.gz")


def _summary(result: dict) -> dict:
    # javaArchives None: not counted (a result from before Pierside counted them, or the count failed)
    return {k: result.get(k) for k in ("counts", "scannedAt", "dbUpdatedAt", "staleDb", "fixable", "eosl", "javaSkipped", "javaArchives")}


def _load_index() -> dict[str, dict]:
    global _index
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
        m = re.match(r"^([0-9a-f]{64})\.json\.gz$", name)
        if not m:
            continue
        try:
            with gzip.open(os.path.join(SCANS_DIR, name), "rt", encoding="utf-8") as f:
                out[f"sha256:{m.group(1)}"] = _summary(json.load(f))
        except (OSError, ValueError) as e:
            log.warning("dropping unreadable scan result %s: %s", name, e)
    return out


def _save_index() -> None:
    store.write_json(INDEX, _load_index(), indent=None)


def _remove(image_id: str) -> None:
    for kind in ("", ".report"):
        try:
            os.remove(_path(image_id, kind))
        except FileNotFoundError:
            pass
    _load_index().pop(image_id, None)


def outdated(summary: dict, now: float | None = None) -> bool:
    """The database a result was made with is a week old or more: a rescan would likely find more."""
    db = summary.get("dbUpdatedAt") or summary.get("scannedAt") or 0
    return (now or time.time()) - db >= OUTDATED_S


def save(image_id: str, result: dict, report: bytes) -> None:
    """Blocking (gzip + fsync): call through asyncio.to_thread."""
    image_id = f"sha256:{_hex(image_id)}"
    store.write_bytes(_path(image_id, ".report"), gzip.compress(report, 6))
    store.write_bytes(_path(image_id), gzip.compress(json.dumps(result, separators=(",", ":")).encode(), 6))
    _load_index()[image_id] = _summary(result)
    prune(save_index=False)
    _save_index()


def load(image_id: str) -> dict | None:
    try:
        with gzip.open(_path(image_id), "rt", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None
    except OSError as e:
        log.warning("scan result for %s unreadable: %s", image_id, e)
        return None


def report(image_id: str) -> bytes | None:
    try:
        with gzip.open(_path(image_id, ".report"), "rb") as f:
            return f.read()
    except (FileNotFoundError, ValueError):
        return None


def summaries() -> dict[str, dict]:
    now = time.time()
    return {k: {**v, "outdated": outdated(v, now)} for k, v in _load_index().items()}


def prune(save_index: bool = True) -> int:
    """Drop results older than KEEP_S, then all but the KEEP_MAX newest."""
    index = _load_index()
    now = time.time()
    by_age = sorted(index.items(), key=lambda kv: kv[1].get("scannedAt") or 0, reverse=True)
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
