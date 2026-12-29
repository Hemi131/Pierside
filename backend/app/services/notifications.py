"""The notification center: what happened, kept for a week, with read / unread shared by every window.

One list in /data/notifications.json, newest first. Entries come from the backend itself (alerts of the
active and the watched engines, finished background jobs, a newer release, AI access questions nobody
answered) and from the UI (its toasts, local Compose runs), POST /notifications.

An entry arrives read when it needs no attention (a success toast, an engine back up, a muted alert, a
job the user watched to its end), so the unread count in the sidebar stays meaningful. Repeats of one
problem (`key`) fold into one entry with a count instead of piling up.

Mutes and the pause of alerts live here too (settings), so every window agrees on them: a muted alert is
still recorded, but read, and the windows don't show it as a notification.
"""

import asyncio
import json
import logging
import os
import secrets
import time

from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.notifications")

DATA_DIR = os.environ.get("PIERSIDE_DATA", "/data")
FILE = os.path.join(DATA_DIR, "notifications.json")
KEEP_S = 7 * 24 * 3600
MAX_ITEMS = 200
TITLE_MAX = 200
TEXT_MAX = 2000
TOAST_FOLD_S = 600  # the same toast again within this long folds into the entry before
SAVE_DELAY_S = 1.0
MAX_MUTES = 500

SOURCES = ("alert", "job", "toast", "update", "ai")
SEVERITIES = ("error", "warning", "info", "success")

ALERT_TITLES = {
    "oom": "Container out of memory",
    "unhealthy": "Container unhealthy",
    "loop": "Container keeps restarting",
    "service": "Swarm service keeps failing",
    "engine-down": "Engine can't be reached",
    "engine-up": "Engine is back",
    "engine-signed-out": "Not watching this engine",
    "server-memory": "Server memory almost full",
    "server-swap": "Server is swapping",
    "server-load": "Server under high load",
    "server-disk": "Server disk almost full",
    "image-update": "Newer image available",
}


def engine_name(engine_id: str | None) -> str | None:
    if not engine_id:
        return None
    try:
        from app.services import hostenv
        from app.services.engines import LOCAL_ID, engines

        if engine_id == LOCAL_ID:
            return hostenv.local_engine_name()
        cfg = engines.registry.engines.get(engine_id)
        return cfg.name if cfg else engine_id
    except Exception:  # never fail a notification over a name
        return engine_id


def alert_mute_key(engine_id: str, problem: dict) -> str:
    """What "Mute 1 h" names: the same keys the UI's EngineAlerts builds (Swarm service, engine, server
    check, or engine + container name: a recreated container keeps its name)."""
    kind = problem.get("kind") or ""
    if problem.get("serviceId"):
        return f"service:{problem['serviceId']}"
    if kind.startswith("engine-"):
        return f"{engine_id}:engine"
    if kind.startswith("server-"):
        return f"{engine_id}:{kind}"
    if kind == "image-update":  # per image reference: every container using it
        return f"{engine_id}:image:{problem.get('name') or ''}"
    return f"{engine_id}:container:{problem.get('name') or problem.get('containerId') or ''}"


def _alert_link(engine_id: str, problem: dict) -> dict:
    kind = problem.get("kind") or ""
    if kind.startswith("engine-"):
        return {"route": ["glance"]}
    if kind.startswith("server-"):
        return {"route": ["server-disk" if kind == "server-disk" else "server-perf"], "engineId": engine_id}
    if kind == "image-update":
        return {"route": ["containers"], "engineId": engine_id}
    if problem.get("serviceId"):
        return {"route": ["swarm", "services", problem["serviceId"]], "engineId": engine_id}
    if problem.get("containerId"):
        return {"route": ["containers", problem["containerId"], "logs"], "engineId": engine_id, "name": problem.get("name") or ""}
    return {"route": ["glance"]}


