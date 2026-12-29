"""Access profiles for the MCP server (AI assistants such as Claude Code).

A profile is one connection's permissions: which engines, which containers, which kinds of action,
and for files which paths. A profile with `god` set allows everything on its engines (the
containers Pierside always protects stay protected; see mcp_tools.py). How a client proves it may use a profile is the profile's `auth`:

  * "approval" (default): the client names the profile and holds no secret. It can only arrive
    through `docker exec` into this container (see routers/mcp.py), and the user allows each session
    in Pierside's UI, or trusts the connection for a period or for good. Optionally every
    state-changing call (commands, start/stop) asks again.
  * "token": for unattended use. The client sends the profile's token; only its SHA-256 hash is
    stored, so the token can be shown once (on creation or regeneration) and never again.

Everything is deny-by-default and enforced here and in mcp_tools.py, never by trusting the client.
Engine connections for MCP are separate from the UI's active engine, so a profile keeps working on
"its" engine whatever the user is looking at.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from fnmatch import fnmatchcase

import aiodocker

from app.services import mcp_question
from app.services.docker_client import CLIENT_TIMEOUT
from app.services.engines import DATA_DIR, LOCAL_ID, LOCAL_URL, SOCK_DIR, EngineError, Tunnel, engines
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.mcp")

STORE = os.path.join(DATA_DIR, "mcp.json")
TOKEN_PREFIX = "pmcp_"

# Listing the shared containers is always allowed; everything else is opt-in per profile.
ACTIONS = (
    "logs",  # container, project and service logs
    "inspect",  # configuration, stats, processes, health, filesystem changes
    "files",  # list, read and search files (within the allowed paths)
    "filewrite",  # write, create, delete, chmod (within the allowed paths)
    "control",  # start, stop, restart, pause, kill; whole projects too
    "manage",  # create, rename and delete containers
    "exec",  # run commands inside containers
    "images",  # list and inspect images
    "imagepull",  # pull images
    "scan",  # scan images for vulnerabilities (pulls the scanner, downloads its database on the engine)
    "volumes",  # list and inspect volumes (their files also need "files")
    "networks",  # list and inspect networks
    "netconnect",  # connect and disconnect containers
    "ports",  # published ports and forwards
    "forward",  # create and remove port forwards
    "system",  # engine info, disk usage, events
    "swarm",  # nodes, stacks, services, tasks, secret names
    "compose",  # SSH engines: read Compose files and configuration, up, down
    "create",  # create volumes and networks
    "cleanup",  # delete images, volumes, networks; prune
    "swarmctl",  # scale, restart, update, roll back, remove services and stacks
    "scripts",  # run_script: a script that calls the other tools, each call checked like a direct one
)
CONFIRM_MODES = ("all", "destructive", "none")
# What happens with the changes a script makes where `confirm` would ask (see services/mcp_scripts.py):
# plan = a planning run records them, the user allows the list, a second run may make only those;
# kind = asked at the first change of each tool, with "allow the rest of this tool in this run";
# each = asked per change, like direct calls.
SCRIPT_WRITES = ("plan", "kind", "each")
MAX_LOG_LINES = 5000
AUTH_MODES = ("approval", "token")
# How long an approval can be remembered ("always" = until the user revokes it).
TRUST_SECONDS = {"day": 86400, "week": 7 * 86400, "month": 30 * 86400}
APPROVAL_WAIT_S = 60  # how long a call waits for the user's answer before giving up
SESSION_FIRST_WAIT_S = 5  # a new session's first call: just long enough for a user already at the prompt
REFUSAL_PAUSE_S = 120  # how long a session can't ask for more access after the user answered "deny and pause"
SESSION_QUESTION_S = 600 # how long a session question stays open in the UI


@dataclass
class Profile:
    id: str
    name: str
    auth: str = "approval"  # approval | token
    tokenHash: str = ""
    tokenHint: str = ""  # last characters, to tell tokens apart in the UI
    trustAlways: bool = False  # approval mode: never ask for the session
    trustedUntil: float | None = None  # approval mode: don't ask for the session until then
    # Approval mode: which calls ask the user each time. "all" = every call that changes something,
    # "destructive" = only deleting, overwriting and running commands, "none" = never.
    confirm: str = "all"
    enabled: bool = True
    mayAsk: bool = True  # approval mode: the assistant may ask the user for more access (request_access)
    scriptConfirm: bool = True  # approval mode: show the user each script before it runs
    scriptWrites: str = "plan"  # approval mode: see SCRIPT_WRITES
    god: bool = False  # everything allowed, on the profile's engines
    hostMounts: bool = False  # with god only: new containers may mount the Docker socket and host system folders
    # write_file / make_folder in a running container without `sh`: through Docker's archive API, which
    # doesn't notice a folder swapped for a link (the checked scripts need sh). Never granted by asking.
    uncheckedWrites: bool = False
    allEngines: bool = False
    engines: list[str] = field(default_factory=lambda: [LOCAL_ID])  # the first is the default
    allContainers: bool = False
    projects: list[str] = field(default_factory=list)  # compose project names (globs)
    containers: list[str] = field(default_factory=list)  # container names (globs)
    actions: list[str] = field(default_factory=lambda: ["logs"])
    filePaths: list[str] = field(default_factory=list)  # readable paths (globs; ** crosses folders)
    showEnv: bool = False  # environment variable values in inspect output
    maxLogLines: int = 500
    createdAt: float = field(default_factory=time.time)
    lastUsedAt: float | None = None

    def public(self) -> dict:
        d = asdict(self)
        d.pop("tokenHash")
        return d

    def allows(self, action: str) -> bool:
        return self.god or action in self.actions

    def can_ask(self) -> bool:
        """Asking for more needs someone to answer, so only connections the user approves in the UI."""
        return self.auth == "approval" and self.mayAsk

    def missing(self, wanted: dict) -> dict:
        """What of `wanted` (the shape of a grant, see Approvals) this profile doesn't allow yet."""
        out: dict = {}
        actions = [a for a in ACTIONS if a in (wanted.get("actions") or []) and not self.allows(a)]
        if actions:
            out["actions"] = actions
        # A wanted entry is covered when it is in the list as it is, or names one thing (no wildcards)
        # that the list matches. A wider pattern ("/app/**" against "/app/*") is not covered, even
        # though its text happens to match.
        if not self.all_containers():
            for key in ("containers", "projects"):
                have = getattr(self, key)
                new = [n for n in dict.fromkeys(wanted.get(key) or []) if n not in have and (_has_glob(n) or not name_allowed(n, have))]
                if new:
                    out[key] = new
        patterns = self.file_patterns()
        paths = [x for x in dict.fromkeys(wanted.get("filePaths") or []) if "/**" not in patterns and x not in patterns and (_has_glob(x) or not path_allowed(x, patterns))]
        if paths:
            out["filePaths"] = paths
        engine_ids = [e for e in dict.fromkeys(wanted.get("engines") or []) if e not in self.engine_ids()]
        if engine_ids:
            out["engines"] = engine_ids
        if wanted.get("showEnv") and not self.show_env():
            out["showEnv"] = True
        return out

    def with_grant(self, grant: dict | None) -> "Profile":
        """A copy with a grant added (the stored profile is not changed)."""
        if not grant:
            return self
        return replace(
            self,
            actions=[a for a in ACTIONS if a in self.actions or a in (grant.get("actions") or [])],
            containers=list(dict.fromkeys([*self.containers, *(grant.get("containers") or [])])),
            projects=list(dict.fromkeys([*self.projects, *(grant.get("projects") or [])])),
            filePaths=list(dict.fromkeys([*self.filePaths, *(grant.get("filePaths") or [])])),
            engines=list(dict.fromkeys([*self.engines, *(grant.get("engines") or [])])),
            showEnv=self.showEnv or bool(grant.get("showEnv")),
        )

    def host_mounts(self) -> bool:
        return self.god and self.hostMounts

    def unchecked_writes(self) -> bool:
        return self.uncheckedWrites  # not implied by god: the user switches it on by itself

    def all_containers(self) -> bool:
        return self.god or self.allContainers

    def show_env(self) -> bool:
        return self.god or self.showEnv

    def log_limit(self) -> int:
        """Most log lines one request may return."""
        return MAX_LOG_LINES if self.god else max(1, min(self.maxLogLines, MAX_LOG_LINES))

    def file_patterns(self) -> list[str]:
        return ["/**", "/"] if self.god else self.filePaths

    def engine_ids(self) -> list[str]:
        """The engines this profile may use that still exist, the default first."""
        known = engines.registry.engines
        if self.allEngines:
            return [LOCAL_ID, *sorted(known, key=lambda e: known[e].name.lower())]
        return [e for e in self.engines if e == LOCAL_ID or e in known]

    def trusted(self) -> bool:
        return self.trustAlways or (self.trustedUntil is not None and self.trustedUntil > time.time())

    def trust(self, period: str) -> None:
        """period: none | day | week | month | always."""
        self.trustAlways = period == "always"
        self.trustedUntil = time.time() + TRUST_SECONDS[period] if period in TRUST_SECONDS else None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _clean_list(values) -> list[str]:
    return [v.strip() for v in values or [] if isinstance(v, str) and v.strip()]


