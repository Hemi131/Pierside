"""The user's registry logins, for one request at a time (update checks, pulls, the scanner, tag lists).

Pierside keeps no logins of its own. When a registry wants one, this module asks where the engine's
docker CLI keeps them:
  * the local engine: the user's computer. The backend can't read it, so it asks the UI
    (`{type: "event", event: {type: "credentials", requestId, registries}}`), which asks its host
    (host.registryCredentials: the host binary `pierside-mcp-setup credentials get`, reading
    ~/.docker/config.json and its credential helpers) and posts the answer to
    POST /registries/credentials. No UI connected: nobody to ask, the request stays anonymous.
  * an SSH engine: the server, as the SSH user, over that engine's own SSH connection
    (`~/.docker/config.json` and the server's credential helper), like Push and Builds use the
    server's logins.

Answers are held in memory only, never in /data: a login for CRED_TTL_S, "no login" for MISS_TTL_S.
A login the registry refused is dropped and read once more; the same one again counts as refused
(reason authFailed). The switch `useLogins` (About; /data/registries.json, on by default) turns all of
it off. The AI never gets these: MCP tools stay anonymous.
"""

import asyncio
import base64
import binascii
import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from app.services import registry, sshrun
from app.services.engines import DATA_DIR, LOCAL_ID
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.credentials")

SETTINGS_FILE = os.path.join(DATA_DIR, "registries.json")
CRED_TTL_S = 30 * 60
MISS_TTL_S = 10 * 60
REQUEST_TTL_S = 60  # a question to the UI that got no answer is forgotten after this long
SSH_TIMEOUT_S = 15
CONFIG_MAX_BYTES = 1 << 20
HUB_KEY = "https://index.docker.io/v1/"  # the key Docker Hub's login has in config.json and its helpers

# Reasons a request stayed anonymous (the update badge's tooltip names them).
LOGINS_OFF = "loginsOff"
NO_LOGIN = "noLogin"
NO_HOST = "noHost"
AUTH_FAILED = "authFailed"
UNASKED = "auth"  # nobody to ask now (no UI connected), or still waiting for the answer

_SERVER = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]{2,45}\])(?::\d{1,5})?$")
_HELPER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

SshProvider = Callable[[], Awaitable[object]]  # -> an asyncssh connection to the engine's server

# How an engine, a docker CLI or Trivy says the registry wants a login (or refused one).
AUTH_ERROR = re.compile(r"unauthorized|pull access denied|docker login|denied:|authentication required|no basic auth credentials", re.I)

# A background job on a connection of its own (scanjobs: open_engine) names it here for its task, so a
# login is read over that job's SSH connection, not the active engine's.
_job_ssh: contextvars.ContextVar[tuple[str, SshProvider] | None] = contextvars.ContextVar("credentials_job_ssh", default=None)


def use_ssh(engine_id: str, ssh: SshProvider | None) -> None:
    """For the rest of the current task: the engine's server is reached through `ssh`."""
    _job_ssh.set((engine_id, ssh) if ssh is not None else None)


@dataclass
class _Entry:
    expires: float
    cred: registry.Credential | None
    reason: str | None  # why there is none


_settings: dict | None = None
_cache: dict[tuple[str, str], _Entry] = {}
_refused: dict[tuple[str, str], str] = {}  # (engine, server) -> fingerprint of the login the registry refused
_pending: dict[str, dict] = {}  # requestId -> {"servers", "future", "at"}
_asking: dict[str, str] = {}  # server -> requestId of the UI question in flight (local engine)
_ssh_reads: dict[tuple[str, str], asyncio.Future] = {}
_generation = 0  # counts answers, so a check that stayed anonymous knows to ask again


# ---- the switch -----------------------------------------------------------------------------------


def _load() -> dict:
    global _settings
    if _settings is None:
        raw: dict = {}
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("not an object")
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as e:
            keep_unreadable(SETTINGS_FILE, e)
            raw = {}
        _settings = {"useLogins": raw.get("useLogins", True) is not False}
    return _settings


def use_logins() -> bool:
    return _load()["useLogins"]


