"""Docker engines: the local Rancher engine plus remote engines reached over SSH.

A remote engine is exposed to the rest of the backend as a *local unix socket* (one per engine,
under /tmp/pierside-engines). Every connection aiodocker opens on it is bridged over a single
shared SSH connection to the remote Docker socket, using either:
  * "socket": SSH stream-local forwarding (direct-streamlocal) to the remote socket path, or
  * "stdio":  `docker system dial-stdio` on the remote host (needs the docker CLI there).
Mode "auto" is resolved to one of those when the engine is probed.

Host keys are pinned on first use: /engines/probe returns the server's key + fingerprint, the user
confirms, and later connections only accept exactly that key.

Registry and private keys live in /data (a named volume), keys with 0600 permissions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from app.lazy import asyncssh

from app.services import hostenv
from app.services.store import drop_unreadable, keep_unreadable, unreadable_copies, write_json

log = logging.getLogger("pierside.engines")

DATA_DIR = os.environ.get("PIERSIDE_DATA", "/data")
REGISTRY = os.path.join(DATA_DIR, "engines.json")
KEYS_DIR = os.path.join(DATA_DIR, "keys")
SOCK_DIR = "/tmp/pierside-engines"
LOCAL_ID = "local"
LOCAL_URL = "unix:///var/run/docker.sock"
UNAVAILABLE_URL = "unix:///run/pierside-engine-not-connected.sock"
CONNECT_TIMEOUT = 10
COPY_DAYS = 30  # a copy of a damaged engine list (it holds the saved passwords) is kept this long
SWITCH_CANCELLED = "Switch cancelled"  # the UI recognises this answer
RETRY_AFTER_FAILURE = 5  # s: a failed connect is the answer for everyone asking meanwhile
# Clean-up on the engine being left (shells, helpers) may not hold a switch up for long; when that
# engine is unreachable already there is nothing to reach, so the switch only waits briefly.
CLEANUP_TIMEOUT = 10  # a slow or overloaded server: what is left is removed the next time
CLEANUP_TIMEOUT_UNREACHABLE = 3
# How long a silent server counts as there (interval, misses). Any data from it counts as an answer, so a slow
# upload isn't silence. Quick for what a page or the watching shows; patient for background work, which a
# short gap in the network mustn't end.
KEEPALIVE = (5, 4)
KEEPALIVE_PATIENT = (30, 3)
RENEW_S = 60  # at most this often a new connection because the server takes no more sessions on the old one
RENEW_MAX = 2  # older connections kept beside the current one


@dataclass
class EngineConfig:
    id: str
    name: str
    host: str
    port: int = 22
    user: str = "root"
    socketPath: str = "/var/run/docker.sock"
    mode: str = "socket"  # socket | stdio
    publicHost: str = ""  # host used for port links; defaults to `host`
    hostKey: str = ""  # pinned OpenSSH public key of the server
    color: str = ""  # "#rrggbb": frame + banner around the UI while this engine is active ("" = none)
    hasKey: bool = False
    # How it signs in: "key" | "password" | "" (not known: imported without its key or password).
    authKind: str = ""
    keyEncrypted: bool = False  # the stored key needs a passphrase
    # The saved password / passphrase ("" = not saved; one the user didn't want remembered is in
    # EngineManager._session, memory only).
    passphrase: str = ""
    password: str = ""
    createdAt: float = field(default_factory=time.time)

    def public(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("passphrase", None)
        d.pop("password", None)
        d["hasPassword"] = bool(self.password)
        d["type"] = "ssh"
        d["fingerprint"] = fingerprint(self.hostKey) if self.hostKey else None
        d["signIn"] = engines.sign_in_state(self)
        d["secret"] = engines.secret_kept(self)  # where the password / passphrase is: saved | memory | None
        return d


def fingerprint(openssh_key: str) -> str:
    try:
        return asyncssh.import_public_key(openssh_key).get_fingerprint()
    except Exception:
        return "?"


# ---- registry --------------------------------------------------------------------------------


class Registry:
    def __init__(self) -> None:
        self.engines: dict[str, EngineConfig] = {}
        self.active: str = LOCAL_ID
        self.local_color: str = ""
        self.next: str | None = None  # being switched to: saved as the active one before anything changes
        self.damaged: str | None = None  # the copy kept of a list that couldn't be read at this start

    def load(self) -> None:
        try:
            with open(REGISTRY, encoding="utf-8") as f:
                raw = json.load(f)
            known = set(EngineConfig.__dataclass_fields__)
            found = {e["id"]: EngineConfig(**{k: v for k, v in e.items() if k in known}) for e in raw.get("engines", [])}
            active, color = raw.get("active", LOCAL_ID), raw.get("localColor", "")
            if not all(isinstance(x, str) for x in (active, color, *found, *(c.name for c in found.values()))):
                raise ValueError("not a list of engines")
        except FileNotFoundError:
            return
        except Exception as e:  # also valid JSON of another shape: the backend starts all the same
            self.damaged = keep_unreadable(REGISTRY, e)
            return
        self.engines, self.active, self.local_color = found, active, color
        if self.active != LOCAL_ID and self.active not in self.engines:
            self.active = LOCAL_ID
        # Engines saved before sign-in states existed: how they sign in, and whether their key is encrypted.
        derived = False
        for e in raw.get("engines", []):
            cfg = self.engines.get(e.get("id"))
            if cfg is None or "authKind" in e:
                continue
            cfg.authKind = "key" if cfg.hasKey else ("password" if cfg.password else "")
            if cfg.hasKey:
                try:
                    with open(key_path(cfg.id), encoding="utf-8") as f:
                        cfg.keyEncrypted = key_encrypted(f.read())
                except OSError:
                    pass
            derived = True
        if derived:
            self.save()
        self._drop_old_secrets()

    def _drop_old_secrets(self) -> None:
        """What a damaged list left on disk (passwords in its copy, keys of engines it named) goes after
        COPY_DAYS: until then the user may want to put the list back."""
        drop_unreadable(REGISTRY, COPY_DAYS)
        if unreadable_copies(REGISTRY):
            return
        try:
            names = os.listdir(KEYS_DIR)
        except OSError:
            return
        for name in names:
            if name.endswith(".key") and name[:-4] not in self.engines:
                delete_key(name[:-4])

    def save(self) -> None:
        write_json(REGISTRY, {"active": self.next or self.active, "localColor": self.local_color, "engines": [asdict(e) for e in self.engines.values()]}, mode=0o600)


def key_path(engine_id: str) -> str:
    return os.path.join(KEYS_DIR, f"{engine_id}.key")


def store_key(engine_id: str, key_text: str) -> None:
    os.makedirs(KEYS_DIR, exist_ok=True)
    os.chmod(KEYS_DIR, 0o700)
    path = key_path(engine_id)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key_text.strip() + "\n")


def delete_key(engine_id: str) -> None:
    try:
        os.unlink(key_path(engine_id))
    except FileNotFoundError:
        pass


# ---- SSH connection helpers --------------------------------------------------------------------


class EngineError(Exception):
    pass


class SessionRefused(EngineError):
    """The server takes no further command, on a new connection either."""

    def __init__(self) -> None:
        super().__init__("The server doesn't let Pierside start another command, because too many are still running there. Often a network drive "
                         "(NFS, SMB) on it doesn't answer any more. Look for hanging commands on the server, or try again in a minute.")


class AuthRefused(EngineError):
    """The server refused the key or password (asyncssh.PermissionDenied)."""


class BadPassphrase(EngineError):
    """The stored key can't be opened: no passphrase or a wrong one (nothing reached the server)."""


