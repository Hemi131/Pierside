"""Remembered compose projects, per engine: where their files are, and the options last used.

Compose labels every container with its project's config files and working directory, but those
labels vanish with the containers (`docker compose down`). This registry records them while the
project exists, so Pierside can bring a project back up later, and keeps the Up/Down options the
user chose. Labels an image could have brought are not believed (composelabels.py): an entry's `source` says who
vouches for its location, and without one the user is asked before it is used; `optionsFrom` says it for the
options, which no label vouches for. Stored in the extension's data volume next to the engine registry.

The user can switch off keeping projects whose containers are gone (`keepRemoved`, compose-settings.json):
then `observe` forgets a project once a listing shows none of its containers, except one that was never
seen with containers (`lastSeen` 0: added with Open compose file and not up yet).
"""

import json
import logging
import os
import time

from app.services import composelabels
from app.services.engines import DATA_DIR
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.compose")

REGISTRY = os.path.join(DATA_DIR, "compose.json")
SETTINGS = os.path.join(DATA_DIR, "compose-settings.json")  # apart: compose.json's keys are engine ids


def unset_env_file(options: object) -> None:
    """Up to 2.7.2 the options stored an env file field nobody filled in as "". Since then that means "none, not
    the recorded ones either" and is only stored when the user emptied it; `optionsFrom` tells such options apart."""
    up = options.get("up") if isinstance(options, dict) else None
    if isinstance(up, dict) and up.get("envFile") == "":
        del up["envFile"]


class ComposeRegistry:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, dict]] = {}  # engine id -> project name -> entry
        self._loaded = False
        self._settings: dict | None = None

    def _load_settings(self) -> dict:
        if self._settings is None:
            self._settings = {}
            try:
                with open(SETTINGS, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self._settings = loaded
            except FileNotFoundError:
                pass
            except Exception as e:
                keep_unreadable(SETTINGS, e)
        return self._settings

    @property
    def keep_removed(self) -> bool:
        """Whether projects stay remembered (listed as down) after their containers are gone."""
        return self._load_settings().get("keepRemoved", True) is not False

    def set_keep_removed(self, on: bool) -> None:
        settings = self._load_settings()
        settings["keepRemoved"] = bool(on)
        write_json(SETTINGS, settings)

    def kept(self, entry: dict) -> bool:
        """Whether a remembered project that is down should still be offered."""
        return self.keep_removed or not entry.get("lastSeen")

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(REGISTRY, encoding="utf-8") as f:
                data = json.load(f)
            for projects in data.values():
                for entry in projects.values():
                    if not entry.get("optionsFrom"):
                        unset_env_file(entry.get("options"))
            self.data = data
        except FileNotFoundError:
            pass
        except Exception as e:
            keep_unreadable(REGISTRY, e)

    def _save(self) -> None:
        write_json(REGISTRY, self.data)

    def observe(self, engine_id: str, containers: list[dict]) -> None:
        """Record the compose projects seen in a container listing (saves only when something changed)."""
        self._load()
        projects = self.data.setdefault(engine_id, {})
        changed = False
        now = time.time()
        seen: dict[str, list[tuple[float, dict]]] = {}
        for c in containers:
            if c.get("project") and c.get("projectLocation") and not c.get("isExtension"):
                seen.setdefault(c["project"], []).append((c.get("created") or 0, c["projectLocation"]))
        for name, found in seen.items():
            entry = projects.get(name)
            loc = composelabels.best(found)
            if entry is None:
                entry = projects[name] = {"configFiles": [], "workingDir": "", "envFiles": [], "options": {}}
                self._place(entry, loc, "compose" if loc["verified"] else None)
                changed = True
            elif loc["verified"]:  # a label only an image vouches for never changes what is remembered
                changed |= self._place(entry, loc, "compose")
            entry["lastSeen"] = now
        if not self.keep_removed:
            live = {c.get("project") for c in containers if c.get("project")}
            for name in [n for n, e in projects.items() if n not in live and e.get("lastSeen")]:
                del projects[name]
                changed = True
        if changed:
            self._save()

    @staticmethod
    def _place(entry: dict, loc: dict, source: str | None) -> bool:
        """Set an entry's location and who vouches for it; whether that changed anything. The user's own word
        for the same place stays (it is what lets a remote file run)."""
        if composelabels.same(entry, loc) and entry.get("source") in ("user", source) and entry.get("source"):
            return False
        for k in composelabels.LOCATION:
            entry[k] = loc[k]
        entry.pop("source", None)
        if source:
            entry["source"] = source
        return True

    def learn(self, engine_id: str, name: str, loc: dict) -> None:
        """A location read from Compose's own labels outside a listing (MCP)."""
        self._load()
        entry = self.data.setdefault(engine_id, {}).setdefault(name, {"options": {}, "lastSeen": 0})
        if self._place(entry, loc, "compose"):
            self._save()

    def confirm(self, engine_id: str, name: str, shown: dict, options: dict | None = None) -> dict:
        """The user says the location and the options they were shown are theirs. KeyError: not remembered;
        ValueError: they are others by now. Without `options` (none were sent) only the location is confirmed."""
        self._load()
        entry = self.data.get(engine_id, {})[name]
        if not composelabels.same(entry, shown):
            raise ValueError("The project's Compose file changed meanwhile, so nothing was confirmed. Look again.")
        if options is not None:
            if composelabels.up_options(options) != composelabels.up_options(entry.get("options")):
                raise ValueError("The project's options changed meanwhile, so nothing was confirmed. Look again.")
            entry["optionsFrom"] = "user"
        entry["source"] = "user"
        self._save()
        return entry

    def projects(self, engine_id: str) -> dict[str, dict]:
        self._load()
        return self.data.get(engine_id, {})

    def upsert(self, engine_id: str, name: str, config_files: list[str] | None, working_dir: str | None, options: dict | None) -> dict:
        self._load()
        entry = self.data.setdefault(engine_id, {}).setdefault(name, {"configFiles": [], "workingDir": "", "options": {}, "lastSeen": 0})
        if config_files is not None:  # the user opened this file
            entry["configFiles"] = config_files
            entry["envFiles"] = []
            entry["source"] = "user"
        if working_dir is not None:
            entry["workingDir"] = working_dir
        if options is not None:
            entry["options"] = options
            entry["optionsFrom"] = "user"
        self._save()
        return entry

    def forget_engine(self, engine_id: str) -> None:
        self._load()
        if self.data.pop(engine_id, None) is not None:
            self._save()

    def forget(self, engine_id: str, name: str) -> None:
        self._load()
        if self.data.get(engine_id, {}).pop(name, None) is not None:
            self._save()


registry = ComposeRegistry()