def set_use_logins(on: bool) -> None:
    _load()["useLogins"] = bool(on)
    try:
        write_json(SETTINGS_FILE, _load())
    except OSError as e:
        log.warning("can't write %s: %s", SETTINGS_FILE, e)
    if not on:
        forget_all()
    _changed()


def forget_all() -> None:
    _cache.clear()
    _refused.clear()
    for p in _pending.values():
        if not p["future"].done():
            p["future"].set_result(None)
    _pending.clear()
    _asking.clear()


def forget_engine(engine_id: str) -> None:
    """An engine removed from Pierside."""
    _insecure.pop(engine_id, None)
    for key in [k for k in _cache if k[0] == engine_id]:
        _cache.pop(key, None)
    for key in [k for k in _refused if k[0] == engine_id]:
        _refused.pop(key, None)


def generation() -> int:
    return _generation


def _changed() -> None:
    global _generation
    _generation += 1
    from app.services import imageupdates  # late: imageupdates imports this module

    imageupdates.poke()


# ---- names -----------------------------------------------------------------------------------------


def valid_server(server: str) -> bool:
    return bool(_SERVER.match(server or ""))


def server_of(ref: registry.Ref) -> str:
    """The registry as the docker CLI names its login: docker.io for Docker Hub, else the host[:port]."""
    return ref.registry


def config_keys(server: str) -> list[str]:
    """The keys a login for `server` can have in config.json's auths / credHelpers."""
    if server in (registry.DOCKER_HUB, "index.docker.io", registry.DOCKER_HUB_API):
        return [HUB_KEY, "index.docker.io", "docker.io", "registry-1.docker.io", "https://index.docker.io/v1"]
    return [server, f"https://{server}", f"http://{server}", f"https://{server}/v1/", f"https://{server}/v2/"]


def helper_key(server: str) -> str:
    """The server name a credential helper is asked for."""
    return config_keys(server)[0]


def _host_of(key: str) -> str:
    """config.json key → host[:port] (the docker CLI's ConvertToHostname)."""
    k = key.strip()
    for prefix in ("https://", "http://"):
        if k.startswith(prefix):
            k = k[len(prefix):]
    return k.split("/", 1)[0]


def _fingerprint(cred: registry.Credential) -> str:
    return hashlib.sha256(f"{cred.kind}\0{cred.username}\0{cred.secret}".encode()).hexdigest()


def make_credential(username: str, secret: str, kind: str | None = None) -> registry.Credential | None:
    """A Credential from what a credential helper / config.json / the host binary gives: the user name
    `<token>` means an identity token, as for the docker CLI."""
    if not isinstance(secret, str) or not secret or not isinstance(username, str):
        return None
    if kind == "identitytoken" or username == "<token>":
        return registry.Credential("<token>", secret, "identitytoken")
    if not username:
        return None
    return registry.Credential(username, secret, "password")


# ---- config.json (the SSH server's; the host binary has the same rules in Go) ---------------------------


def pick(config: dict, server: str) -> tuple[str, str] | registry.Credential | None:
    """What config.json says for `server`: ("helper", <name>) for a credential helper to ask, a
    Credential written in the file itself, or None. credHelpers first, then credsStore, then auths
    (a helper that has no login for it falls back to auths, like the docker CLI's native store)."""
    if not isinstance(config, dict):
        return None
    keys = config_keys(server)
    helpers = config.get("credHelpers") if isinstance(config.get("credHelpers"), dict) else {}
    for k, name in helpers.items():
        if (k in keys or _host_of(k) == _host_of(keys[0])) and isinstance(name, str) and _HELPER.match(name):
            return ("helper", name)
    store = config.get("credsStore")
    if isinstance(store, str) and _HELPER.match(store):
        return ("helper", store)
    return inline(config, server)