_SIGN_IN_TEXT = {
    "password": "{name} is signed out: Pierside has no password for it (one that isn't remembered is kept only until Pierside restarts). Sign in to it.",
    "passphrase": "{name} is signed out: Pierside has no passphrase for its key (one that isn't remembered is kept only until Pierside restarts). Sign in to it.",
    "credentials": "{name} has no key or password yet: sign in to it.",
    "refused": "{name} is signed out: the server refused its password or key. Sign in to it again.",
}


class NeedsSignIn(EngineError):
    """An SSH engine can't connect until the user signs in: nothing is tried meanwhile."""

    def __init__(self, cfg: "EngineConfig", reason: str) -> None:
        self.engine_id, self.engine_name, self.reason = cfg.id, cfg.name, reason
        super().__init__(_SIGN_IN_TEXT[reason].format(name=cfg.name))


@dataclass
class Creds:
    key_text: str | None
    passphrase: str
    password: str

    def __repr__(self) -> str:  # never the secrets, also not in a traceback's locals
        return f"Creds(key={'yes' if self.key_text else 'no'}, passphrase={'yes' if self.passphrase else 'no'}, password={'yes' if self.password else 'no'})"


def key_encrypted(key_text: str) -> bool:
    """Whether a private key needs a passphrase to be opened."""
    try:
        asyncssh.import_private_key(key_text, None)
        return False
    except (asyncssh.KeyImportError, ValueError) as e:
        # Also an encrypted OpenSSH-format key where bcrypt is missing ("... encryption requires
        # bcrypt"; the image has it): it needs a passphrase, and the sign-in's test then says what's wrong.
        text = str(e).lower()
        return "passphrase" in text or "encrypt" in text


def _client_keys(key_text: str | None, passphrase: str) -> list | None:
    if not key_text:
        return None
    try:
        return [asyncssh.import_private_key(key_text, passphrase or None)]
    except (asyncssh.KeyImportError, ValueError) as e:
        raise BadPassphrase(f"Can't read the private key: {e}. If it's encrypted, enter its passphrase.")


async def ssh_connect(host: str, port: int, user: str, *, key_text: str | None, passphrase: str, password: str, host_key: str | None, patient: bool = False):
    """Only the pinned host key is accepted (host_key=None would accept any; nothing passes None)."""
    interval, misses = KEEPALIVE_PATIENT if patient else KEEPALIVE
    known_hosts: Any = None if host_key is None else ([asyncssh.import_public_key(host_key)], [], [])
    try:
        return await asyncio.wait_for(
            asyncssh.connect(
                host,
                port=port,
                username=user,
                client_keys=_client_keys(key_text, passphrase),
                password=password or None,
                known_hosts=known_hosts,
                agent_path=None,
                keepalive_interval=interval,
                keepalive_count_max=misses,
            ),
            CONNECT_TIMEOUT,
        )
    except asyncio.TimeoutError:
        raise EngineError(f"Timed out connecting to {host}:{port}")
    except asyncssh.HostKeyNotVerifiable:
        raise EngineError("The server's host key doesn't match the pinned key. If the host was reinstalled, remove and re-add the engine.")
    except asyncssh.PermissionDenied:
        raise AuthRefused(f"SSH authentication failed for {user}@{host}")
    except (OSError, asyncssh.Error) as e:
        raise EngineError(f"SSH connection to {host}:{port} failed: {e}")


