"""Export and import of Pierside's settings (About → Export settings… / Import settings…).

Every backend keeps its settings in its own /data volume, so moving from the Rancher extension to the
app, to another local engine (a new backend with a new volume) or to another computer starts from
nothing. An export is one JSON file of the sections the user ticked; an import shows a preview and
merges section by section: what the target has stays unless the user picks Replace for a conflict,
and nothing is deleted there.

Secrets (SSH private keys, passwords, passphrases) are in the file only when the user asks, and then
only inside `secrets`: AES-256-GCM with a key from scrypt over a password of the user's. AI access
token hashes, trust periods, install ids, results and history are never exported.

Engine-keyed settings name engines by id, and ids differ between installs. The file therefore carries
an engine list (`engines`), and an import maps each of its engines onto the target first
(`map_engines`): the local engine onto the local engine, an SSH engine onto the target's engine for
the same server (host, port, user), else onto the engine the import creates (when SSH engines are
imported), else nowhere (its settings are skipped). Every section then applies that one map.

Each section goes through its service's own objects (which cache what they have read), never through
its files behind its back; hostfs.json is read afresh on each use, so it is written here.
"""

import asyncio
import base64
import json
import logging
import os
import secrets as pysecrets
import time
import re
from dataclasses import replace
from typing import Any

from app.services import credentials, hostenv, hostfs, imageupdates, scanner, updates
from app.services.composereg import registry as composereg
from app.services.engines import LOCAL_ID, EngineConfig, engines, key_path, store_key
from app.services.forwards import forwards
from app.services.mcp_access import Profile, profiles
from app.services.store import write_json
from app.services.watch import INTERVALS, watch

log = logging.getLogger("pierside.settingsxfer")

FORMAT = "pierside-settings"
VERSION = 1

# scrypt: 64 MiB, a fraction of a second. A file's own parameters are accepted only within these bounds,
# so a crafted file can't make the backend spend gigabytes or minutes.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**16, 8, 1
SCRYPT_MAX_N = 2**18
MIN_PASSWORD = 8


class TransferError(ValueError):
    """A file or a request that can't be used; the message is for the user."""


class BadPassword(TransferError):
    pass


# id, label, ticked by default
SECTIONS: list[tuple[str, str, bool]] = [
    ("sshEngines", "SSH engines", True),
    ("aiAccess", "AI access connections", True),
    ("commands", "Terminal commands", True),
    ("compose", "Compose projects", True),
    ("alerts", "Alerts and Engines at a glance", True),
    ("scanner", "Scanner source", True),
    ("general", "Update checks and registry logins", True),
    ("serverAccess", "Server files and root terminal access", False),
    ("forwards", "Port forwards", False),
    ("viewPrefs", "View preferences", False),  # carried for the UI, which reads and applies them
]
LABELS = {sid: label for sid, label, _ in SECTIONS}
DEFAULTS = {sid: default for sid, _, default in SECTIONS}
COLOR = re.compile(r"#[0-9a-fA-F]{6}")
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")  # an engine id is a file name (keys/<id>.key): a file's own id only if it is plain
ENGINE_FIELDS = ("name", "host", "port", "user", "socketPath", "mode", "publicHost", "hostKey", "color")
PROFILE_FIELDS = (
    "name", "enabled", "auth", "confirm", "mayAsk", "scriptConfirm", "scriptWrites", "god", "hostMounts", "uncheckedWrites",
    "allEngines", "engines", "allContainers", "projects", "containers", "actions", "filePaths", "showEnv", "maxLogLines",
)  # fmt: skip

_lock = asyncio.Lock()


# ---- secrets ------------------------------------------------------------------------------------------


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _unb64(s: Any) -> bytes:
    if not isinstance(s, str):
        raise TransferError("The file's secrets are damaged.")
    try:
        return base64.b64decode(s, validate=True)
    except ValueError:
        raise TransferError("The file's secrets are damaged.") from None


def _key(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt  # late: `import app.main` stays without cryptography

    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password.encode("utf-8"))