SHORT_TARGET = 300  # a longer one (a path can be any length) is read in Pierside, not in the add-on
ENTRY_CHARS = 200  # one container, project or path of a connection


def bad_entry(key: str, value: str) -> str | None:
    """Why this can't be an entry of a connection's `containers`, `projects` or `filePaths`, or None. The user
    reads each as one thing: two in one entry, or a character that can't be seen, would mislead them."""
    if mcp_question.one_line(value)[1]:
        return f"{mcp_question.one_line(value)[0]!r} has characters that can't be seen (line breaks, control characters)"
    if len(value) > ENTRY_CHARS:
        return f"{value[:40]!r}… is longer than {ENTRY_CHARS} characters"
    if key == "filePaths":
        return f"{value!r} looks like two paths; give each its own line" if _TWO_PATHS.search(value) else None
    return f"{value!r} has a comma, which no name has; give each its own line" if "," in value else None


_TWO_PATHS = re.compile(r",\s*/")


def _entries(key: str, values) -> list[str]:
    out = _clean_list(values)
    if why := next(filter(None, (bad_entry(key, x) for x in out)), None):
        raise ValueError(why)
    return out


class ChangedMeanwhile(ValueError):
    """The connection was changed after the user opened it for editing."""


def path_allowed(path: str, patterns: list[str]) -> bool:
    """Glob match for absolute paths: `*` and `?` stay inside one folder, `**` crosses folders."""
    return any(_path_regex(p).fullmatch(path) for p in patterns)