async def _open_channel(conn, mode: str, socket_path: str):
    """Return (reader, writer) of a byte stream to the remote Docker API."""
    if mode == "stdio":
        proc = await conn.create_process("docker system dial-stdio", encoding=None)
        return proc.stdout, proc.stdin
    return await conn.open_unix_connection(socket_path)


MAX_ANSWER = 32 * 1024 * 1024  # of one read of a server's Docker API: whoever runs the server writes it
ANSWER_S = 60


async def _http_over(reader, writer, request: bytes) -> bytes:
    writer.write(request)
    out = bytearray()
    end = None  # where the answer ends, once its head names a length
    async with asyncio.timeout(ANSWER_S):
        while end is None or len(out) < end:
            chunk = await asyncio.wait_for(reader.read(65536), 10)
            if not chunk:
                break
            out += chunk
            if len(out) > MAX_ANSWER:
                raise EngineError(f"the server's answer is larger than {MAX_ANSWER // (1024 * 1024)} MB")
            if end is None and (at := out.find(b"\r\n\r\n", 0, 65536)) >= 0:
                lengths = [h.split(b":")[1].strip() for h in bytes(out[:at]).split(b"\r\n") if h.lower().startswith(b"content-length:")]
                end = at + 4 + int(lengths[0]) if lengths and lengths[0].isdigit() else float("inf")
    return bytes(out)


def _dechunk(body: bytes) -> bytes:
    """Decode an HTTP chunked body."""
    out, at = bytearray(), 0
    while (end := body.find(b"\r\n", at)) >= 0:
        try:
            size = int(body[at:end].split(b";")[0].strip() or b"0", 16)
        except ValueError:
            raise EngineError("the Docker API on the server gave a broken answer") from None
        if size <= 0:
            break
        out += body[end + 2 : end + 2 + size]
        at = end + 2 + size + 2
    return bytes(out)


async def docker_get_via(conn, mode: str, socket_path: str, path: str) -> tuple[int, object]:
    """GET a Docker API path over an SSH connection: (status, parsed JSON body or None)."""
    reader, writer = await _open_channel(conn, mode, socket_path)
    try:
        raw = await _http_over(reader, writer, f"GET {path} HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n".encode())
    finally:
        writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    try:
        status = int(head.split(b"\r\n", 1)[0].split(b" ", 2)[1])
    except (IndexError, ValueError):
        raise EngineError("the Docker API on the server gave no answer")
    if b"transfer-encoding: chunked" in head.lower():
        body = _dechunk(body)
    try:
        return status, json.loads(body) if body.strip() else None
    except ValueError:
        return status, None


_PERMISSION_HINT = "Permission denied on {path}. Add the SSH user to the 'docker' group (or use rootless Docker's socket)."


async def docker_version_via(conn, mode: str, socket_path: str) -> dict:
    stderr_reader = None
    try:
        if mode == "stdio":
            proc = await conn.create_process("docker system dial-stdio", encoding=None)
            reader, writer, stderr_reader = proc.stdout, proc.stdin, proc.stderr
        else:
            reader, writer = await conn.open_unix_connection(socket_path)
    except asyncssh.ChannelOpenError as e:
        raise EngineError(
            f"the SSH server refused to open {socket_path} ({e.reason}): either socket forwarding is disabled in sshd "
            "(AllowStreamLocalForwarding / AllowTcpForwarding) or the user has no access to the socket"
        )
    try:
        raw = await _http_over(reader, writer, b"GET /version HTTP/1.1\r\nHost: docker\r\nConnection: close\r\n\r\n")
    finally:
        writer.close()
    if not raw:
        # Nothing came back: the far end closed immediately. dial-stdio explains why on stderr.
        err = ""
        if stderr_reader is not None:
            try:
                err = (await asyncio.wait_for(stderr_reader.read(4096), 3)).decode(errors="replace").strip()
            except Exception:
                pass
        if "permission denied" in err.lower():
            raise EngineError(_PERMISSION_HINT.format(path=socket_path))
        if "not found" in err.lower() and "docker" in err.lower():
            raise EngineError("the docker CLI isn't installed on the host (needed for dial-stdio)")
        raise EngineError(err[:300] or "the connection to the Docker socket closed without a response")
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0]
    if status_line.split(b" ", 2)[1:2] != [b"200"]:
        msg = body.decode(errors="replace").strip()[:300]
        if b"permission denied" in raw.lower():
            msg = _PERMISSION_HINT.format(path=socket_path)
        raise EngineError(msg or f"Docker API returned {status_line.decode(errors='replace')}")
    if b"transfer-encoding: chunked" in head.lower():
        body = _dechunk(body)
    try:
        version = json.loads(body)
    except ValueError:
        version = None
    if not isinstance(version, dict):
        raise EngineError("what answered at the Docker socket isn't the Docker API")
    return version


