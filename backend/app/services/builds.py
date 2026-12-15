"""Image builds Pierside ran (Builds view), per engine.

BuildKit keeps its own history of builds (`docker buildx history`), which the UI reads through the docker CLI
where that is: on the user's computer for the local engine, on the server for an SSH engine (the backend
image has no docker CLI). What BuildKit doesn't keep is what Pierside needs to run a build again: the
folder, files and options as the user chose them (the recipe). Nor does it keep a build it has dropped from
its history, or one the legacy builder ran. So each run Pierside started is kept here: the run in
/data/builds.json (the newest MAX_RUNS per engine) and its last MAX_LOG_LINES output lines in
/data/builds/<id>.lines.gz, one JSON object per line: {m, s, t} (text, stdout | stderr, ms when it came),
so the Logs tab can show their times. An older version kept the text only, in <id>.log.gz: still read,
without times.

A run names the BuildKit records it made (`refs`, read from the CLI's "View build details" lines), so the
list shows a build once, with BuildKit's details and Pierside's recipe together.
"""

import gzip
import json
import logging
import os
import re
import time

from app.services.engines import DATA_DIR
from app.services.store import keep_unreadable, write_bytes, write_json

log = logging.getLogger("pierside.builds")

STORE = os.path.join(DATA_DIR, "builds.json")
LOGS = os.path.join(DATA_DIR, "builds")
MAX_RUNS = 50  # per engine
MAX_LOG_LINES = 5000
MAX_LINE_CHARS = 10000
RECIPE_MAX_CHARS = 20000

RUN_ID = re.compile(r"^[0-9a-f]{12}$")

# "View build details: docker-desktop://dashboard/build/<builder>/<node>/<ref>" after `buildx build`;
# after `buildx bake` one indented "<target>: docker-desktop://…" line per target (verified, buildx 0.38).
_REF = re.compile(r"docker-desktop://dashboard/build/([^/\s]+)/([^/\s]+)/([a-z0-9]+)\s*$")
_BAKE_TARGET = re.compile(r"^\s+([^\s:]+):\s+docker-desktop://")
# "#7 naming to docker.io/library/app:1 done" (BuildKit), "Successfully tagged app:1" (legacy builder).
_NAMING = re.compile(r"^#\d+ naming to (\S+?)(?: [\d.]+s)?(?: done)?$")
_TAGGED = re.compile(r"^Successfully tagged (\S+)$")


def parse_refs(lines: list[str]) -> list[dict]:
    """The BuildKit records a build's output names: [{builder, ref, target}] (target: bake only)."""
    out: list[dict] = []
    for line in lines:
        m = _REF.search(line)
        if not m:
            continue
        t = _BAKE_TARGET.match(line)
        ref = {"builder": m.group(1), "ref": m.group(3), "target": t.group(1) if t else None}
        if ref not in out:
            out.append(ref)
    return out


def parse_images(lines: list[str]) -> list[str]:
    """The image names a build gave its result."""
    out: list[str] = []
    for line in lines:
        m = _NAMING.match(line) or _TAGGED.match(line)
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def _log_path(run_id: str) -> str:
    return os.path.join(LOGS, f"{run_id}.lines.gz")


def _text_log_path(run_id: str) -> str:
    """Where a version before the times kept a log (text only)."""
    return os.path.join(LOGS, f"{run_id}.log.gz")


def line(m: str, s: str = "stdout", t: float | None = None) -> dict:
    """One kept line: its text (cut at MAX_LINE_CHARS), stream and time (ms, None = unknown)."""
    return {"m": m[:MAX_LINE_CHARS], "s": "stderr" if s == "stderr" else "stdout", "t": int(t) if t and t > 0 else None}


class Builds:
    def __init__(self) -> None:
        self.data: dict[str, list[dict]] = {}  # engine id -> runs, newest first
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(STORE, encoding="utf-8") as f:
                loaded = json.load(f)
            engines = loaded.get("engines") if isinstance(loaded, dict) else None
            if isinstance(engines, dict):
                self.data = {k: v for k, v in engines.items() if isinstance(v, list)}
        except FileNotFoundError:
            pass
        except Exception as e:
            keep_unreadable(STORE, e)

    def _save(self) -> None:
        write_json(STORE, {"engines": self.data})

    def runs(self, engine_id: str) -> list[dict]:
        self._load()
        return list(self.data.get(engine_id, []))

    def get(self, engine_id: str, run_id: str) -> dict | None:
        return next((r for r in self.runs(engine_id) if r.get("id") == run_id), None)

    def add(self, engine_id: str, run: dict, lines: list[dict]) -> dict:
        """Keep a finished run and its last lines (from `line`); the oldest past MAX_RUNS go, with their logs."""
        self._load()
        lines = [line(x.get("m", ""), x.get("s", "stdout"), x.get("t")) for x in lines[-MAX_LOG_LINES:]]
        texts = [x["m"] for x in lines]
        entry = {
            **run,
            "refs": parse_refs(texts),
            "images": parse_images(texts),
            "lines": len(lines),
            "savedAt": time.time(),
        }
        runs = [r for r in self.data.get(engine_id, []) if r.get("id") != entry["id"]]
        runs.insert(0, entry)
        for old in runs[MAX_RUNS:]:
            self._drop_log(old.get("id", ""))
        self.data[engine_id] = runs[:MAX_RUNS]
        try:
            body = "\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in lines)
            write_bytes(_log_path(entry["id"]), gzip.compress(body.encode("utf-8")))
        except OSError as e:
            log.warning("cannot keep the log of build %s: %s", entry["id"], e)
        self._save()
        return entry

    def remove(self, engine_id: str, run_id: str) -> bool:
        self._load()
        runs = self.data.get(engine_id, [])
        kept = [r for r in runs if r.get("id") != run_id]
        if len(kept) == len(runs):
            return False
        self.data[engine_id] = kept
        self._drop_log(run_id)
        self._save()
        return True

    def log(self, engine_id: str, run_id: str) -> list[dict] | None:
        """A kept run's lines as `line` makes them; None for a run not kept, [] for a log that's gone."""
        if self.get(engine_id, run_id) is None:
            return None
        text = _read_gz(_log_path(run_id))
        if text is not None:
            out = []
            for raw in text.split("\n") if text else []:
                try:
                    x = json.loads(raw)
                    out.append(line(str(x["m"]), str(x.get("s", "stdout")), x.get("t") if isinstance(x.get("t"), (int, float)) else None))
                except (ValueError, KeyError, TypeError):
                    out.append(line(raw))
            return out
        text = _read_gz(_text_log_path(run_id))
        return [line(m) for m in text.split("\n")] if text else []

    def forget_engine(self, engine_id: str) -> None:
        self._load()
        for r in self.data.pop(engine_id, []):
            self._drop_log(r.get("id", ""))
        self._save()

    @staticmethod
    def _drop_log(run_id: str) -> None:
        if not RUN_ID.match(run_id):
            return
        for path in (_log_path(run_id), _text_log_path(run_id)):
            try:
                os.remove(path)
            except OSError:
                pass


def _read_gz(path: str) -> str | None:
    """A gzipped text file; None when it isn't there or can't be read."""
    try:
        with open(path, "rb") as f:
            return gzip.decompress(f.read()).decode("utf-8", errors="replace")
    except (OSError, EOFError):
        return None


builds = Builds()


def forget_engine(engine_id: str) -> None:
    builds.forget_engine(engine_id)