def _path_regex(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out)


def _tokens(pattern: str) -> list[str]:
    """A path pattern as _path_regex reads it: "**", "*", "?" or one literal character ("[" stays literal)."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out, i = out + ["**"], i + 2
        else:
            out, i = out + [pattern[i]], i + 1
    return out


def _covers(p: list[str], q: list[str]) -> bool:
    """True only if every path token list `q` matches is matched by `p` too (may say no in odd cases).
    A literal "*" or "?" in `q` is passed as "\\*" / "\\?" by the caller (see _literal)."""

    # A table filled from the end, not recursion: the path is one token per character, so a long
    # folder would pass Python's recursion limit. go[i][j] reads only go[i+1][j], go[i][j+1], go[i+1][j+1].
    n, m = len(p), len(q)
    go = [[False] * (m + 1) for _ in range(n + 1)]
    for i in range(n, -1, -1):
        row, below = go[i], go[i + 1] if i < n else None
        for j in range(m, -1, -1):
            if j == m:
                row[j] = i == n or (p[i] in ("*", "**") and below[j])
                continue
            if i == n:
                continue  # False
            a, b = p[i], q[j]
            if a in ("*", "**") and below[j]:  # p's star matches nothing here
                row[j] = True
            elif b == "**":
                row[j] = a == "**" and (row[j + 1] or below[j + 1])
            elif b == "*":
                row[j] = a in ("*", "**") and (row[j + 1] or below[j + 1])
            elif b == "?":
                row[j] = (a == "?" and below[j + 1]) or (a in ("*", "**") and row[j + 1])
            else:
                c = b[1:] if len(b) == 2 else b  # one literal character (a "*" / "?" in the path comes escaped)
                if a == "**" or (a == "*" and c != "/"):
                    row[j] = row[j + 1]
                elif a == "?":
                    row[j] = c != "/" and below[j + 1]
                else:
                    row[j] = a == c and below[j + 1]
    return go[0][0]


def _literal(path: str) -> list[str]:
    return ["\\" + ch if ch in "*?" else ch for ch in path]


def children_allowed(folder: str, patterns: list[str]) -> bool:
    """Some pattern allows every name directly inside `folder` (listing it)."""
    q = _literal(folder.rstrip("/") + "/") + ["?", "*"]
    return any(_covers(_tokens(p), q) for p in patterns)


def tree_allowed(folder: str, patterns: list[str]) -> bool:
    """Some pattern allows every path at any depth below `folder` (deleting it, chmod -R)."""
    q = _literal(folder.rstrip("/") + "/") + ["?", "**"]
    return any(_covers(_tokens(p), q) for p in patterns)


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def name_allowed(name: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(name, p) for p in patterns)


STORE_VERSION = 2  # 2: `god` no longer implies every engine


class ProfileStore:
    def __init__(self) -> None:
        self.profiles: dict[str, Profile] = {}
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(STORE, encoding="utf-8") as f:
                known = Profile.__dataclass_fields__
                data = json.load(f)
                for raw in data.get("profiles", []):
                    if data.get("version", 1) < 2 and raw.get("god"):
                        raw["allEngines"] = True  # "everything" used to mean every engine; keep what such a profile had
                    if "engines" not in raw and raw.get("engine"):  # written before profiles could span engines
                        raw["engines"] = [raw["engine"]]
                    if "confirm" not in raw and "confirmRisky" in raw:
                        raw["confirm"] = "all" if raw["confirmRisky"] else "none"
                    p = Profile(**{k: v for k, v in raw.items() if k in known})
                    self.profiles[p.id] = p
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as e:
            keep_unreadable(STORE, e)

    def _save(self) -> None:
        write_json(STORE, {"version": STORE_VERSION, "profiles": [asdict(p) for p in self.profiles.values()]}, mode=0o600, indent=1)

    def list(self) -> list[Profile]:
        self._load()
        return sorted(self.profiles.values(), key=lambda p: p.name.lower())

    def get(self, pid: str) -> Profile | None:
        self._load()
        return self.profiles.get(pid)

    def _apply(self, p: Profile, data: dict) -> None:
        if "name" in data:
            p.name = (data["name"] or "").strip()[:60] or "Unnamed"
        if "enabled" in data:
            p.enabled = bool(data["enabled"])
        if "engines" in data:
            p.engines = list(dict.fromkeys(_clean_list(data["engines"])))
        if "allEngines" in data:
            p.allEngines = bool(data["allEngines"])
        if "mayAsk" in data:
            p.mayAsk = bool(data["mayAsk"])
        if "god" in data:
            p.god = bool(data["god"])
        if "hostMounts" in data:
            p.hostMounts = bool(data["hostMounts"])
        if "uncheckedWrites" in data:
            p.uncheckedWrites = bool(data["uncheckedWrites"])
        if "allContainers" in data:
            p.allContainers = bool(data["allContainers"])
        if "projects" in data:
            p.projects = _entries("projects", data["projects"])
        if "containers" in data:
            p.containers = _entries("containers", data["containers"])
        if "actions" in data:
            p.actions = [a for a in ACTIONS if a in (data["actions"] or [])]
        if "filePaths" in data:
            paths = _clean_list(data["filePaths"])
            bad = [x for x in paths if not x.startswith("/")]
            if bad:
                raise ValueError(f"File paths must be absolute (start with /): {bad[0]}")
            p.filePaths = _entries("filePaths", paths)
        if "showEnv" in data:
            p.showEnv = bool(data["showEnv"])
        if "maxLogLines" in data:
            try:
                lines = int(data["maxLogLines"] or 500)
            except (TypeError, ValueError):
                raise ValueError("maxLogLines must be a number") from None
            p.maxLogLines = max(10, min(MAX_LOG_LINES, lines))
        if "auth" in data:
            if data["auth"] not in AUTH_MODES:
                raise ValueError("auth must be approval or token")
            p.auth = data["auth"]
        if "confirm" in data:
            if data["confirm"] not in CONFIRM_MODES:
                raise ValueError("confirm must be all, destructive or none")
            p.confirm = data["confirm"]
        if "scriptConfirm" in data:
            p.scriptConfirm = bool(data["scriptConfirm"])
        if "scriptWrites" in data:
            if data["scriptWrites"] not in SCRIPT_WRITES:
                raise ValueError("scriptWrites must be plan, kind or each")
            p.scriptWrites = data["scriptWrites"]
        if "trust" in data:
            if data["trust"] not in ("none", "always", *TRUST_SECONDS):
                raise ValueError("Unknown trust period")
            p.trust(data["trust"])

    def _new_token(self, p: Profile) -> str:
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        p.tokenHash = _hash(token)
        p.tokenHint = token[-4:]
        return token

    def _sync_token(self, p: Profile) -> str | None:
        """Token-mode profiles have a token, the others none. Returns a newly made token."""
        if p.auth == "token":
            p.trust("none")
            return None if p.tokenHash else self._new_token(p)
        p.tokenHash, p.tokenHint = "", ""
        return None

    def create(self, data: dict) -> tuple[Profile, str | None]:
        self._load()
        p = Profile(id=secrets.token_hex(6), name="")
        self._apply(p, {"name": "", **data})
        token = self._sync_token(p)
        self.profiles[p.id] = p
        self._save()
        return p, token

    def update(self, pid: str, data: dict, was: dict | None = None) -> tuple[Profile, str | None]:
        """`was`: the values the user saw when they changed these settings. If one isn't what is stored
        now (more access granted, or taken away, meanwhile), nothing is saved: ChangedMeanwhile."""
        p = self.get(pid)
        if p is None:
            raise KeyError(pid)
        for key, seen in (was or {}).items():
            now = getattr(p, key, None)
            if sorted(now) != sorted(seen or []) if isinstance(now, list) else now != seen:
                raise ChangedMeanwhile("This connection was changed after you opened it, so nothing was saved.")
        # Built on a copy: _apply sets one field at a time and may refuse a later one, which must not
        # leave the earlier ones (god, actions, …) in effect. The stored object keeps its identity.
        draft = replace(p)
        self._apply(draft, data)
        token = self._sync_token(draft)
        vars(p).update(vars(draft))
        self._save()
        return p, token

    def regenerate(self, pid: str) -> tuple[Profile, str]:
        p = self.get(pid)
        if p is None:
            raise KeyError(pid)
        if p.auth != "token":
            raise ValueError("This connection doesn't use a token")
        token = self._new_token(p)
        self._save()
        return p, token

    def save(self) -> None:
        self._save()

    def delete(self, pid: str) -> None:
        self._load()
        if self.profiles.pop(pid, None) is not None:
            self._save()

    def add_grant(self, pid: str, grant: dict) -> None:
        """Make a grant part of the stored profile."""
        p = self.get(pid)
        if p is None:
            raise KeyError(pid)
        wider = p.with_grant(grant)
        p.actions, p.containers, p.projects, p.filePaths, p.showEnv = wider.actions, wider.containers, wider.projects, wider.filePaths, wider.showEnv
        p.engines = [e for e in wider.engines if e == LOCAL_ID or e in engines.registry.engines]
        self._save()

    def forget_engine(self, engine_id: str) -> None:
        """An engine was removed: drop it from the profiles; one left without any engine goes too."""
        self._load()
        touched = [p for p in self.profiles.values() if engine_id in p.engines]
        for p in touched:
            p.engines = [e for e in p.engines if e != engine_id]
        gone = [p.id for p in touched if not p.engines and not p.allEngines]
        if touched and not gone:
            self._save()
        for pid in gone:
            del self.profiles[pid]
        if gone:
            self._save()

    def authenticate(self, token: str) -> Profile | None:
        self._load()
        if not token.startswith(TOKEN_PREFIX):
            return None
        digest = _hash(token)
        found = None
        for p in self.profiles.values():  # no early exit: constant work per attempt
            if secrets.compare_digest(digest, p.tokenHash):
                found = p
        return found if found and found.enabled and found.auth == "token" else None

    def by_id(self, pid: str) -> Profile | None:
        """An approval-mode profile named by the client (no secret involved)."""
        p = self.get(pid)
        return p if p and p.enabled and p.auth == "approval" else None

    def touch(self, p: Profile) -> None:
        now = time.time()
        stale = p.lastUsedAt is None or now - p.lastUsedAt > 60
        p.lastUsedAt = now
        if stale:  # the file doesn't need every call
            self._save()


profiles = ProfileStore()


# ---- approvals -----------------------------------------------------------------------------------------


def session_code(session: str) -> str:
    """Short code shown both to the assistant and in Pierside's prompt, so the user can match them."""
    return base64.b32encode(hashlib.sha256(session.encode()).digest())[:4].decode()