def inline(config: dict, server: str) -> registry.Credential | None:
    auths = config.get("auths") if isinstance(config.get("auths"), dict) else {}
    keys = config_keys(server)
    entry = next((auths[k] for k in keys if isinstance(auths.get(k), dict)), None)
    if entry is None:
        entry = next((v for k, v in auths.items() if isinstance(v, dict) and _host_of(k) == _host_of(keys[0])), None)
    if not entry:
        return None
    if isinstance(entry.get("identitytoken"), str) and entry["identitytoken"]:
        return registry.Credential("<token>", entry["identitytoken"], "identitytoken")
    raw = entry.get("auth")
    if isinstance(raw, str) and raw:
        try:
            user, _, password = base64.b64decode(raw, validate=False).decode("utf-8").partition(":")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        return make_credential(user, password)
    if isinstance(entry.get("username"), str) and isinstance(entry.get("password"), str):
        return make_credential(entry["username"], entry["password"])
    return None


_READ_CONFIG = 'f="${DOCKER_CONFIG:-$HOME/.docker}/config.json"; [ -f "$f" ] || exit 3; head -c %d "$f"' % CONFIG_MAX_BYTES


async def _ssh_read(ssh: SshProvider, server: str) -> _Entry:
    """The server's login for `server`, read as the SSH user."""
    now = time.monotonic()
    conn = await ssh()
    code, out, _err = await sshrun.run(conn, _READ_CONFIG, None, SSH_TIMEOUT_S, 2 * CONFIG_MAX_BYTES)
    if code == 3:
        return _Entry(now + MISS_TTL_S, None, NO_LOGIN)
    try:
        config = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _Entry(now + MISS_TTL_S, None, NO_LOGIN)
    found = pick(config, server)
    if isinstance(found, tuple):
        helper = "docker-credential-" + found[1]
        cmd = shlex.join([helper, "get"])
        code, out, _err = await sshrun.run(conn, cmd, helper_key(server).encode(), SSH_TIMEOUT_S, 2 * CONFIG_MAX_BYTES)
        cred = None
        if code == 0:
            try:
                body = json.loads(out.decode("utf-8"))
                cred = make_credential(str(body.get("Username") or ""), str(body.get("Secret") or ""))
            except (UnicodeDecodeError, ValueError, AttributeError):
                cred = None
        found = cred or inline(config, server)
    if found is None:
        return _Entry(now + MISS_TTL_S, None, NO_LOGIN)
    return _Entry(now + CRED_TTL_S, found, None)


# ---- asking ------------------------------------------------------------------------------------------


def _fresh(engine_id: str, server: str) -> _Entry | None:
    e = _cache.get((engine_id, server))
    if e is not None and e.expires > time.monotonic():
        return e
    _cache.pop((engine_id, server), None)
    return None


def cached(engine_id: str, server: str) -> registry.Credential | None:
    """A login already known for this engine and registry (no asking)."""
    if not use_logins():
        return None
    e = _fresh(engine_id, server)
    return e.cred if e else None


def reason(engine_id: str, server: str) -> str:
    """Why a request to this registry stayed anonymous."""
    if not use_logins():
        return LOGINS_OFF
    e = _fresh(engine_id, server)
    if e is not None and e.cred is None and e.reason:
        return e.reason
    return UNASKED


def refused(engine_id: str, server: str, cred: registry.Credential) -> None:
    """The registry refused this login: forget it, so the next get reads it again (once)."""
    _refused[(engine_id, server)] = _fingerprint(cred)
    _cache.pop((engine_id, server), None)


def _store(engine_id: str, server: str, entry: _Entry) -> None:
    if entry.cred is not None and _refused.get((engine_id, server)) == _fingerprint(entry.cred):
        entry = _Entry(time.monotonic() + MISS_TTL_S, None, AUTH_FAILED)  # the same login again
    elif entry.cred is not None:
        _refused.pop((engine_id, server), None)
    _cache[(engine_id, server)] = entry