async def server_host_key(host: str, port: int) -> dict:
    """The server's host key, fetched without logging in, so the user can check it before any password
    or key is sent (like ssh asking about an unknown host)."""
    try:
        key = await asyncio.wait_for(asyncssh.get_server_host_key(host, port), CONNECT_TIMEOUT)
    except asyncio.TimeoutError:
        raise EngineError(f"Timed out connecting to {host}:{port}")
    except (OSError, asyncssh.Error) as e:
        raise EngineError(f"SSH connection to {host}:{port} failed: {e}")
    if key is None:
        raise EngineError(f"{host}:{port} sent no host key")
    return {"hostKey": key.export_public_key().decode().strip(), "fingerprint": key.get_fingerprint()}


async def probe(host: str, port: int, user: str, key_text: str | None, passphrase: str, password: str, socket_path: str, mode: str, host_key: str) -> dict:
    """Log in with the host key the user confirmed (see server_host_key) and check Docker access."""
    try:
        pinned = asyncssh.import_public_key(host_key)
    except (asyncssh.KeyImportError, ValueError):
        raise EngineError("Check the server's host key first")
    conn = await ssh_connect(host, port, user, key_text=key_text, passphrase=passphrase, password=password, host_key=host_key)
    try:
        server_key = conn.get_server_host_key() or pinned
        host_key = server_key.export_public_key().decode().strip()
        tried: list[str] = []
        errors: list[str] = []
        for m in (["socket", "stdio"] if mode == "auto" else [mode]):
            tried.append(m)
            try:
                version = await docker_version_via(conn, m, socket_path)
                return {
                    "hostKey": host_key,
                    "fingerprint": server_key.get_fingerprint(),
                    "mode": m,
                    "docker": {"version": version.get("Version"), "apiVersion": version.get("ApiVersion"), "os": version.get("Os"), "arch": version.get("Arch")},
                }
            except (EngineError, asyncssh.Error, OSError, asyncio.TimeoutError) as e:
                errors.append(f"{m}: {e or type(e).__name__}")
        raise EngineError("Connected over SSH but couldn't reach Docker. " + " | ".join(errors))
    finally:
        conn.close()


# ---- tunnels ---------------------------------------------------------------------------------