def merge_grants(a: dict, b: dict) -> dict:
    out: dict = {k: list(dict.fromkeys([*(a.get(k) or []), *(b.get(k) or [])])) for k in ("actions", "containers", "projects", "filePaths", "engines")}
    out["showEnv"] = bool(a.get("showEnv") or b.get("showEnv"))
    return out


def _notify(action: str) -> None:
    """Tell open Pierside windows at once (over their live channel) that something here changed."""
    from app.services.hub import hub  # late import: the hub pulls in the container services

    hub.broadcast({"type": "event", "event": {"type": "mcp", "action": action, "id": "", "name": ""}})


def _record_question(req: dict, what: str, answered_in: str | None = None) -> None:
    """An approval question in the notification center: one nobody answered in time (unread), one the
    user denied, or one answered somewhere else than in Pierside (both read)."""
    from app.services.notifications import notifications  # late: keeps this module importable alone

    about = {
        "session": f"start a session (code {req.get('code')})",
        "access": "get more access",
        "script": "run a script",
        "plan": "make the changes a script planned",
    }.get(req["kind"]) or f"call {req['tool']}" + (f" on {req['target']}" if req.get("target") else "")
    who = f'"{req["profile"]}"' + (f" (via {req['via']})" if req.get("via") else "")
    try:
        if what == "expired":
            notifications.add("ai", "warning", "AI request went unanswered", f"{who} asked to {about}; nobody answered in time.", link={"route": ["access"]})
        elif what == "denied":
            notifications.add("ai", "info", "AI request denied", f"{who} asked to {about}; denied.", link={"route": ["access"]}, read=True)
        else:
            notifications.add("ai", "info", f"Answered in {answered_in}", f"{who} asked to {about}; answered: {req.get('decision')}.", link={"route": ["access"]}, read=True)
    except Exception as e:  # never fail an answer over its record
        log.debug("cannot record the approval question: %s", e)