async def get(engine_id: str, server: str, *, wait: float = 0.0, ssh: SshProvider | None = None) -> registry.Credential | None:
    """The engine's login for `server`, or None (reason() says why). Asks at most `wait` seconds;
    wait=0 only starts asking, so the answer serves the next request."""
    if not use_logins() or not valid_server(server):
        return None
    e = _fresh(engine_id, server)
    if e is not None:
        return e.cred
    if engine_id == LOCAL_ID:
        fut = _ask_ui(server)
    else:
        job = _job_ssh.get()
        if ssh is None and job is not None and job[0] == engine_id:
            ssh = job[1]
        if ssh is None:
            ssh = _active_ssh(engine_id)
        if ssh is None:
            return None
        fut = _ask_server(engine_id, server, ssh)
    if fut is None:
        return None
    if wait > 0:
        try:
            await asyncio.wait_for(asyncio.shield(fut), wait)
        except (TimeoutError, asyncio.TimeoutError):
            return None
        except Exception:  # an SSH failure: logged where it happened
            return None
    e = _fresh(engine_id, server)
    return e.cred if e else None


def _active_ssh(engine_id: str) -> SshProvider | None:
    from app.services.engines import engines

    if engine_id != engines.active_id or engines.tunnel is None:
        return None
    tunnel = engines.tunnel
    return tunnel._connection


def _ask_server(engine_id: str, server: str, ssh: SshProvider) -> asyncio.Future:
    key = (engine_id, server)
    running = _ssh_reads.get(key)
    if running is not None:
        return running

    async def read() -> None:
        try:
            entry = await _ssh_read(ssh, server)
        except Exception as e:  # never the secret: _ssh_read raises nothing that carries one
            log.info("can't read the server's docker login for %s on %s: %s", server, engine_id, type(e).__name__)
            entry = _Entry(time.monotonic() + 60, None, NO_LOGIN)
        _store(engine_id, server, entry)
        if entry.cred is not None:
            _changed()

    task = asyncio.ensure_future(read())
    _ssh_reads[key] = task
    task.add_done_callback(lambda _t: _ssh_reads.pop(key, None))
    return task


def can_ask(engine_id: str) -> bool:
    """Someone could be asked for this engine's logins now (a Pierside window for the local engine; the
    server for an SSH engine)."""
    return use_logins() and (engine_id != LOCAL_ID or _ui_connected())


def _ui_connected() -> bool:
    from app.services.hub import hub  # late: hub imports imageupdates, which imports this module

    return bool(hub.clients)


def _ask_ui(server: str) -> asyncio.Future | None:
    _expire_requests()
    rid = _asking.get(server)
    if rid and rid in _pending:
        return _pending[rid]["future"]
    if not _ui_connected():
        return None
    from app.services.hub import hub

    rid = secrets.token_hex(12)
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _pending[rid] = {"servers": {server}, "future": fut, "at": time.monotonic()}
    _asking[server] = rid
    hub.broadcast({"type": "event", "event": {"type": "credentials", "requestId": rid, "registries": [server]}})
    return fut


def _expire_requests() -> None:
    now = time.monotonic()
    for rid, p in list(_pending.items()):
        if now - p["at"] > REQUEST_TTL_S:
            _pending.pop(rid, None)
            if not p["future"].done():
                p["future"].set_result(None)
            for s in p["servers"]:
                if _asking.get(s) == rid:
                    _asking.pop(s, None)


def answer(request_id: str, items: list[dict], missing: list[dict]) -> bool:
    """The UI's answer to a `credentials` event: logins found and servers without one (each with a
    reason: noLogin, noHost, or an error). False when no such question is open (expired, answered)."""
    _expire_requests()
    p = _pending.pop(request_id, None)
    if p is None:
        return False
    asked = p["servers"]
    now = time.monotonic()
    for it in items or []:
        server = str(it.get("server") or "")
        if server not in asked:
            continue  # only what was asked: a page can't plant a login for another registry
        cred = make_credential(str(it.get("username") or ""), str(it.get("secret") or ""), str(it.get("kind") or "") or None)
        if cred is not None:
            _store(LOCAL_ID, server, _Entry(now + CRED_TTL_S, cred, None))
    answered = {str(it.get("server") or "") for it in items or []}
    for m in missing or []:
        server = str(m.get("server") or "")
        if server in asked and server not in answered:
            why = m.get("reason") if m.get("reason") in (NO_LOGIN, NO_HOST) else NO_LOGIN
            _store(LOCAL_ID, server, _Entry(now + MISS_TTL_S, None, why))
    for s in asked:
        if _asking.get(s) == request_id:
            _asking.pop(s, None)
    if not p["future"].done():
        p["future"].set_result(None)
    _changed()
    return True