class Tunnel:
    """Local unix socket -> shared SSH connection -> remote Docker API."""

    def __init__(self, cfg: EngineConfig, patient: bool = False) -> None:
        self.cfg = cfg
        self.patient = patient  # for background work (KEEPALIVE_PATIENT)
        self.stopped = False
        self.connected = False  # it was at least once
        self.retired: list = []  # connections whose sessions are used up; what still runs on them may finish
        self.renewed_at = -RENEW_S
        self.path = os.path.join(SOCK_DIR, f"{cfg.id}.sock")
        self.conn = None
        self.server: asyncio.AbstractServer | None = None
        self.lock = asyncio.Lock()
        self.last_error: str | None = None
        self.failed_at = 0.0
        self.signed_out = False  # the last failure was NeedsSignIn (not cached: it costs nothing to ask again)

    @property
    def url(self) -> str:
        return f"unix://{self.path}"

    @property
    def unreachable(self) -> bool:
        """The connection is gone and the last attempt to reconnect failed."""
        return (self.conn is None or self.conn.is_closed()) and self.last_error is not None

    async def _connection(self):
        async with self.lock:
            if self.conn is not None and not self.conn.is_closed():
                return self.conn
            # Callers that queued behind a failed attempt get its answer instead of trying again one by
            # one (each up to CONNECT_TIMEOUT): with a server switched off, a dozen requests waited minutes.
            if self.last_error is not None and not self.signed_out and asyncio.get_running_loop().time() - self.failed_at < RETRY_AFTER_FAILURE:
                raise EngineError(self.last_error)
            try:
                conn = await engines.connect(self.cfg, self.patient)
                if self.stopped:  # during the login: nobody would close it any more
                    conn.close()
                    raise EngineError(f"The connection to {self.cfg.name} was closed")
                self.conn = conn
                self.last_error, self.signed_out, self.connected = None, False, True
                if engines.tunnel is self:
                    engines.error = None
            except NeedsSignIn as e:
                self.last_error, self.signed_out = str(e), True
                raise
            except EngineError as e:
                self.last_error, self.signed_out = str(e), False
                self.failed_at = asyncio.get_running_loop().time()
                raise
            return self.conn

    async def session(self, start):
        """`await start(conn)` for something that takes one of the server's sessions (a command; about ten per
        connection). A command on a dead network drive keeps its session for good, not even a kill ends it: when
        the server takes no more, a new connection does the new work and what runs on the old one may finish."""
        conn = await self._connection()
        try:
            return await start(conn)
        except asyncssh.ChannelOpenError as e:
            log.warning("%s takes no more sessions: %s", self.cfg.name, e.reason)
        newer = await self._renew(conn)
        if newer is None:
            raise SessionRefused()
        try:
            return await start(newer)
        except asyncssh.ChannelOpenError:
            raise SessionRefused() from None

    async def _renew(self, full):
        """A connection other than `full`, or None (not again so soon, or too many already)."""
        async with self.lock:
            for conn in list(self.retired):
                if conn.is_closed():
                    self.retired.remove(conn)
            if self.conn is not full and self.conn is not None and not self.conn.is_closed():
                return self.conn  # another command just made it
            now = asyncio.get_running_loop().time()
            if len(self.retired) >= RENEW_MAX or now - self.renewed_at < RENEW_S:
                return None
            self.renewed_at = now
            conn = await engines.connect(self.cfg, self.patient)
            if self.stopped:
                conn.close()
                return None
            self.retired.append(full)
            self.conn = conn
            return conn

    def close_ssh(self) -> None:
        """Close its SSH connections; the next request logs in again (unless it was stopped)."""
        for conn in (self.conn, *self.retired):
            if conn is not None:
                conn.close()
        self.retired.clear()

    async def start(self) -> None:
        """Serve the local socket, then connect: fails fast (and with the reason) instead of on the first API
        call. The socket is served also when that fails: each request then tries again (`serving`)."""
        self.stopped = False
        os.makedirs(SOCK_DIR, exist_ok=True)
        if os.path.exists(self.path):
            os.unlink(self.path)
        self.server = await asyncio.start_unix_server(self._handle, path=self.path)
        conn = await self._connection()
        await docker_version_via(conn, self.cfg.mode, self.cfg.socketPath)

    @property
    def serving(self) -> bool:
        return self.server is not None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async def channel(conn):
                return await _open_channel(conn, self.cfg.mode, self.cfg.socketPath)

            # A forwarded socket takes no session: the server refusing one is about the socket itself.
            r2, w2 = await self.session(channel) if self.cfg.mode == "stdio" else await channel(await self._connection())
        except Exception as e:
            log.warning("tunnel %s: cannot open channel: %s", self.cfg.name, e)
            writer.close()
            return

        async def pump(src, dst, close_dst):
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    if hasattr(dst, "drain"):
                        await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    close_dst()
                except Exception:
                    pass

        # Half-close towards the remote on client EOF so hijacked streams (exec) end cleanly.
        up = asyncio.create_task(pump(reader, w2, lambda: w2.write_eof() if w2.can_write_eof() else w2.close()))
        down = asyncio.create_task(pump(r2, writer, writer.close))
        await asyncio.wait([up, down], return_when=asyncio.ALL_COMPLETED)
        w2.close()

    async def stop(self) -> None:
        self.stopped = True
        if self.server:
            self.server.close()
            self.server = None
        self.close_ssh()
        self.conn = None
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


# ---- manager ---------------------------------------------------------------------------------


class _Switch:
    def __init__(self, engine_id: str) -> None:
        self.engine_id = engine_id
        self.connecting: asyncio.Future | None = None
        self.cancelled = False