class StaleQuestion(Exception):
    """The question was replaced (or isn't the one answered): nothing was decided."""


class Approvals:
    """Sessions the user allowed, and questions waiting for an answer in the UI (memory only)."""

    def __init__(self) -> None:
        self._sessions: dict[str, tuple[str, float]] = {}  # session id -> (profile id, when)
        self._pending: dict[str, dict] = {}
        # More access the user allowed for one session only: session id -> (profile id, grant).
        # A grant is {"actions", "containers", "projects", "filePaths", "engines": lists, "showEnv": bool}.
        self._grants: dict[str, tuple[str, dict]] = {}
        self._refused: dict[str, float] = {}  # session id -> when the user last refused more access
        self._withdrawn: set[str] = set()  # sessions whose session-only grants an edit of the connection dropped

    def grant(self, profile: Profile, session: str) -> dict:
        entry = self._grants.get(session)
        return entry[1] if entry and entry[0] == profile.id else {}

    def effective(self, profile: Profile, session: str) -> Profile:
        """The profile as it applies to this session: with what the user allowed it on top."""
        return profile.with_grant(self.grant(profile, session))

    def refused_ago(self, session: str) -> float | None:
        when = self._refused.get(session)
        return time.time() - when if when is not None else None

    def session_ok(self, profile: Profile, session: str) -> bool:
        if profile.trusted():
            return True
        entry = self._sessions.get(session)
        return bool(entry) and entry[0] == profile.id

    def forget_grants(self, pid: str) -> int:
        """Drop what sessions of this profile were granted for the session only (the profile changed).
        Returns how many sessions lost something; those are remembered so connection_info can tell the
        assistant (`withdrawn`) until it is granted something again."""
        dropped = [s for s, v in self._grants.items() if v[0] == pid and any(v[1].values())]
        self._grants = {s: v for s, v in self._grants.items() if v[0] != pid}
        if len(self._withdrawn) > 500:
            self._withdrawn.clear()
        self._withdrawn.update(dropped)
        return len(dropped)

    def withdrawn(self, session: str) -> bool:
        """Whether this session's grants were dropped when its connection was edited (and nothing granted since)."""
        return session in self._withdrawn

    def forget_profile(self, pid: str) -> None:
        self._sessions = {s: v for s, v in self._sessions.items() if v[0] != pid}
        self._grants = {s: v for s, v in self._grants.items() if v[0] != pid}
        for req in [r for r in self._pending.values() if r["profileId"] == pid]:
            self._answer(req, "deny")

    def pending(self) -> list[dict]:
        self._expire()
        return [{k: v for k, v in r.items() if k != "event"} for r in sorted(self._pending.values(), key=lambda r: r["createdAt"])]

    def _expire(self) -> None:
        # A session question outlives the call that raised it, so a slow answer still counts when the
        # assistant tries again. A question about one call ends with that call (see ask()).
        now = time.time()
        for key in [k for k, r in self._pending.items() if r["kind"] in ("session", "access") and now - r["createdAt"] > SESSION_QUESTION_S]:
            _record_question(self._pending.pop(key), "expired")

    def _answer(self, req: dict, decision: str) -> None:
        req["decision"] = decision
        req["event"].set()
        self._pending.pop(req["id"], None)
        _notify("answered")

    def decide(self, rid: str, decision: str, created_at: float | None = None, answered_in: str | None = None) -> None:
        """Answer a question. `created_at` names the question the user saw: a session's access question
        can be replaced by a newer one under the same id, and an answer must never apply to a question
        the user hasn't seen (StaleQuestion)."""
        self._expire()
        req = self._pending.get(rid)
        if req is None:
            raise KeyError(rid)
        if created_at is None or abs(req["createdAt"] - created_at) > 1e-6:
            raise StaleQuestion(rid)
        allowed = {
            "call": ("deny", "allow", "allow_kind") if req.get("kindOption") else ("deny", "allow"),
            "script": ("deny", "allow"),
            "plan": ("deny", "allow"),
            "access": ("deny", "deny_pause", "session", "permanent"),
        }.get(req["kind"], ("deny", "once", "always", *TRUST_SECONDS))
        if decision not in allowed:
            raise ValueError("Unknown answer")
        if req["kind"] == "access":
            if decision == "deny":
                pass
            elif decision == "deny_pause":  # and the session can't ask again for a while
                self._refused[req["session"]] = time.time()
            elif decision == "permanent":
                profiles.add_grant(req["profileId"], req["grant"])
            else:
                if len(self._grants) > 500:  # like _sessions: nothing reports a session closed
                    for old in list(self._grants)[:250]:
                        del self._grants[old]
                profile = profiles.get(req["profileId"])
                if profile is None:
                    raise KeyError(rid)
                self._grants[req["session"]] = (profile.id, merge_grants(self.grant(profile, req["session"]), req["grant"]))
                self._withdrawn.discard(req["session"])
        if req["kind"] == "session" and decision != "deny":
            if len(self._sessions) > 500:  # sessions are never reported closed; keep the newest
                for old in sorted(self._sessions, key=lambda x: self._sessions[x][1])[:250]:
                    del self._sessions[old]
            self._sessions[req["session"]] = (req["profileId"], time.time())
            profile = profiles.get(req["profileId"])
            if profile and decision != "once":
                profile.trust(decision)
                profiles.save()
        self._answer(req, decision)
        if decision in ("deny", "deny_pause"):
            _record_question(req, "denied")
        elif answered_in:
            _record_question(req, "answered", answered_in)

    async def ask(
        self,
        profile: Profile,
        session: str,
        kind: str,
        tool: str,
        target: str,
        detail: str,
        grant: dict | None = None,
        items: list[str] | None = None,
        *,
        also: list[str] | None = None,
        asked: mcp_question.Asked | None = None,
        contents: dict | None = None,
        meant=None,
        script: str = "",
        via: str | None = None,
        kind_option: bool = False,
        wait: float | None = None,
    ) -> str:
        """Put a question to the user and wait for the answer: the decision, or "timeout".
        kind: session (may this session use the connection), call (may this call run), access (may the
        session have `grant` on top; `items` describes it for the prompt), script (may this script run;
        `script` is its code), plan (may a script make the changes in `items`; `also`: the changes it
        makes too, which the confirm setting doesn't ask about, each shown whole).
        asked: a call's arguments (mcp_question). contents: {"items": [...], "also": [...]}, the file content
        each of those plan lines writes, or None ("hidden": one of the changes has something that can't be
        seen; their lines come with it written out). Everything the assistant wrote is stored as it can be
        seen (mcp_question.visible), so no place that draws a question has to think of it.
        meant: the container the call names (mcp_tools.Meant), for its id, image, age and earlier name.
        A call from a script names it (`via`); `kind_option` offers the answer "allow_kind" (the rest
        of this tool's calls in that run). `wait`: at most this long instead of APPROVAL_WAIT_S.
        A question about one call, script or plan ends with the wait (timed out or cancelled), so a late
        answer never lets anything run."""
        self._expire()
        key = f"{kind}:{session}" if kind in ("session", "access") else f"call:{secrets.token_hex(6)}"
        req = self._pending.get(key)
        if req is not None and kind == "access" and req["grant"] != grant:
            # One request per session: a different one replaces the one still waiting.
            self._pending.pop(key)
            req["event"].set()
            req = None
        # The first call of a new session returns quickly, so that the assistant can show the user the
        # code to compare before they answer; the question stays open and later calls wait longer.
        limit = SESSION_FIRST_WAIT_S if kind == "session" and req is None else APPROVAL_WAIT_S
        if wait is not None:
            limit = max(0.0, min(limit, wait))
        if req is None:
            unseen = asked.hidden if asked else False

            def seen(text: str, line: bool = True) -> str:
                nonlocal unseen
                out, hidden = (mcp_question.one_line if line else mcp_question.visible)(text)
                unseen = unseen or hidden
                return out

            short, long = asked.short() if asked else (seen(detail, False), False)
            contents = contents or {}
            unseen = unseen or bool(contents.get("hidden"))
            req = {"id": key, "kind": kind, "profileId": profile.id, "profile": profile.name, "session": session, "code": session_code(session),
                   "tool": tool, "target": seen(target), "detail": short, "long": long or len(target) > SHORT_TARGET, "fields": asked.fields if asked else None, "grant": grant,
                   "items": [seen(x) for x in items or []], "also": [seen(x) for x in also or []], "itemContents": contents.get("items") or [], "alsoContents": contents.get("also") or [],
                   "script": seen(script, False), "hidden": unseen, "about": meant.about if meant else "", "warning": meant.warning if meant else "", "via": via,
                   "kindOption": kind_option, "createdAt": time.time(), "decision": None, "event": asyncio.Event()}
            self._pending[key] = req
            _notify("request")  # the prompt appears without waiting for the UI's next check
        try:
            await asyncio.wait_for(req["event"].wait(), limit)
        except asyncio.TimeoutError:
            pass
        finally:
            # Timed out, or the waiting call was cancelled: a late "allow" must not run anything.
            if req["decision"] is None and kind not in ("session", "access") and self._pending.pop(key, None) is not None:
                _notify("expired")
                _record_question(req, "expired")
        return req["decision"] or "timeout"