def seal(data: dict, password: str) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt, nonce = os.urandom(16), os.urandom(12)
    key = _key(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    sealed = AESGCM(key).encrypt(nonce, json.dumps(data).encode(), FORMAT.encode())
    return {"kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "salt": _b64(salt), "cipher": "aes-256-gcm", "nonce": _b64(nonce), "data": _b64(sealed)}


def unseal(blob: Any, password: str) -> dict:
    if not isinstance(blob, dict) or blob.get("kdf") != "scrypt" or blob.get("cipher") != "aes-256-gcm":
        raise TransferError("The file's secrets are in a form this version of Pierside doesn't know.")
    n, r, p = blob.get("n"), blob.get("r"), blob.get("p")
    if not all(isinstance(x, int) for x in (n, r, p)) or not (2**10 <= n <= SCRYPT_MAX_N and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4):
        raise TransferError("The file's secrets are damaged.")
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = _key(password, _unb64(blob.get("salt")), n, r, p)
    try:
        plain = AESGCM(key).decrypt(_unb64(blob.get("nonce")), _unb64(blob.get("data")), FORMAT.encode())
    except (InvalidTag, ValueError):
        raise BadPassword("Wrong password: the keys and passwords in this file can't be opened with it.") from None
    try:
        out = json.loads(plain)
    except ValueError:
        raise TransferError("The file's secrets are damaged.") from None
    if not isinstance(out, dict):
        raise TransferError("The file's secrets are damaged.")
    return out


# ---- what there is ------------------------------------------------------------------------------------


def _known_engines() -> set[str]:
    return {LOCAL_ID, *engines.registry.engines}


def _commands() -> list[dict]:
    from app.routers.commands import _read  # late: a router module

    return _read()


def _own_profiles() -> list[Profile]:
    return profiles.list()


def _view_count(prefs: Any) -> int:
    return len(prefs) if isinstance(prefs, dict) else 0


def counts() -> list[dict]:
    """What this backend has, per section, for the export dialog. View preferences are the UI's."""
    known = _known_engines()
    composereg._load()
    compose = composereg.data
    access = _server_access(hostfs._load())
    have = {
        "sshEngines": len(engines.registry.engines),
        "aiAccess": len(_own_profiles()),
        "commands": len(_commands()),
        "compose": sum(len(v) for k, v in compose.items() if k in known),
        "alerts": len({*watch.background, *watch.server_alerts, *watch.image_alerts} & known),
        "scanner": len(set(scanner._load()) & known),
        "general": 3,
        "serverAccess": len(access["consent"]) + len(access["rootTerminal"]),
        "forwards": len(forwards.items),
        "viewPrefs": None,
    }
    return [{"id": sid, "label": label, "default": default, "count": have[sid]} for sid, label, default in SECTIONS]


def fresh() -> bool:
    """Nothing set up yet: no SSH engines, AI access connections or commands (the hint to import)."""
    return not engines.registry.engines and not _own_profiles() and not _commands()


def _server_access(data: dict) -> dict:
    known = _known_engines()
    consent = {k: v for k, v in data.items() if k in known and isinstance(v, bool)}
    root = data.get("rootTerminal") if isinstance(data.get("rootTerminal"), dict) else {}
    return {"consent": consent, "rootTerminal": {k: v for k, v in root.items() if k in known and v is True}}


# ---- export -------------------------------------------------------------------------------------------


def _engine_summary(cfg: EngineConfig) -> dict:
    return {"name": cfg.name, "host": cfg.host, "port": cfg.port, "user": cfg.user}


def export(sections: list[str], password: str | None = None, view_prefs: dict | None = None) -> dict:
    unknown = [s for s in sections if s not in LABELS]
    if unknown:
        raise TransferError(f"Unknown section: {unknown[0]}")
    if password is not None and len(password) < MIN_PASSWORD:
        raise TransferError(f"Use a password of at least {MIN_PASSWORD} characters.")
    known = _known_engines()
    reg = engines.registry
    out: dict[str, Any] = {}
    secret: dict[str, dict] = {}
    if "sshEngines" in sections:
        items = []
        for cfg in reg.engines.values():
            item: dict[str, Any] = {"id": cfg.id, **{k: getattr(cfg, k) for k in ENGINE_FIELDS}, "authKind": cfg.authKind}
            if engines.secret_kept(cfg) == "memory":
                item["secretNotSaved"] = True  # kept only until Pierside restarts: never in a file
            items.append(item)
            if password is not None:
                s: dict[str, str] = {}
                if cfg.hasKey:
                    try:
                        with open(key_path(cfg.id), encoding="utf-8") as f:
                            s["key"] = f.read()
                    except OSError as e:
                        log.warning("can't read the key of engine %s: %s", cfg.id, e)
                if cfg.password:
                    s["password"] = cfg.password
                if cfg.passphrase:
                    s["passphrase"] = cfg.passphrase
                if s:
                    secret[cfg.id] = s
        out["sshEngines"] = {"engines": items, "localColor": reg.local_color}
    if "aiAccess" in sections:
        out["aiAccess"] = [{"id": p.id, **{k: getattr(p, k) for k in PROFILE_FIELDS}} for p in _own_profiles()]
    if "commands" in sections:
        out["commands"] = _commands()
    if "compose" in sections:
        composereg._load()
        out["compose"] = {
            "keepRemoved": composereg.keep_removed,
            "engines": {
                eid: {name: {"configFiles": e.get("configFiles") or [], "workingDir": e.get("workingDir") or "", "options": e.get("options") or {}} for name, e in projects.items()}
                for eid, projects in composereg.data.items()
                if eid in known and projects
            },
        }
    if "alerts" in sections:
        out["alerts"] = {
            "interval": watch.interval,
            "background": [e for e in watch.background if e in known],
            "serverAlerts": [e for e in watch.server_alerts if e in known],
            "imageUpdateAlerts": [e for e in watch.image_alerts if e in known],
        }
    if "scanner" in sections:
        out["scanner"] = {"engines": {eid: dict(s) for eid, s in scanner._load().items() if eid in known}}
    if "general" in sections:
        out["general"] = {"updateCheck": updates.check_enabled(), "imageUpdateChecks": imageupdates.enabled(), "useLogins": credentials.use_logins()}
    if "serverAccess" in sections:
        out["serverAccess"] = _server_access(hostfs._load())
    if "forwards" in sections:
        items = []
        for f in forwards.items.values():
            item = {"kind": f["kind"], "hostPort": f["hostPort"], "targetPort": f["targetPort"], "target": {"name": f["target"]["name"]}}
            if f["kind"] == "remote":
                r = f["remote"]
                item["remote"] = {"engineId": r["engineId"], "host": r["host"], "port": r["port"]}
            items.append(item)
        out["forwards"] = items
    if "viewPrefs" in sections:
        out["viewPrefs"] = view_prefs if isinstance(view_prefs, dict) else {}
    file: dict[str, Any] = {
        "format": FORMAT,
        "version": VERSION,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pierside": updates.VERSION,
        "source": {"host": hostenv.current_host(), "localEngine": hostenv.local_engine(), "localEngineName": hostenv.local_engine_name()},
        "engines": {LOCAL_ID: {"name": hostenv.local_engine_name()}, **{cfg.id: _engine_summary(cfg) for cfg in reg.engines.values()}},
        "sections": out,
    }
    if password is not None:
        file["secrets"] = seal(secret, password)
    return file


# ---- reading a file -----------------------------------------------------------------------------------


def _parse(file: Any) -> dict:
    if not isinstance(file, dict) or file.get("format") != FORMAT:
        raise TransferError("This isn't a Pierside settings file.")
    version = file.get("version")
    if not isinstance(version, int):
        raise TransferError("This isn't a Pierside settings file.")
    if version > VERSION:
        raise TransferError(f"This file was made by a newer Pierside ({file.get('pierside') or 'unknown version'}); update Pierside to import it.")
    if not isinstance(file.get("sections"), dict) or not isinstance(file.get("engines"), dict):
        raise TransferError("The settings file is damaged: sections or engines are missing.")
    for eid, e in file["engines"].items():
        if not isinstance(e, dict):
            raise TransferError("The settings file is damaged: an engine entry isn't an object.")
    return file


def _secrets(file: dict, password: str | None) -> tuple[str, dict]:
    """("none" | "locked" | "unlocked", the secrets by the file's engine id)."""
    if "secrets" not in file:
        return "none", {}
    if not password:
        return "locked", {}
    return "unlocked", unseal(file["secrets"], password)


def _need(cond: bool, what: str) -> None:
    if not cond:
        raise TransferError(f"The settings file is damaged: {what}.")


def _str(v: Any) -> bool:
    return isinstance(v, str)


def _same_server(a: dict, cfg: EngineConfig) -> bool:
    port = a.get("port") or 22
    return str(a.get("host", "")).strip().lower() == cfg.host.strip().lower() and port == cfg.port and str(a.get("user", "")) == cfg.user


def _ssh_entries(file: dict) -> list[dict]:
    section = file["sections"].get("sshEngines")
    if section is None:
        return []
    _need(isinstance(section, dict) and isinstance(section.get("engines"), list), "the SSH engines aren't a list")
    out = []
    for e in section["engines"]:
        _need(isinstance(e, dict) and _str(e.get("id")) and e["id"] and e["id"] != LOCAL_ID, "an SSH engine has no id")
        _need(all(_str(e.get(k)) for k in ("name", "host", "user", "hostKey")) and e["host"].strip() and e["hostKey"].strip(), f"SSH engine {e.get('name')!r} lacks its address or host key")
        _need(isinstance(e.get("port", 22), int) and 0 < e.get("port", 22) < 65536, f"SSH engine {e['name']!r} has no valid port")
        _need(e.get("mode", "socket") in ("socket", "stdio"), f"SSH engine {e['name']!r} has an unknown connection mode")
        _need(all(_str(e.get(k, "")) for k in ("socketPath", "publicHost", "color")), f"SSH engine {e['name']!r} has a field of the wrong kind")
        out.append(e)
    return out


def map_engines(file: dict, with_new: bool) -> dict[str, dict]:
    """The file's engine id -> {"to": target id or None, "how": local|existing|new|skipped, "name", "toName"}."""
    reg = engines.registry
    ssh = {e["id"]: e for e in _ssh_entries(file)}
    taken_ids = set(reg.engines) | {LOCAL_ID}
    taken_names = {c.name.casefold() for c in reg.engines.values()}
    out: dict[str, dict] = {}
    for eid, meta in file["engines"].items():
        name = str(meta.get("name") or eid)
        if eid == LOCAL_ID:
            out[eid] = {"to": LOCAL_ID, "how": "local", "name": name, "toName": hostenv.local_engine_name()}
            continue
        entry = ssh.get(eid) or meta
        match = next((c for c in reg.engines.values() if _same_server(entry, c)), None)
        if match is not None:
            out[eid] = {"to": match.id, "how": "existing", "name": name, "toName": match.name}
        elif with_new and eid in ssh:
            new_id = eid if SAFE_ID.fullmatch(eid) and eid not in taken_ids else pysecrets.token_hex(6)
            taken_ids.add(new_id)
            new_name = name if name.casefold() not in taken_names else f"{name} (imported)"
            taken_names.add(new_name.casefold())
            out[eid] = {"to": new_id, "how": "new", "name": name, "toName": new_name}
        else:
            out[eid] = {"to": None, "how": "skipped", "name": name, "toName": None}
    return out


def _mapped(emap: dict[str, dict], eid: Any) -> str | None:
    m = emap.get(eid) if isinstance(eid, str) else None
    return m["to"] if m else None


# ---- sections: check (preview) and apply ---------------------------------------------------------------
#
# check(data, emap) -> {"count", "conflicts": [{key, label, detail}], "notes": [...]}; raises TransferError
# apply(data, emap, replace: set of conflict keys, secrets) -> {"added", "replaced", "skipped", "failed": [...]}


def _result() -> dict:
    return {"added": 0, "replaced": 0, "skipped": 0, "failed": []}


def _skipped_engines_note(n: int) -> list[str]:
    return [f"{n} {'entry is' if n == 1 else 'entries are'} for SSH engines not imported, and skipped."] if n else []


def _check_ssh(data: Any, emap: dict, file: dict) -> dict:
    items = _ssh_entries(file)
    notes = []
    for e in items:
        m = emap[e["id"]] if e["id"] in emap else None
        if m is None:
            continue
        if m["how"] == "existing":
            notes.append(f"{e['name']}: already here as {m['toName']}; kept as it is.")
        elif m["toName"] != m["name"]:
            notes.append(f"{e['name']}: another engine here has that name, so it is imported as {m['toName']}.")
        if e.get("secretNotSaved") is True and m["how"] != "existing":
            what = "its key's passphrase" if e.get("authKind") == "key" else "its password"
            notes.append(f"{e['name']}: {what} wasn't remembered by Pierside, so it isn't in the file: sign in to it after importing.")
    return {"count": len(items), "conflicts": [], "notes": notes}


def _apply_ssh(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    reg = engines.registry
    for e in data["engines"]:
        m = emap.get(e["id"])
        s = secret.get(e["id"]) if isinstance(secret.get(e["id"]), dict) else {}
        key_text, password, passphrase = (s.get(k) if _str(s.get(k)) else "" for k in ("key", "password", "passphrase"))
        if m is None or m["how"] == "skipped":
            res["skipped"] += 1
            continue
        if m["how"] == "existing":
            cfg = reg.engines[m["to"]]
            # The only thing taken: credentials it lacks (never for one the server refused: no logins
            # with untested credentials there). Saved, since the user put them in the file.
            lacks = engines.sign_in_state(cfg) == "needed" and ((not cfg.hasKey and (key_text or password)) or (cfg.hasKey and key_text))
            if lacks:
                engines.set_credentials(cfg.id, key_text or None, passphrase, password, remember=True)
                res["replaced"] += 1
            else:
                res["skipped"] += 1
            continue
        cfg = EngineConfig(
            id=m["to"],
            name=m["toName"],
            host=e["host"].strip(),
            port=e.get("port", 22),
            user=e["user"],
            socketPath=e.get("socketPath") or "/var/run/docker.sock",
            mode=e.get("mode", "socket"),
            publicHost=e.get("publicHost", ""),
            hostKey=e["hostKey"].strip(),
            color=e.get("color", "").lower() if COLOR.fullmatch(e.get("color", "")) else "",
            passphrase=passphrase,
            password=password,
        )
        engines.add(cfg, key_text or None)  # its secrets saved: the user put them in the file
        if not key_text and not password and e.get("authKind") in ("key", "password"):
            cfg.authKind = e["authKind"]  # the sign-in dialog then asks for the right one
            reg.save()
        res["added"] += 1
    if _str(data.get("localColor")) and COLOR.fullmatch(data["localColor"]) and not reg.local_color:
        engines.update(LOCAL_ID, None, data["localColor"])
    return res


def _profile_engines(p: dict, emap: dict) -> tuple[list[str], int]:
    mapped = [_mapped(emap, e) for e in p.get("engines") or []]
    return list(dict.fromkeys(e for e in mapped if e)), sum(1 for e in mapped if not e)


def _draft_profile(raw: dict, emap: dict) -> tuple[Profile, int]:
    data = {k: raw[k] for k in PROFILE_FIELDS if k in raw}
    eng, lost = _profile_engines(raw, emap)
    data["engines"] = eng
    p = Profile(id=raw["id"], name="")
    try:
        profiles._apply(p, {"name": "", **data})
    except (ValueError, TypeError) as e:
        raise TransferError(f"The AI access connection {raw.get('name')!r} can't be used: {e}") from None
    return p, lost


def _check_ai(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, list), "the AI access connections aren't a list")
    conflicts, notes, lost_all = [], [], 0
    for raw in data:
        _need(isinstance(raw, dict) and _str(raw.get("id")) and SAFE_ID.fullmatch(raw["id"]), "an AI access connection has no valid id")
        p, lost = _draft_profile(raw, emap)
        if not p.engines and not p.allEngines:
            lost_all += 1
            continue
        if lost:
            notes.append(f"{p.name}: {lost} of its engines {'is' if lost == 1 else 'are'} not imported and left out.")
        if p.auth == "token":
            notes.append(f"{p.name}: uses a token, which isn't in the file; make a new one on the AI access page.")
        old = profiles.get(p.id)
        if old is not None:
            conflicts.append({"key": f"aiAccess:{p.id}", "label": p.name, "detail": f"This connection is already here{' as ' + old.name if old.name != p.name else ''}."})
    if lost_all:
        notes.append(f"{lost_all} {'connection is' if lost_all == 1 else 'connections are'} only for SSH engines not imported, and skipped.")
    return {"count": len(data), "conflicts": conflicts, "notes": notes}


def _apply_ai(data: list, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    changed = False
    for raw in data:
        p, _ = _draft_profile(raw, emap)
        if not p.engines and not p.allEngines:
            res["skipped"] += 1
            continue
        old = profiles.get(p.id)
        if old is not None and f"aiAccess:{p.id}" not in chosen:
            res["skipped"] += 1
            continue
        p.tokenHash, p.tokenHint = "", ""
        p.trust("none")
        if old is not None:
            # The stored object keeps its identity (sessions hold it); a token stays only for a token connection.
            keep_hash, keep_hint = (old.tokenHash, old.tokenHint) if p.auth == "token" else ("", "")
            vars(old).update({**vars(replace(p, createdAt=old.createdAt)), "tokenHash": keep_hash, "tokenHint": keep_hint, "lastUsedAt": old.lastUsedAt})
            res["replaced"] += 1
        else:
            profiles.profiles[p.id] = p
            res["added"] += 1
        changed = True
    if changed:
        profiles.save()
    return res


def _command_model():
    from app.routers.commands import MAX_COMMANDS, Command  # late: a router module

    return Command, MAX_COMMANDS


def _clean_commands(data: Any) -> list[dict]:
    Command, _ = _command_model()
    _need(isinstance(data, list), "the commands aren't a list")
    out = []
    for raw in data:
        try:
            c = Command.model_validate(raw)
        except ValueError:
            raise TransferError(f"The settings file is damaged: the command {raw.get('label') if isinstance(raw, dict) else raw!r} isn't valid.") from None
        out.append(c.model_dump())
    return out


def _command_match(c: dict, existing: list[dict]) -> int | None:
    for i, e in enumerate(existing):
        if (c["id"] and e.get("id") == c["id"]) or str(e.get("label", "")).casefold() == c["label"].casefold():
            return i
    return None


def _check_commands(data: Any, emap: dict, file: dict) -> dict:
    items = _clean_commands(data)
    existing = _commands()
    conflicts = []
    for c in items:
        i = _command_match(c, existing)
        if i is not None:
            same = existing[i].get("command") == c["command"] and existing[i].get("scope") == c["scope"] and existing[i].get("run") == c["run"]
            if not same:
                conflicts.append({"key": f"commands:{c['id'] or c['label']}", "label": c["label"], "detail": "A command with this name is already here, with other contents."})
    return {"count": len(items), "conflicts": conflicts, "notes": []}


def _apply_commands(data: list, emap: dict, chosen: set, secret: dict) -> dict:
    from app.routers.commands import COMMANDS_FILE  # late: a router module

    _, max_commands = _command_model()
    res = _result()
    existing = _commands()
    for c in _clean_commands(data):
        i = _command_match(c, existing)
        if i is not None:
            if f"commands:{c['id'] or c['label']}" in chosen:
                existing[i] = {**c, "id": existing[i].get("id") or c["id"] or pysecrets.token_hex(6)}
                res["replaced"] += 1
            else:
                res["skipped"] += 1
            continue
        if len(existing) >= max_commands:
            res["failed"].append(f"{c['label']}: there are {max_commands} commands already.")
            continue
        if not c["id"] or any(e.get("id") == c["id"] for e in existing):
            c["id"] = pysecrets.token_hex(6)
        existing.append(c)
        res["added"] += 1
    if res["added"] or res["replaced"]:
        write_json(COMMANDS_FILE, existing, indent=None)
    return res


def _check_compose(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, dict) and isinstance(data.get("engines", {}), dict), "the Compose projects aren't an object")
    composereg._load()
    conflicts, count, lost = [], 0, 0
    for eid, projects in data.get("engines", {}).items():
        _need(isinstance(projects, dict), "a Compose engine entry isn't an object")
        to = _mapped(emap, eid)
        for name, e in projects.items():
            _need(isinstance(e, dict) and isinstance(e.get("configFiles", []), list) and all(_str(x) for x in e.get("configFiles", [])), f"Compose project {name!r} is damaged")
            count += 1
            if to is None:
                lost += 1
                continue
            old = composereg.data.get(to, {}).get(name)
            if old is not None and (old.get("configFiles") != e.get("configFiles") or old.get("workingDir") != e.get("workingDir") or (old.get("options") or {}) != (e.get("options") or {})):
                where = emap[eid]["toName"]
                conflicts.append({"key": f"compose:{to}:{name}", "label": f"{name} ({where})", "detail": "Already remembered here, with other files or options."})
    if "keepRemoved" in data and bool(data["keepRemoved"]) != composereg.keep_removed:
        conflicts.append(
            {"key": "compose:keepRemoved", "label": "Keep projects whose containers are gone", "detail": f"Here: {'on' if composereg.keep_removed else 'off'}; in the file: {'on' if data['keepRemoved'] else 'off'}."}
        )
    return {"count": count, "conflicts": conflicts, "notes": _skipped_engines_note(lost)}


def _apply_compose(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    composereg._load()
    changed = False
    for eid, projects in data.get("engines", {}).items():
        to = _mapped(emap, eid)
        for name, e in projects.items():
            if to is None:
                res["skipped"] += 1
                continue
            old = composereg.data.get(to, {}).get(name)
            entry = {"configFiles": list(e.get("configFiles") or []), "workingDir": str(e.get("workingDir") or ""), "options": e.get("options") if isinstance(e.get("options"), dict) else {}}
            if old is None:
                # lastSeen 0: remembered without having been seen here (like Open compose file), so it is offered while it is down
                composereg.data.setdefault(to, {})[name] = {**entry, "lastSeen": 0}
                res["added"] += 1
                changed = True
            elif f"compose:{to}:{name}" in chosen:
                old.update(entry)
                res["replaced"] += 1
                changed = True
            else:
                res["skipped"] += 1
    if changed:
        composereg._save()
    if "compose:keepRemoved" in chosen:
        composereg.set_keep_removed(bool(data["keepRemoved"]))
    return res


def _check_alerts(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, dict), "the alert settings aren't an object")
    for k in ("background", "serverAlerts", "imageUpdateAlerts"):
        _need(isinstance(data.get(k, []), list), f"{k} isn't a list")
    ids = [*data.get("background", []), *data.get("serverAlerts", []), *data.get("imageUpdateAlerts", [])]
    conflicts = []
    if data.get("interval") in INTERVALS and data["interval"] != watch.interval:
        conflicts.append({"key": "alerts:interval", "label": "Engines at a glance: how often", "detail": f"Here: every {watch.interval} s; in the file: every {data['interval']} s."})
    lost = sum(1 for e in ids if _mapped(emap, e) is None)
    return {"count": len(set(ids)) + (1 if "interval" in data else 0), "conflicts": conflicts, "notes": _skipped_engines_note(lost)}


def _apply_alerts(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    known = _known_engines()
    ssh = set(engines.registry.engines)

    def turn_on(ids: list, allowed: set) -> dict[str, bool]:
        out = {}
        for e in ids:
            to = _mapped(emap, e)
            if to is None or to not in allowed:
                res["skipped"] += 1
            else:
                out[to] = True
                res["added"] += 1
        return out

    watch.configure(
        data["interval"] if "alerts:interval" in chosen else None,
        turn_on(data.get("background", []), known),
        turn_on(data.get("serverAlerts", []), ssh),
        turn_on(data.get("imageUpdateAlerts", []), known),
    )
    if "alerts:interval" in chosen:
        res["replaced"] += 1
    return res


def _check_scanner(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, dict) and isinstance(data.get("engines", {}), dict), "the scanner settings aren't an object")
    conflicts, lost = [], 0
    for eid, s in data.get("engines", {}).items():
        _need(isinstance(s, dict), "a scanner entry isn't an object")
        try:
            clean = scanner._clean(s)
        except scanner.SettingsError as e:
            raise TransferError(f"The scanner source in the file can't be used: {e}") from None
        to = _mapped(emap, eid)
        if to is None:
            lost += 1
            continue
        own = scanner._load().get(to)
        if own is not None and own != clean:
            conflicts.append({"key": f"scanner:{to}", "label": f"Scanner source of {emap[eid]['toName']}", "detail": "This engine has its own scanner source here already."})
    return {"count": len(data.get("engines", {})), "conflicts": conflicts, "notes": _skipped_engines_note(lost)}


def _apply_scanner(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    for eid, s in data.get("engines", {}).items():
        to = _mapped(emap, eid)
        if to is None:
            res["skipped"] += 1
            continue
        own = scanner._load().get(to)
        if own is None:
            scanner.save_settings(to, s)
            res["added"] += 1
        elif own != scanner._clean(s) and f"scanner:{to}" in chosen:
            scanner.save_settings(to, s)
            res["replaced"] += 1
        else:
            res["skipped"] += 1
    return res


GENERAL = {
    "updateCheck": ("Check for new versions", updates.check_enabled, updates.set_check_enabled),
    "imageUpdateChecks": ("Check registries for newer images", imageupdates.enabled, imageupdates.set_enabled),
    "useLogins": ("Use my docker logins for private registries", credentials.use_logins, credentials.set_use_logins),
}


def _check_general(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, dict), "the general settings aren't an object")
    conflicts = []
    for k, (label, get, _) in GENERAL.items():
        if k in data and bool(data[k]) != get():
            conflicts.append({"key": f"general:{k}", "label": label, "detail": f"Here: {'on' if get() else 'off'}; in the file: {'on' if data[k] else 'off'}."})
    return {"count": sum(1 for k in GENERAL if k in data), "conflicts": conflicts, "notes": []}


def _apply_general(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    for k, (_, get, put) in GENERAL.items():
        if k not in data:
            continue
        if bool(data[k]) == get():
            res["skipped"] += 1
        elif f"general:{k}" in chosen:
            put(bool(data[k]))
            res["replaced"] += 1
        else:
            res["skipped"] += 1
    return res


def _check_server(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, dict) and isinstance(data.get("consent", {}), dict) and isinstance(data.get("rootTerminal", {}), dict), "the server access settings aren't an object")
    here = _server_access(hostfs._load())
    conflicts, lost, count = [], 0, 0
    for kind, label in (("consent", "Server files: use Docker where SSH is denied"), ("rootTerminal", "Root terminal")):
        for eid, v in data.get(kind, {}).items():
            _need(isinstance(v, bool), "a server access entry isn't true or false")
            count += 1
            to = _mapped(emap, eid)
            if to is None:
                lost += 1
            elif to in here[kind] and here[kind][to] != v:
                conflicts.append({"key": f"serverAccess:{kind}:{to}", "label": f"{label} ({emap[eid]['toName']})", "detail": f"Here: {'allowed' if here[kind][to] else 'refused'}; in the file: {'allowed' if v else 'refused'}."})
    return {"count": count, "conflicts": conflicts, "notes": _skipped_engines_note(lost)}


def _apply_server(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    stored = hostfs._load()
    root = stored.get("rootTerminal") if isinstance(stored.get("rootTerminal"), dict) else {}
    for kind in ("consent", "rootTerminal"):
        target = stored if kind == "consent" else root
        for eid, v in data.get(kind, {}).items():
            to = _mapped(emap, eid)
            if to is None:
                res["skipped"] += 1
            elif to not in target:
                target[to] = v
                res["added"] += 1
            elif target[to] != v and f"serverAccess:{kind}:{to}" in chosen:
                target[to] = v
                res["replaced"] += 1
            else:
                res["skipped"] += 1
    stored["rootTerminal"] = root
    write_json(hostfs.STORE, stored, indent=None)
    return res


def _check_forwards(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, list), "the port forwards aren't a list")
    used = {f["hostPort"] for f in forwards.items.values()}
    notes, lost = [], 0
    for f in data:
        _need(
            isinstance(f, dict) and f.get("kind") in ("container", "remote") and isinstance(f.get("hostPort"), int) and isinstance(f.get("targetPort"), int)
            and isinstance(f.get("target"), dict) and _str(f["target"].get("name")),
            "a port forward is damaged",
        )  # fmt: skip
        if f["kind"] == "remote":
            _need(isinstance(f.get("remote"), dict) and _str(f["remote"].get("host")) and isinstance(f["remote"].get("port"), int), "a remote port forward is damaged")
            if _mapped(emap, f["remote"].get("engineId")) is None:
                lost += 1
                continue
        if f["hostPort"] in used:
            notes.append(f"localhost:{f['hostPort']} is forwarded here already, so {f['target']['name']}:{f['targetPort']} is skipped.")
    return {"count": len(data), "conflicts": [], "notes": notes + _skipped_engines_note(lost)}


async def _apply_forwards(data: list, emap: dict, chosen: set, secret: dict) -> dict:
    res = _result()
    for f in data:
        label = f"localhost:{f['hostPort']} → {f['target']['name']}:{f['targetPort']}"
        if any(x["hostPort"] == f["hostPort"] for x in forwards.items.values()):
            res["skipped"] += 1
            continue
        try:
            if f["kind"] == "container":
                await forwards.add_container(f["target"]["name"], f["targetPort"], f["hostPort"])
            else:
                to = _mapped(emap, f["remote"].get("engineId"))
                cfg = engines.registry.engines.get(to or "")
                if cfg is None:
                    res["skipped"] += 1
                    continue
                await forwards._add(
                    {
                        "id": pysecrets.token_hex(6),
                        "kind": "remote",
                        "hostPort": f["hostPort"],
                        "targetPort": f["targetPort"],
                        "target": {"id": f["target"]["name"], "name": f["target"]["name"]},  # looked up by name; the id follows
                        "remote": {"engineId": cfg.id, "engineName": cfg.name, "host": f["remote"]["host"], "port": f["remote"]["port"]},
                        "createdAt": time.time(),
                    }
                )
            res["added"] += 1
        except Exception as e:  # a container that isn't there, a port in use: that forward only
            res["failed"].append(f"{label}: {e or type(e).__name__}")
    return res


def _check_view(data: Any, emap: dict, file: dict) -> dict:
    _need(isinstance(data, dict), "the view preferences aren't an object")
    return {"count": _view_count(data), "conflicts": [], "notes": ["Applied to this view when the import is done; Pierside then reloads."]}


def _apply_view(data: dict, emap: dict, chosen: set, secret: dict) -> dict:
    return {**_result(), "added": _view_count(data)}  # the UI writes them


CHECKS = {
    "sshEngines": _check_ssh,
    "aiAccess": _check_ai,
    "commands": _check_commands,
    "compose": _check_compose,
    "alerts": _check_alerts,
    "scanner": _check_scanner,
    "general": _check_general,
    "serverAccess": _check_server,
    "forwards": _check_forwards,
    "viewPrefs": _check_view,
}
APPLY = {
    "sshEngines": _apply_ssh,
    "aiAccess": _apply_ai,
    "commands": _apply_commands,
    "compose": _apply_compose,
    "alerts": _apply_alerts,
    "scanner": _apply_scanner,
    "general": _apply_general,
    "serverAccess": _apply_server,
    "forwards": _apply_forwards,
    "viewPrefs": _apply_view,
}


# ---- preview and import -------------------------------------------------------------------------------


def preview(file: Any, password: str | None = None, sections: list[str] | None = None) -> dict:
    """What the file holds and what importing it would do. `sections`: the ones the user ticked (None:
    all in the file), which decides whether the file's SSH engines exist for the other sections."""
    file = _parse(file)
    state, _ = _secrets(file, password)
    present = [sid for sid, _, _ in SECTIONS if sid in file["sections"]]
    chosen = present if sections is None else [s for s in sections if s in present]
    emap = map_engines(file, with_new="sshEngines" in chosen)
    out = []
    for sid in present:
        info = CHECKS[sid](file["sections"][sid], emap, file)
        out.append({"id": sid, "label": LABELS[sid], "default": DEFAULTS[sid], **info})
    local = emap.get(LOCAL_ID)
    notes = []
    if local and local["name"] != local["toName"]:
        notes.append(f"Settings for the file's local engine ({local['name']}) go to this local engine ({local['toName']}).")
    return {
        "exportedAt": file.get("exportedAt"),
        "pierside": file.get("pierside"),
        "source": file.get("source") if isinstance(file.get("source"), dict) else {},
        "secrets": state,
        "engines": [{"id": k, **v} for k, v in emap.items()],
        "sections": out,
        "notes": notes,
    }


async def run_import(file: Any, password: str | None, sections: list[str], replace_keys: list[str]) -> dict:
    """Check every chosen section first (nothing is written when one fails), then apply them in order."""
    async with _lock:
        file = _parse(file)
        _, secret = _secrets(file, password)
        chosen = [sid for sid, _, _ in SECTIONS if sid in sections and sid in file["sections"]]
        if not chosen:
            raise TransferError("Choose at least one section to import.")
        emap = map_engines(file, with_new="sshEngines" in chosen)
        for sid in chosen:
            CHECKS[sid](file["sections"][sid], emap, file)
        keys = set(replace_keys)
        results = []
        for sid in chosen:
            try:
                got = APPLY[sid](file["sections"][sid], emap, keys, secret)
                if asyncio.iscoroutine(got):
                    got = await got
            except TransferError:
                raise
            except Exception as e:  # one section's failure must not hide what the others did
                log.exception("importing %s failed", sid)
                got = {**_result(), "failed": [f"{e or type(e).__name__}"]}
            results.append({"id": sid, "label": LABELS[sid], **got})
        summary = _summary(results)
        _record(summary, results)
        return {"sections": results, "summary": summary, "viewPrefs": file["sections"].get("viewPrefs") if "viewPrefs" in chosen else None}


def _summary(results: list[dict]) -> str:
    parts = []
    for r in results:
        bits = [f"{r['added']} added"] if r["added"] else []
        if r["replaced"]:
            bits.append(f"{r['replaced']} replaced")
        if r["skipped"]:
            bits.append(f"{r['skipped']} kept as they were")
        if r["failed"]:
            bits.append(f"{len(r['failed'])} failed")
        parts.append(f"{r['label']}: {', '.join(bits) or 'nothing to change'}")
    return "; ".join(parts) + "."


def _record(summary: str, results: list[dict]) -> None:
    try:
        from app.services.notifications import notifications

        failed = any(r["failed"] for r in results)
        notifications.add("job", "warning" if failed else "success", "Settings imported" + (" with problems" if failed else ""), summary, read=not failed, link={"route": ["about"]})
    except Exception as e:
        log.warning("can't record the import: %s", e)