class EngineManager:
    def __init__(self) -> None:
        self.registry = Registry()
        self.tunnel: Tunnel | None = None
        self.switching = asyncio.Lock()
        self.error: str | None = None
        self._startup: asyncio.Task | None = None
        self._switches: set[_Switch] = set()  # waiting for their turn or connecting; each can be cancelled
        self._arriving: list[str] = []  # engines being switched to, until the switch is over
        # Sign-in (see connect): passwords / passphrases the user didn't want remembered, in this process
        # only (never written, logged, exported or sent to the UI); engines whose server refused what
        # Pierside has (never tried again until the user signs in); a generation per engine, moved by
        # every change of its credentials; one login at a time per engine.
        self._session: dict[str, dict[str, str]] = {}
        self._refused: set[str] = set()
        self._gen: dict[str, int] = {}
        self._login_locks: dict[str, asyncio.Lock] = {}

    @property
    def active_id(self) -> str:
        return self.registry.active

    @property
    def is_local(self) -> bool:
        return self.registry.active == LOCAL_ID

    def url(self) -> str:
        if self.is_local:
            return LOCAL_URL
        if self.tunnel is None:
            # A remote engine is selected but not connected (yet): fail loudly rather than quietly
            # managing the local engine under the remote engine's name.
            return UNAVAILABLE_URL
        return self.tunnel.url

    def active_meta(self) -> dict:
        if self.is_local:
            return {"id": LOCAL_ID, "name": hostenv.local_engine_name(), "type": "local", "publicHost": "localhost", "color": self.registry.local_color}
        cfg = self.registry.engines[self.registry.active]
        return {
            "id": cfg.id,
            "name": cfg.name,
            "type": "ssh",
            "publicHost": cfg.publicHost or cfg.host,
            "target": f"{cfg.user}@{cfg.host}:{cfg.port}",
            "color": cfg.color,
            "signIn": self.sign_in_state(cfg),
        }

    def list(self) -> list[dict]:
        local = {"id": LOCAL_ID, "name": hostenv.local_engine_name(), "type": "local", "active": self.is_local, "color": self.registry.local_color}
        remote = [{**e.public(), "active": e.id == self.registry.active} for e in self.registry.engines.values()]
        return [local, *sorted(remote, key=lambda e: e["name"].lower())]

    async def startup(self) -> None:
        # Called from the app lifespan, which runs once per uvicorn server (socket + TCP), concurrently.
        # Both must wait for the same startup: returning early let the second server use the Docker
        # client before the remote engine's tunnel existed, which then stayed on the local engine.
        if self._startup is None:
            self._startup = asyncio.ensure_future(self._do_startup())
        await asyncio.shield(self._startup)

    async def _do_startup(self) -> None:
        self.registry.load()
        if self.registry.damaged:
            self._tell_damaged(self.registry.damaged)
        if not self.is_local:
            tunnel = Tunnel(self.registry.engines[self.registry.active])
            try:
                await tunnel.start()
            except Exception as e:
                # Keep the selection (it may be a transient outage) and the tunnel, which connects as soon as the
                # server is there: the hub asks again and again. The UI shows the error and can switch.
                self.error = str(e)
                log.warning("active remote engine unavailable at startup: %s", e)
            if tunnel.serving:
                self.tunnel = tunnel

    @staticmethod
    def _tell_damaged(copy: str) -> None:
        from app.services.notifications import notifications

        notifications.add("job", "warning", "The list of SSH engines couldn't be read",
                          f"Add your SSH engines again. Pierside kept the damaged file for {COPY_DAYS} days as {copy} in its backend container. It can hold saved passwords; "
                          "it is deleted at once when you remove an engine or forget its password.")

    async def activate(self, engine_id: str, on_switch, before_switch=None) -> None:
        """Switch the backend to another engine. `before_switch()` runs once the new engine is reachable
        but while everything still points at the old one (clean-up there); `on_switch(url)` then rewires
        docker client + hub."""
        if engine_id != LOCAL_ID and engine_id not in self.registry.engines:
            raise EngineError("Unknown engine")
        me = _Switch(engine_id)
        self._switches.add(me)
        self._arriving.append(engine_id)
        try:
            await self._activate(me, on_switch, before_switch)
        finally:
            self._switches.discard(me)
            self._arriving.remove(engine_id)

    async def _activate(self, me: _Switch, on_switch, before_switch) -> None:
        engine_id = me.engine_id
        async with self.switching:
            if me.cancelled:  # while it waited for another switch to finish
                raise EngineError(SWITCH_CANCELLED)
            old_tunnel = self.tunnel
            new_tunnel = None
            reconnect = engine_id != LOCAL_ID and self.registry.active == engine_id
            if old_tunnel is not None and old_tunnel.cfg.id == engine_id:
                # Switching to the engine that is active already (a reconnect): both tunnels would use
                # the same socket file, and stopping the old one afterwards would delete the new one's.
                await old_tunnel.stop()
                self.tunnel = old_tunnel = None
            if engine_id != LOCAL_ID:
                cfg = self.registry.engines[engine_id]
                new_tunnel = Tunnel(cfg)
                # Its own task, so that cancel_switch() can stop it (an offline server: up to CONNECT_TIMEOUT
                # per step) without cancelling the request waiting here.
                me.connecting = asyncio.ensure_future(new_tunnel.start())
                try:
                    await me.connecting
                except BaseException:
                    if reconnect and new_tunnel.serving:
                        self.tunnel = new_tunnel  # it stays the active one, and connects when the server is back
                    else:
                        await new_tunnel.stop()
                    if me.cancelled:
                        raise EngineError(SWITCH_CANCELLED)
                    raise
                if me.cancelled:  # as it finished connecting: this was answered as cancelled
                    if reconnect:
                        self.tunnel = new_tunnel
                    else:
                        await new_tunnel.stop()
                    raise EngineError(SWITCH_CANCELLED)
            # Connected, or nothing to connect to: from here on it goes through, so it can't be cancelled.
            self._switches.discard(me)
            # Saved first: when that fails, nothing has changed.
            self.registry.next = engine_id
            try:
                self.registry.save()
            except OSError as e:
                self.registry.next = None
                if reconnect:
                    self.tunnel = new_tunnel
                elif new_tunnel is not None:
                    await new_tunnel.stop()
                raise EngineError(f"The switch couldn't be saved ({e}), so Pierside stays on this engine") from e
            # Not on a reconnect to the same engine: its tunnel is gone already, and its helpers stay valid.
            if before_switch and self.registry.active != engine_id:
                limit = CLEANUP_TIMEOUT_UNREACHABLE if old_tunnel is not None and old_tunnel.unreachable else CLEANUP_TIMEOUT
                try:
                    await asyncio.wait_for(before_switch(), limit)
                except asyncio.TimeoutError:
                    log.warning("clean-up before switching engines took over %s s; switching anyway", limit)
                except asyncio.CancelledError:
                    self.registry.next = None
                    try:
                        self.registry.save()
                    except OSError as e:
                        log.warning("can't save the engine list: %s", e)
                    if new_tunnel is not None:
                        await new_tunnel.stop()
                    raise
                except Exception as e:
                    log.warning("clean-up before switching engines failed: %s", e)
            self.tunnel = new_tunnel
            self.registry.active, self.registry.next = engine_id, None
            self.error = None
            await on_switch(self.url())
            if old_tunnel:
                await old_tunnel.stop()

    def cancel_switch(self, engine_id: str) -> bool:
        """Stop the switches to this engine that are still waiting or connecting (nothing has changed yet
        then); a switch to another engine goes on. Once connected, a switch goes on too: it is past the
        point where cancelling would leave a clean state."""
        mine = [s for s in self._switches if s.engine_id == engine_id]
        for s in mine:
            s.cancelled = True
            if s.connecting is not None:
                s.connecting.cancel()
        return bool(mine)

    def add(self, cfg: EngineConfig, key_text: str | None, remember: bool = True) -> EngineConfig:
        """A new SSH engine. Its password / passphrase (on `cfg`) is saved with `remember`, else kept in
        memory only."""
        cfg.id = cfg.id or secrets.token_hex(6)
        if key_text:
            store_key(cfg.id, key_text)
            cfg.hasKey = True
            cfg.keyEncrypted = key_encrypted(key_text)
            cfg.authKind = "key"
            cfg.password = ""
        else:
            cfg.authKind = "password" if cfg.password else ""
            cfg.passphrase = ""
        if not remember:
            mem = {k: getattr(cfg, k) for k in ("password", "passphrase") if getattr(cfg, k)}
            if mem:
                self._session[cfg.id] = mem
            cfg.password = cfg.passphrase = ""
        self.registry.engines[cfg.id] = cfg
        self.registry.save()
        return cfg

    # ---- sign-in -----------------------------------------------------------------------------------

    def secret_kept(self, cfg: EngineConfig) -> str | None:
        """Where the password / passphrase of an engine is: "saved", "memory" or None (none)."""
        name = "passphrase" if cfg.hasKey else "password"
        if getattr(cfg, name):
            return "saved"
        if (self._session.get(cfg.id) or {}).get(name):
            return "memory"
        return None

    def sign_in_state(self, cfg: EngineConfig) -> str:
        """saved (can connect after a restart) | memory (until the backend restarts) | needed | refused."""
        if cfg.id in self._refused:
            return "refused"
        kept = self.secret_kept(cfg)
        if cfg.hasKey:
            if not cfg.keyEncrypted:
                return "saved"
            return kept or "needed"
        return kept or "needed"

    def needs_sign_in(self, engine_id: str) -> bool:
        cfg = self.registry.engines.get(engine_id)
        return cfg is not None and self.sign_in_state(cfg) in ("needed", "refused")

    def require_signed_in(self, engine_id: str) -> None:
        """NeedsSignIn for an SSH engine that can't connect until the user signs in (a quick check
        before starting a job on it)."""
        cfg = self.registry.engines.get(engine_id)
        if cfg is not None and self.needs_sign_in(engine_id):
            self.credentials(cfg)

    def credentials(self, cfg: EngineConfig) -> Creds:
        """What a connection to this engine logs in with: the only way connections get them. Raises
        NeedsSignIn when something is missing or the server refused what Pierside has."""
        if cfg.id in self._refused:
            raise NeedsSignIn(cfg, "refused")
        mem = self._session.get(cfg.id) or {}
        password = cfg.password or mem.get("password", "")
        if cfg.hasKey:
            try:
                with open(key_path(cfg.id), encoding="utf-8") as f:
                    key_text = f.read()
            except FileNotFoundError:
                raise NeedsSignIn(cfg, "credentials")
            passphrase = cfg.passphrase or mem.get("passphrase", "")
            if cfg.keyEncrypted and not passphrase:
                raise NeedsSignIn(cfg, "passphrase")
            return Creds(key_text, passphrase, password)
        if not password:
            raise NeedsSignIn(cfg, "password" if cfg.authKind == "password" else "credentials")
        return Creds(None, "", password)

    async def connect(self, cfg: EngineConfig, patient: bool = False):
        """An SSH connection to the engine's server. One login at a time per engine, so connections
        opened together (tunnels, watching, AI access, forwards) make one attempt; a refused one marks
        the engine (never tried again until the user signs in: servers ban an address after a few)."""
        async with self._login_locks.setdefault(cfg.id, asyncio.Lock()):
            creds = self.credentials(cfg)
            gen = self._gen.get(cfg.id, 0)
            try:
                conn = await ssh_connect(cfg.host, cfg.port, cfg.user, key_text=creds.key_text, passphrase=creds.passphrase, password=creds.password, host_key=cfg.hostKey, patient=patient)
                if self._gen.get(cfg.id, 0) == gen:
                    return conn
                # Forgotten, removed or signed in anew during the login: nothing may go on with the old ones.
                conn.close()
                raise EngineError(f"The sign-in to {cfg.name} was changed while Pierside connected")
            except (AuthRefused, BadPassphrase) as e:
                if self._gen.get(cfg.id, 0) != gen or cfg.id not in self.registry.engines:
                    raise  # the user signed in (or removed it) meanwhile: not about the current credentials
                if isinstance(e, BadPassphrase) and not creds.passphrase:
                    # The key turned out to be encrypted: it needs a passphrase, nothing was refused.
                    cfg.keyEncrypted = True
                    self.registry.save()
                    self._signed_out(cfg.id)
                    raise NeedsSignIn(cfg, "passphrase") from None
                self._refused.add(cfg.id)
                self._session.pop(cfg.id, None)
                log.warning("%s: the server refused the login (%s); not trying again until the user signs in", cfg.name, type(e).__name__)
                self._signed_out(cfg.id)
                raise NeedsSignIn(cfg, "refused") from None

    def _signed_out(self, engine_id: str) -> None:
        """An engine just became signed out: background watching picks it up at once."""
        from app.services.watch import watch  # late: watch imports this module

        watch.refresh_sign_in(engine_id)

    def set_credentials(self, engine_id: str, key_text: str | None, passphrase: str, password: str, remember: bool = False) -> None:
        """Sign in: new credentials for an SSH engine. Check them first with probe(); the next connection
        uses them. `key_text` None with a key stored: only the passphrase is new. The password /
        passphrase is saved with `remember`, else kept in memory until the backend restarts."""
        cfg = self.registry.engines.get(engine_id)
        if cfg is None:
            raise EngineError("Unknown engine")
        if key_text:
            store_key(engine_id, key_text)
            cfg.hasKey, cfg.keyEncrypted, cfg.authKind = True, key_encrypted(key_text), "key"
        elif password:
            delete_key(engine_id)
            cfg.hasKey, cfg.keyEncrypted, cfg.authKind = False, False, "password"
        elif not cfg.hasKey:
            raise EngineError("Provide a private key or a password")
        field_name, value = ("passphrase", passphrase if cfg.keyEncrypted else "") if cfg.hasKey else ("password", password)
        cfg.password = cfg.passphrase = ""
        self._session.pop(engine_id, None)
        if remember:
            setattr(cfg, field_name, value)
        elif value:
            self._session[engine_id] = {field_name: value}
        self.registry.save()
        self._refused.discard(engine_id)
        self._gen[engine_id] = self._gen.get(engine_id, 0) + 1
        self._credentials_changed(engine_id)

    def _credentials_changed(self, engine_id: str) -> None:
        """After a sign-in: every connection that failed for want of them tries again at once."""
        from app.services import notifications, recreate
        from app.services.forwards import forwards
        from app.services.mcp_access import clients as mcp_clients
        from app.services.watch import watch

        if self.tunnel is not None and self.tunnel.cfg.id == engine_id:
            self.tunnel.last_error, self.tunnel.signed_out = None, False
            self.tunnel.close_ssh()  # the next request logs in with the new credentials
        mcp_clients.reset_failure(engine_id)
        watch.signed_in(engine_id)
        forwards.reset_ssh(engine_id)
        notifications.notifications.mark_key_read(f"signin:{engine_id}")
        recreate.engine_ready(engine_id)  # what was cut off there waited for this

    async def forget(self, engine_id: str, what: str) -> None:
        """Forget an engine's password / passphrase ("secret", saved and in memory) or its key ("key",
        with its passphrase), and close its SSH connections everywhere, so nothing keeps using them."""
        cfg = self.registry.engines.get(engine_id)
        if cfg is None:
            raise EngineError("Unknown engine")
        if what not in ("secret", "key"):
            raise EngineError("Forget what: secret or key")
        cfg.password = cfg.passphrase = ""
        self._session.pop(engine_id, None)
        if what == "key":
            delete_key(engine_id)
            cfg.hasKey, cfg.keyEncrypted = False, False
        self.registry.save()
        drop_unreadable(REGISTRY)
        self._refused.discard(engine_id)
        self._gen[engine_id] = self._gen.get(engine_id, 0) + 1
        await self.close_connections(engine_id)
        self._signed_out(engine_id)

    async def close_connections(self, engine_id: str) -> None:
        from app.services.forwards import forwards
        from app.services.mcp_access import clients as mcp_clients
        from app.services.watch import watch

        if self.tunnel is not None and self.tunnel.cfg.id == engine_id:
            self.tunnel.close_ssh()
        for close in (mcp_clients.close(engine_id), watch.close_engine(engine_id), forwards.drop_ssh(engine_id)):
            try:
                await close
            except Exception as e:
                log.warning("closing %s's connections: %s", engine_id, e)

    def update(self, engine_id: str, name: str | None, color: str | None) -> None:
        if engine_id == LOCAL_ID:
            if color is not None:
                self.registry.local_color = color
        else:
            cfg = self.registry.engines.get(engine_id)
            if cfg is None:
                raise EngineError("Unknown engine")
            if name is not None:
                cfg.name = name.strip() or f"{cfg.user}@{cfg.host}"  # cleared: back to the default
            if color is not None:
                cfg.color = color
        self.registry.save()

    def remove(self, engine_id: str) -> None:
        if engine_id == self.registry.active:
            raise EngineError("Switch to another engine before removing the active one")
        if engine_id in self._arriving:
            raise EngineError("Pierside is switching to this engine: cancel that first")
        self.registry.engines.pop(engine_id, None)
        delete_key(engine_id)
        self.registry.save()
        drop_unreadable(REGISTRY)
        self._session.pop(engine_id, None)
        self._refused.discard(engine_id)
        self._gen[engine_id] = self._gen.get(engine_id, 0) + 1  # a login still under way isn't marked


engines = EngineManager()