approvals = Approvals()


# ---- engine connections ------------------------------------------------------------------------------

IDLE_CLOSE_S = 600

# A request path that walks out of where it was meant to go: a name from an assistant put into a path
# (`networks/{name}`) as `../volumes/x` would reach another endpoint, since the URL is normalised.
# Pierside's own paths never contain these, so anything like it came from an argument.
_UNSAFE_PATH = re.compile(r"(^|/)\.\.?(/|$)|[?#%\\\s\x00-\x1f\x7f]")


class UnsafePath(ValueError):
    """A Docker API path built from an argument that isn't a plain name (see GuardedDocker)."""


class GuardedDocker(aiodocker.Docker):
    """The Docker client of AI access (and background watching): refuses any request whose path has a
    `.` / `..` segment, a query or fragment marker, an escape or white space. Every request, also those
    of aiodocker's sub-APIs, is built through _canonicalize_url."""

    def _canonicalize_url(self, path, *, versioned_api: bool = True):
        text = str(path)
        if _UNSAFE_PATH.search(text):
            raise UnsafePath(f"{text!r} isn't a valid name here")
        return super()._canonicalize_url(path, versioned_api=versioned_api)


@dataclass(eq=False)
class _Conn:
    """One engine connection of a pool: its client, its tunnel (None for the local engine), when it was
    last used, and how much work still runs on it (holds)."""

    engine_id: str
    docker: aiodocker.Docker
    tunnel: Tunnel | None
    used: float
    holds: int = 0
    retired: bool = False  # replaced (dropped) while held: closed when the last hold ends