# ---- for one request ----------------------------------------------------------------------------------


# ---- plain http ------------------------------------------------------------------------------------------

INFO_TTL_S = 10 * 60
_insecure: dict[str, tuple[float, set[str], list]] = {}  # engine -> (until, hosts, address ranges)


def insecure_registries(info: dict) -> tuple[set[str], list]:
    """The registries an engine uses over plain http, from its /info: named ones and address ranges."""
    config = info.get("RegistryConfig") or {}
    hosts = {name for name, c in (config.get("IndexConfigs") or {}).items() if isinstance(c, dict) and c.get("Secure") is False}
    ranges = []
    for cidr in config.get("InsecureRegistryCIDRs") or []:
        try:
            ranges.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            pass
    return hosts, ranges


async def _engine_info(engine_id: str, ssh: SshProvider | None) -> dict:
    from app.services.engines import docker_get_via, engines  # late, as elsewhere here

    if engine_id == LOCAL_ID:
        from app.services.forwards import forwards  # its client always is the local engine's

        return await forwards.docker._query_json("info")
    job = _job_ssh.get()
    ssh = ssh or (job[1] if job is not None and job[0] == engine_id else None) or _active_ssh(engine_id)
    cfg = engines.registry.engines.get(engine_id)
    if ssh is None or cfg is None:
        return {}
    status, body = await docker_get_via(await ssh(), cfg.mode, cfg.socketPath, "/info")
    return body if status == 200 and isinstance(body, dict) else {}


async def _with_http(engine_id: str, server: str, cred: registry.Credential | None, ssh: SshProvider | None) -> registry.Credential | None:
    """The login, knowing where the engine itself would send it over plain http. Asked only for a
    registry that is tried over http at all."""
    if cred is None or not registry.http_allowed(server) or registry.is_loopback(server):
        return cred
    known = _insecure.get(engine_id)
    if known is None or known[0] < time.monotonic():
        try:
            hosts, ranges = insecure_registries(await asyncio.wait_for(_engine_info(engine_id, ssh), SSH_TIMEOUT_S))
        except Exception as e:
            log.info("can't read the insecure registries of %s: %s", engine_id, type(e).__name__)
            return cred  # https only
        known = _insecure[engine_id] = (time.monotonic() + INFO_TTL_S, hosts, ranges)
    _, hosts, ranges = known

    def plain(host: str) -> bool:
        if host in hosts:
            return True
        try:
            ip = ipaddress.ip_address(registry.host_name(host))
        except ValueError:
            return False
        return any(ip in r for r in ranges)

    return replace(cred, plain_http=plain)


async def with_login(engine_id: str, server: str, attempt: Callable[[registry.Credential | None], Awaitable],
                     *, wait: float, ssh: SshProvider | None = None):
    """Run `attempt(cred)`: with a known login (Docker Hub: the user's own rate limit), else anonymously;
    when the registry wants a login, once more with the engine's login (asked up to `wait` seconds);
    a refused login is read again once. Raises what the last attempt raised."""
    cred = cached(engine_id, server)
    try:
        return await attempt(await _with_http(engine_id, server, cred, ssh))
    except registry.AuthFailed:
        if cred is None:
            raise
        refused(engine_id, server, cred)
    except registry.AuthRequired:
        if cred is not None:
            raise
    fresh = await get(engine_id, server, wait=wait, ssh=ssh)
    if fresh is None:
        err = registry.AuthRequired("the registry wants a login")
        err.reason = reason(engine_id, server)  # loginsOff | noLogin | noHost | authFailed | auth
        raise err
    try:
        return await attempt(await _with_http(engine_id, server, fresh, ssh))
    except registry.AuthFailed:
        refused(engine_id, server, fresh)
        _store(engine_id, server, _Entry(time.monotonic() + MISS_TTL_S, None, AUTH_FAILED))
        raise