def _cut(text, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Notifications:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or FILE
        self.items: list[dict] = []
        self.mutes: dict[str, float] = {}
        self.paused_until = 0.0
        self._timer: asyncio.TimerHandle | None = None
        self._load()

    # ---- file -------------------------------------------------------------------------------------
    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            return
        except Exception as e:
            keep_unreadable(self.path, e)
            return
        self.items = [i for i in data.get("items") or [] if isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("at"), (int, float))]
        settings = data.get("settings") or {}
        self.mutes = {str(k): float(v) for k, v in (settings.get("mutes") or {}).items() if isinstance(v, (int, float))}
        self.paused_until = float(settings.get("pausedUntil") or 0)
        self._prune()

    def flush(self) -> None:
        """Write now (at shutdown, and when no event loop runs)."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        try:
            write_json(self.path, {"items": self.items, "settings": self._settings_data()}, indent=None)
        except OSError as e:
            log.warning("cannot write %s: %s", self.path, e)

    def _save_soon(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush()
            return
        if self._timer is None:
            self._timer = loop.call_later(SAVE_DELAY_S, self.flush)

    def _changed(self) -> None:
        self._prune()
        self._save_soon()
        self._broadcast()

    def _broadcast(self) -> None:
        try:
            from app.services.hub import hub  # late: the hub imports the services that report here

            hub.broadcast({"type": "event", "event": {"type": "notifications", "action": "changed", "id": "", "name": "", "unread": self.unread()}})
        except Exception as e:  # never fail what was being recorded
            log.debug("notifications broadcast failed: %s", e)

    # ---- the list ---------------------------------------------------------------------------------
    def _prune(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.items = [i for i in self.items if now - i["at"] <= KEEP_S]
        over = len(self.items) - MAX_ITEMS
        if over <= 0:
            return
        # Read successes and notes go first, then anything read, then the oldest of all.
        def rank(i: dict) -> tuple:
            quiet = i.get("read") and i.get("severity") in ("success", "info")
            return (0 if quiet else 1 if i.get("read") else 2, i["at"])

        drop = {id(i) for i in sorted(self.items, key=rank)[:over]}
        self.items = [i for i in self.items if id(i) not in drop]

    def has_key(self, key: str) -> bool:
        return any(i.get("key") == key for i in self.items)

    def unread(self) -> int:
        return sum(1 for i in self.items if not i.get("read"))

    def public(self) -> dict:
        return {
            "items": self.items,
            "unread": self.unread(),
            "unreadErrors": any(not i.get("read") and i.get("severity") == "error" for i in self.items),
            "settings": self.settings(),
        }

    def add(
        self,
        source: str,
        severity: str,
        title: str,
        text: str = "",
        *,
        engine_id: str | None = None,
        engine_name_: str | None = None,
        link: dict | None = None,
        key: str | None = None,
        fold_within: float | None = None,
        read: bool = False,
        ref: str | None = None,
        extra: dict | None = None,
        now: float | None = None,
    ) -> dict:
        """Record one entry (or fold it into the entry with the same `key`). Returns the entry."""
        if source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}")
        if severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}")
        now = time.time() if now is None else now
        title, text = _cut(title, TITLE_MAX), _cut(text, TEXT_MAX)
        name = engine_name_ or engine_name(engine_id)
        if key:
            old = next((i for i in self.items if i.get("key") == key and (fold_within is None or now - i["at"] <= fold_within)), None)
            if old is not None:
                self.items.remove(old)
                old.update(
                    at=now, count=old.get("count", 1) + 1, title=title, text=text, severity=severity,
                    read=bool(old.get("read")) and read, link=link, engineId=engine_id, engineName=name,
                )
                if ref:
                    old["ref"] = ref
                if extra:
                    old.update(extra)
                self.items.insert(0, old)
                self._changed()
                return old
        entry = {
            "id": secrets.token_hex(8), "at": now, "firstAt": now, "source": source, "severity": severity,
            "engineId": engine_id, "engineName": name, "title": title, "text": text, "link": link,
            "key": key, "count": 1, "read": bool(read),
        }
        if ref:
            entry["ref"] = ref
        if extra:
            entry.update(extra)
        self.items.insert(0, entry)
        self._changed()
        return entry

    def add_alert(self, engine_id: str, problem: dict, engine_name_: str | None = None, now: float | None = None) -> dict:
        """An alert from services/alerts.py about an engine (watch.emit)."""
        now = time.time() if now is None else now
        kind = problem.get("kind") or ""
        severity = problem.get("severity") if problem.get("severity") in SEVERITIES else "warning"
        mute = alert_mute_key(engine_id, problem)
        if kind == "engine-up":
            self.engine_answers(engine_id)
        key = f"alert:{mute}" + (f":{kind}" if kind.startswith("engine-") else "")
        if kind == "engine-signed-out":  # one per engine; a sign-in marks it read (mark_key_read)
            key = f"signin:{engine_id}"
        return self.add(
            "alert", severity, ALERT_TITLES.get(kind, "Alert"), problem.get("message") or "",
            engine_id=engine_id, engine_name_=engine_name_, link=_alert_link(engine_id, problem), key=key,
            # Info alerts arrive read (engine back), except a newer image: something to act on.
            read=(severity == "info" and kind != "image-update") or self.muted(mute, now),
            extra={"alert": {"kind": kind, "name": problem.get("name") or "", "containerId": problem.get("containerId") or "", "serviceId": problem.get("serviceId") or "", "muteKey": mute}},
            now=now,
        )

    def engine_answers(self, engine_id: str) -> None:
        """The engine's "can't be reached" is over."""
        self.mark_key_read(f"alert:{alert_mute_key(engine_id, {'kind': 'engine-down'})}:engine-down")

    def recent_alerts(self) -> list[dict]:
        """The alerts as Engines at a glance lists them (newest first)."""
        out = []
        for i in self.items:
            if i.get("source") != "alert":
                continue
            a = i.get("alert") or {}
            out.append({"kind": a.get("kind"), "severity": i["severity"], "name": a.get("name"), "containerId": a.get("containerId"), "serviceId": a.get("serviceId") or None,
                        "message": i["text"], "at": i["at"], "engineId": i.get("engineId"), "engineName": i.get("engineName"), "count": i.get("count", 1), "id": i["id"]})
        return out

    def mark(self, ids: list[str] | None = None, *, all_: bool = False, read: bool = True, refs: list[str] | None = None) -> int:
        wanted, wanted_refs = set(ids or []), set(refs or [])
        n = 0
        for i in self.items:
            if (all_ or i["id"] in wanted or (i.get("ref") and i["ref"] in wanted_refs)) and bool(i.get("read")) != read:
                i["read"] = read
                n += 1
        if n:
            self._changed()
        return n

    def mark_key_read(self, key: str) -> int:
        """Mark the unread entries with this key read (e.g. an engine's "signed out" once it is signed in)."""
        n = 0
        for i in self.items:
            if i.get("key") == key and not i.get("read"):
                i["read"] = True
                n += 1
        if n:
            self._changed()
        return n

    def remove(self, nid: str) -> bool:
        before = len(self.items)
        self.items = [i for i in self.items if i["id"] != nid]
        if len(self.items) == before:
            return False
        self._changed()
        return True

    def clear(self, read_only: bool = False) -> int:
        before = len(self.items)
        self.items = [i for i in self.items if read_only and not i.get("read")]
        n = before - len(self.items)
        if n:
            self._changed()
        return n

    # ---- mutes and the pause ----------------------------------------------------------------------
    def muted(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.paused_until > now or self.mutes.get(key, 0) > now

    def _settings_data(self) -> dict:
        now = time.time()
        return {"mutes": {k: v for k, v in self.mutes.items() if v > now}, "pausedUntil": self.paused_until if self.paused_until > now else 0}

    def settings(self) -> dict:
        return self._settings_data()

    def set_settings(self, mutes: dict[str, float] | None = None, paused_until: float | None = None, add_mutes: dict[str, float] | None = None, remove_mutes: list[str] | None = None) -> dict:
        """`mutes` replaces the whole list, `add_mutes` adds to it (Mute 1 h), `remove_mutes` takes out (Unmute), `paused_until`
        0 resumes. Times are seconds since the epoch."""
        now = time.time()
        if mutes is not None:
            self.mutes = {str(k): float(v) for k, v in mutes.items()}
        for key in remove_mutes or []:
            self.mutes.pop(key, None)
        if add_mutes:
            self.mutes.update({str(k): float(v) for k, v in add_mutes.items()})
        self.mutes = dict(sorted(((k, v) for k, v in self.mutes.items() if v > now), key=lambda kv: kv[1])[-MAX_MUTES:])
        if paused_until is not None:
            self.paused_until = max(0.0, float(paused_until))
        self._save_soon()
        self._broadcast()
        return self.settings()


notifications = Notifications()