class EngineClients:
    """Docker clients per engine, independent of the engine the UI has active: for MCP calls, and
    (a second pool, never closed for idleness) for watching engines in the background (watch.py).

    Work that still runs on a client (a call, a pull or Compose run left going in the background) holds
    it (`hold` / `release`): a drop after another call's failure then only retires it (the next `get`
    connects anew; the held one is closed when its last hold ends), and idleness never closes it.
    `close` (engine removed) and `shutdown` close regardless."""

    def __init__(self, purpose: str = "mcp", idle_close_s: float | None = IDLE_CLOSE_S) -> None:
        self._open: dict[str, _Conn] = {}
        self._retired: list[_Conn] = []
        # One lock per engine: connecting to an unreachable server (seconds) mustn't hold up the others.
        self._locks: dict[str, asyncio.Lock] = {}
        self._purpose = purpose
        self._idle_close_s = idle_close_s

    def _lock(self, engine_id: str) -> asyncio.Lock:
        return self._locks.setdefault(engine_id, asyncio.Lock())

    def hold(self, docker: aiodocker.Docker | None) -> _Conn | None:
        """Keep the connection of this client open while work runs on it (no await: nothing can close it
        in between). Give the result to release() when the work ends. None if the client isn't open
        any more (the work then fails on its own)."""
        conn = self._conn_of(docker)
        if conn is not None:
            conn.holds += 1
        return conn

    def _conn_of(self, docker: aiodocker.Docker | None) -> _Conn | None:
        """The open or retired connection of this client; None once it is closed."""
        if docker is None:
            return None
        return next((c for c in (*self._open.values(), *self._retired) if c.docker is docker), None)

    async def release(self, conn: _Conn | None) -> None:
        if conn is None or conn.holds <= 0:
            return
        conn.holds -= 1
        conn.used = time.monotonic()
        if conn.holds == 0 and conn.retired and conn in self._retired:
            self._retired.remove(conn)
            await self._shut(conn)

    async def get(self, engine_id: str) -> aiodocker.Docker:
        await self._close_idle(keep=engine_id)  # outside this engine's lock: never two locks at once
        async with self._lock(engine_id):
            entry = self._open.get(engine_id)
            if entry:
                entry.used = time.monotonic()
                return entry.docker
            if engine_id == LOCAL_ID:
                docker, tunnel = GuardedDocker(url=LOCAL_URL, timeout=CLIENT_TIMEOUT), None
            else:
                cfg = engines.registry.engines.get(engine_id)
                if cfg is None:
                    raise EngineError("The engine this connection was set up for no longer exists in Pierside")
                engines.credentials(cfg)  # signed out: NeedsSignIn now, without a tunnel or a login attempt
                tunnel = Tunnel(cfg, patient=self._purpose == "mcp")  # its pulls and Compose runs go on in the background
                # Separate from the UI's tunnel, and from a retired one of this pool still held by work
                # (its stop() unlinks its own socket file, which mustn't be the new tunnel's).
                tunnel.path = os.path.join(SOCK_DIR, f"{cfg.id}-{self._purpose}-{secrets.token_hex(4)}.sock")
                try:
                    await tunnel.start()
                except BaseException:  # a cancelled start too, or the SSH connection would stay open
                    await asyncio.shield(tunnel.stop())
                    raise
                docker = GuardedDocker(url=tunnel.url, timeout=CLIENT_TIMEOUT)
            self._open[engine_id] = _Conn(engine_id, docker, tunnel, time.monotonic())
            return docker

    async def ssh(self, engine_id: str, docker: aiodocker.Docker | None = None):
        """The SSH connection behind an engine's client, to run commands on the server itself. With
        `docker`: behind that client (the one the caller holds), never a newer one that nothing holds,
        which another call's failure could close in the middle of the command (a Compose run)."""
        if docker is None:
            await self.get(engine_id)
            conn = self._open.get(engine_id)
        else:
            conn = self._conn_of(docker)
        if conn is None:
            raise EngineError("The connection to the engine was closed; try again")
        tunnel = conn.tunnel
        if tunnel is None:
            raise EngineError("The local engine has no server to connect to")
        ssh = await tunnel._connection()
        if tunnel.server is None:
            # Stopped while we waited: _connection reopened SSH on a tunnel nobody will stop again.
            ssh.close()
            raise EngineError("The connection to the engine was closed; try again")
        return ssh

    def reset_failure(self, engine_id: str) -> None:
        """The user signed in to the engine: its tunnels here try again at once instead of answering
        with their last failure."""
        for conn in (self._open.get(engine_id), *(c for c in self._retired if c.engine_id == engine_id)):
            if conn is not None and conn.tunnel is not None:
                conn.tunnel.last_error, conn.tunnel.signed_out = None, False

    async def drop(self, engine_id: str) -> None:
        """Forget a connection that failed, so the next call reconnects. Work still running on it keeps
        it until that work ends."""
        async with self._lock(engine_id):
            entry = self._open.pop(engine_id, None)
            if entry is None:
                return
            if entry.holds:
                entry.retired = True
                self._retired.append(entry)
            else:
                await self._shut(entry)

    async def close(self, engine_id: str) -> None:
        """Close an engine's connections that are no longer needed (not watched, not looked at, removed),
        also those work still runs on."""
        async with self._lock(engine_id):
            entries = [c for c in self._retired if c.engine_id == engine_id]
            self._retired = [c for c in self._retired if c.engine_id != engine_id]
            entry = self._open.pop(engine_id, None)
            if entry is not None:
                entries.append(entry)
            for entry in entries:
                await self._shut(entry)

    @staticmethod
    async def _shut(entry: _Conn) -> None:
        try:
            await entry.docker.close()
        finally:
            if entry.tunnel:
                await entry.tunnel.stop()

    async def _close_idle(self, keep: str) -> None:
        if self._idle_close_s is None:
            return

        def idle(c: _Conn | None) -> bool:
            return c is not None and not c.holds and time.monotonic() - c.used > self._idle_close_s

        for engine_id in [e for e, c in self._open.items() if e != keep and idle(c)]:
            async with self._lock(engine_id):
                entry = self._open.get(engine_id)
                if idle(entry):  # not used meanwhile
                    del self._open[engine_id]
                    await self._shut(entry)

    async def shutdown(self) -> None:
        for engine_id in {*self._open, *(c.engine_id for c in self._retired)}:
            await self.close(engine_id)


clients = EngineClients()


# ---- activity ----------------------------------------------------------------------------------------

_activity: deque[dict] = deque(maxlen=1000)  # a script can make hundreds of calls; each is listed


TARGET_CHARS = 500  # of what a call was about, in the list: the assistant chooses it


def short_target(target: str) -> str:
    return target if len(target) <= TARGET_CHARS else target[: TARGET_CHARS - 1] + "…"


def begin(profile: Profile, tool: str, target: str, via: str | None = None) -> dict:
    """A call has arrived: list it as running. Finish it with record(). Kept in memory only (newest last).
    `via`: the script that made the call ("script 3fa2"), None for a direct call."""
    row = {"at": time.time(), "profileId": profile.id, "profile": profile.name, "tool": tool, "target": short_target(target), "outcome": "running", "detail": "", "via": via}
    _activity.append(row)
    # Most calls take a few milliseconds; only tell the UI about one that is still going after a moment.
    asyncio.get_running_loop().call_later(0.4, lambda: row["outcome"] in ("running", "waiting") and _notify("activity"))
    return row


def waiting(row: dict, is_waiting: bool) -> None:
    """The call is held until the user answers a question in Pierside (or no longer is)."""
    if row["outcome"] in ("running", "waiting"):
        row["outcome"] = "waiting" if is_waiting else "running"
        _notify("activity")


def record(row: dict, outcome: str, detail: str = "") -> None:
    """The call is over. outcome: ok | denied | error | planned (a script's planning run: recorded, not carried out)."""
    row["outcome"], row["detail"], row["seconds"] = outcome, detail[:200], round(time.time() - row["at"], 1)
    if outcome == "denied":
        log.warning("MCP %s denied %s on %r: %s", row["profile"], row["tool"], row["target"], detail)
    _notify("activity")


def activity() -> list[dict]:
    return list(reversed(_activity))
