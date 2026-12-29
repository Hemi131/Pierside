"""Port forwards: make a port reachable at localhost:<hostPort> on this computer.

  kind "container": a local container's port that isn't published (Docker can't add ports to a
                    running container).
  kind "remote":    a port of a container on an SSH engine's server.

Every forward is a helper container on the LOCAL engine (whatever engine is active) that publishes
127.0.0.1:<hostPort>, which Rancher forwards to the host like any published port, and runs a tiny TCP
proxy (app/fwdproxy.py, from Pierside's own image):
  container: the helper joins the target's network and proxies to it (by name on user-defined
             networks; by IP on the default bridge, re-created if the IP changes);
  remote:    the helper proxies to a relay in this backend, which carries each connection over a
             dedicated SSH connection to the server (direct-tcpip: to the published port on the
             server, or straight to the container's IP). Nobody else on this computer's engine may
             use it: the relay wants the forward's key first (`fwdproxy` sends it), and helper and
             backend meet on a network of their own. The extensions' Compose network is one; the
             desktop app's backend is on the default bridge, with every plain `docker run`, so it
             joins `pierside-forward-<install>` while there are remote forwards.

Definitions are kept in /data/forwards.json. Helpers exist only while the backend runs: removed on
shutdown (e.g. uninstall) and re-created on startup; stale ones from a crash are cleaned up first (this
install's: another Pierside on the same engine keeps its own). A helper that is gone is made again.
A forward whose target container is removed goes away with it (a remote one within a minute, or at its
next connection); a renamed target keeps its forward, under the new name.
"""

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import time
from urllib.parse import quote

import aiodocker

from app.services import hostenv
from app.services.engines import DATA_DIR, LOCAL_ID, LOCAL_URL, EngineError, NeedsSignIn, docker_get_via, engines
from app.services.helper import OWNER_LABEL, install_id
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.forwards")

STORE = os.path.join(DATA_DIR, "forwards.json")
FORWARD_LABEL = "com.pierside.forward"
HELPER_LABEL = "com.pierside.helper"  # hides helpers in the containers list; value "forward", so the
# volume/debug helper cleanup (which removes com.pierside.helper=true) leaves these alone
PROXY_PORT = 7000  # inside each helper
RELAY_PORTS = range(9100, 9200)  # inside this backend, for remote forwards (not published)
CHECK_EVERY_S = 10
KEY_CHARS = 64  # of a forward's relay key, sent first on each connection
KEY_WAIT_S = 10
RETRY_MAX_S = 120  # between tries of a forward whose helper can't start (each makes and removes a container)
REMOTE_CHECK_ROUNDS = 6  # remote forwards' containers are checked every 6th round (a minute), over SSH


class ForwardError(Exception):
    pass


class ContainerGone(ForwardError):
    """The forward's container was removed: the only reason to remove the forward too."""


class Forwards:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.status: dict[str, str] = {}  # id -> "" (ok) or a problem
        self._relays: dict[str, asyncio.base_events.Server] = {}
        self._pauses: dict[str, tuple[float, float]] = {}  # id -> (not tried again before, the pause), see _retry
        self._ssh: dict[str, object] = {}  # engine id -> asyncssh connection
        self._ssh_lock = asyncio.Lock()
        self._docker: aiodocker.Docker | None = None
        self._self: dict | None = None
        self._task: asyncio.Task | None = None
        self._startup: asyncio.Future | None = None
        self._stopped = False
        self._lock = asyncio.Lock()

    # ---- plumbing ----------------------------------------------------------------------------------
    @property
    def docker(self) -> aiodocker.Docker:
        # Always the local engine: the helpers publish ports on this computer.
        if self._docker is None:
            self._docker = aiodocker.Docker(url=LOCAL_URL)
        return self._docker

    async def _me(self) -> dict:
        """This backend's image, network and name on it (for helpers and relays)."""
        if self._self is None:
            info = await self.docker._query_json(f"containers/{socket.gethostname()}/json")
            nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
            labels = (info.get("Config") or {}).get("Labels") or {}
            self._self = {
                "id": info["Id"],
                "image": info.get("Image"),  # by id: exactly this version, whatever the tag means by now
                "network": next((n for n in nets if n != own_network()), None),
                "alias": labels.get("com.docker.compose.service") or socket.gethostname(),
            }
        return self._self

    def _load(self) -> None:
        try:
            with open(STORE, encoding="utf-8") as f:
                self.items = {x["id"]: x for x in json.load(f)}
        except FileNotFoundError:
            self.items = {}
        except Exception as e:
            keep_unreadable(STORE, e)

    def _save(self) -> None:
        write_json(STORE, list(self.items.values()))

    async def _helpers(self) -> list[dict]:
        """This install's helpers, and those from before helpers had an owner."""
        rows = await self.docker._query_json("containers/json", params={"all": "1", "filters": json.dumps({"label": [FORWARD_LABEL]})})
        return [c for c in rows if (c.get("Labels") or {}).get(OWNER_LABEL) in (None, install_id())]

    async def _remove_helper(self, fid: str) -> None:
        for c in await self._helpers():
            if (c.get("Labels") or {}).get(FORWARD_LABEL) == fid:
                try:
                    await self.docker.containers.container(c["Id"]).delete(force=True)
                except aiodocker.DockerError:
                    pass

    async def _relay_network(self, me: dict) -> str:
        """The network remote forwards' helpers reach this backend on: its own one, never the default bridge."""
        if me["network"] != "bridge":
            return me["network"]
        name = own_network()
        try:
            net = await self.docker._query_json(f"networks/{name}")
        except aiodocker.DockerError as e:
            if e.status != 404:
                raise
            await self._post("networks/create", {"Name": name, "Driver": "bridge", "Labels": {HELPER_LABEL: "forward", OWNER_LABEL: install_id()}})
            net = {}
        if me["id"] not in (net.get("Containers") or {}):
            try:
                # The lowest gateway priority: the backend's own connections and published port stay where they are.
                await self._post(f"networks/{name}/connect", {"Container": me["id"], "EndpointConfig": {"GwPriority": -100}})
            except aiodocker.DockerError as e:
                if "already exists" not in str(e.message):
                    raise
        return name

    async def _leave_network(self) -> None:
        """The app's own network goes when no remote forward needs it."""
        if not any(f["kind"] == "remote" for f in self.items.values()):
            await self._drop_network()

    async def _drop_network(self) -> None:
        if self._self is None or self._self["network"] != "bridge":
            return
        try:
            await self._post(f"networks/{own_network()}/disconnect", {"Container": self._self["id"], "Force": True})
        except aiodocker.DockerError:
            pass
        try:
            await self.docker._query_json(f"networks/{own_network()}", method="DELETE")
        except aiodocker.DockerError:
            pass  # there was none, or a helper is still on it

    async def _post(self, path: str, data: dict):
        return await self.docker._query_json(path, method="POST", data=json.dumps(data), headers={"Content-Type": "application/json"})

    # ---- lifecycle ---------------------------------------------------------------------------------
    async def startup(self) -> None:
        # Runs once per uvicorn server (socket + TCP), concurrently: both wait for the same startup.
        if self._startup is None:
            self._startup = asyncio.ensure_future(self._do_startup())
        await asyncio.shield(self._startup)

    async def _do_startup(self) -> None:
        self._load()
        try:
            for c in await self._helpers():  # left over from a crash
                await self.docker.containers.container(c["Id"]).delete(force=True)
        except Exception as e:
            log.warning("cleaning up old forward helpers failed: %s", e)
        for fid in list(self.items):
            try:
                await self._start(self.items[fid])
            except Exception as e:
                self.status[fid] = str(e)
                log.warning("forward %s not restored: %s", fid, e)
        self._task = asyncio.create_task(self._watch(), name="forwards-watch")

    async def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._task:
            self._task.cancel()
        for fid in list(self.items):
            await self._stop(fid)
        await self._drop_network()
        for conn in self._ssh.values():
            conn.close()  # type: ignore[attr-defined]
        if self._docker is not None:
            await self._docker.close()
            self._docker = None

    # ---- starting / stopping one forward ---------------------------------------------------------
    async def _start(self, f: dict) -> None:
        me = await self._me()
        env = []
        if f["kind"] == "remote":
            await self._check_host_port(f["hostPort"], f["id"])  # before the network is made for nothing
            network = await self._relay_network(me)
            key = secrets.token_hex(KEY_CHARS // 2)
            upstream = (me["alias"], await self._start_relay(f, key))
            env = [f"PIERSIDE_FORWARD_KEY={key}"]
        else:
            upstream, network = await self._container_upstream(f)
            await self._check_host_port(f["hostPort"], f["id"])
        config = {
            "Image": me["image"],
            "Cmd": ["python", "-m", "app.fwdproxy", str(PROXY_PORT), str(upstream[0]), str(upstream[1])],
            "Env": env,
            "Labels": {HELPER_LABEL: "forward", FORWARD_LABEL: f["id"], OWNER_LABEL: install_id()},
            "ExposedPorts": {f"{PROXY_PORT}/tcp": {}},
            "HostConfig": {
                "PortBindings": {f"{PROXY_PORT}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(f["hostPort"])}]},
                "NetworkMode": network,
                "RestartPolicy": {"Name": "no"},
            },
        }
        c = await self.docker.containers.create(config, name=f"pierside-forward-{f['hostPort']}-{f['id'][:6]}")
        try:
            await c.start()
        except aiodocker.DockerError as e:
            await c.delete(force=True)
            msg = (e.message.get("message") if isinstance(e.message, dict) else str(e.message)) or str(e)
            raise ForwardError(f"Port {f['hostPort']} can't be used: {msg}") from e
        f["_upstream"] = list(upstream)
        self.status[f["id"]] = ""

    async def _stop(self, fid: str) -> None:
        await self._remove_helper(fid)
        server = self._relays.pop(fid, None)
        if server:
            server.close()

    async def _check_host_port(self, port: int, own_id: str) -> None:
        for other in self.items.values():
            if other["id"] != own_id and other["hostPort"] == port:
                raise ForwardError(f"Port {port} is already used by another forward")
        for c in await self.docker._query_json("containers/json"):
            if (c.get("Labels") or {}).get(FORWARD_LABEL) == own_id:
                continue
            if any(p.get("PublicPort") == port for p in c.get("Ports") or []):
                name = hostenv.own_name(c)
                raise ForwardError(f'Port {port} is already published by container "{name}"')

    async def _container_upstream(self, f: dict) -> tuple[tuple[str, int], str]:
        try:
            info = await self.docker._query_json(f"containers/{f['target']['id']}/json")
        except aiodocker.DockerError as e:
            if e.status == 404:
                raise ContainerGone("The container no longer exists") from e
            raise ForwardError(f"The engine didn't say how to reach the container: {e.message}") from e
        self._renamed(f, info)
        mode = (info.get("HostConfig") or {}).get("NetworkMode") or ""
        if mode in ("host", "none") or mode.startswith("container:"):
            raise ForwardError(f"The container uses network mode '{mode}'; its ports can't be forwarded")
        nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
        if not nets:
            raise ForwardError("The container isn't on any network (is it running?)")
        net = mode if mode in nets else next(iter(nets))
        name = info["Name"].lstrip("/")
        if net == "bridge" or mode == "default":  # no DNS on the default bridge: use the IP
            ip = nets[net].get("IPAddress")
            if not ip:
                raise ForwardError("The container isn't running")
            return (ip, f["targetPort"]), net
        return (name, f["targetPort"]), net

    # ---- remote relays -----------------------------------------------------------------------------
    async def _ssh_conn(self, engine_id: str):
        async with self._ssh_lock:
            conn = self._ssh.get(engine_id)
            if conn is not None and not conn.is_closed():  # type: ignore[attr-defined]
                return conn
            cfg = engines.registry.engines.get(engine_id)
            if cfg is None:
                raise ForwardError("That SSH engine was removed")
            try:
                conn = await engines.connect(cfg)
            except NeedsSignIn as e:
                raise ForwardError(signed_out_text(cfg.name)) from e
            except EngineError as e:
                raise ForwardError(str(e)) from e
            self._ssh[engine_id] = conn
            return conn

    def reset_ssh(self, engine_id: str) -> None:
        """New credentials for the engine: forget a connection that is gone, so the next one logs in anew."""
        conn = self._ssh.get(engine_id)
        if conn is not None and conn.is_closed():  # type: ignore[attr-defined]
            self._ssh.pop(engine_id, None)
        for fid, f in self.items.items():
            if f["kind"] == "remote" and f["remote"]["engineId"] == engine_id and (self.status.get(fid) or "").startswith("Signed out"):
                self.status[fid] = ""

    async def drop_ssh(self, engine_id: str) -> None:
        """The engine's credentials were forgotten: close its SSH connection."""
        conn = self._ssh.pop(engine_id, None)
        if conn is not None:
            conn.close()  # type: ignore[attr-defined]

    async def _start_relay(self, f: dict, key: str) -> int:
        old = self._relays.pop(f["id"], None)
        if old:
            old.close()
        remote = f["remote"]

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                given = await asyncio.wait_for(reader.readexactly(KEY_CHARS), KEY_WAIT_S)
            except (asyncio.IncompleteReadError, TimeoutError, OSError):
                given = b""
            if not hmac.compare_digest(given, key.encode()):
                writer.close()
                return
            host, port = remote["host"], remote["port"]
            try:
                conn = await self._ssh_conn(remote["engineId"])
                # Where the container is now: a recreated container has a new IP (or published port),
                # and its old IP may belong to another container by now.
                target = await self._remote_target(conn, f)
                if target is None:
                    log.info("container of forward %s removed on the server: removing the forward", f["id"])
                    writer.close()
                    asyncio.ensure_future(self.remove(f["id"]))
                    return
                host, port = target
                r2, w2 = await conn.open_connection(host, port)  # type: ignore[attr-defined]
                self.status[f["id"]] = ""
            except Exception as e:
                signed_out = isinstance(e, ForwardError) and str(e).startswith("Signed out")
                self.status[f["id"]] = str(e) if signed_out else f"Can't reach {host}:{port} on the server: {e}"
                writer.close()
                return

            async def pipe(r, w):
                try:
                    while data := await r.read(65536):
                        w.write(data)
                        await w.drain()
                except Exception:
                    pass
                finally:
                    try:
                        w.write_eof() if w.can_write_eof() else w.close()
                    except Exception:
                        pass

            await asyncio.gather(pipe(reader, w2), pipe(r2, writer))
            writer.close()
            w2.close()

        used = {s.sockets[0].getsockname()[1] for s in self._relays.values() if s.sockets}
        for port in RELAY_PORTS:
            if port in used:
                continue
            try:
                self._relays[f["id"]] = await asyncio.start_server(handle, "0.0.0.0", port)
                return port
            except OSError:
                continue
        raise ForwardError("No free relay port")

    def _renamed(self, f: dict, info: dict) -> None:
        """Keep the target's name current (the AI tools match forwards to containers; a renamed target
        would otherwise look like someone else's)."""
        name = (info.get("Name") or "").lstrip("/")
        if name and name != f["target"]["name"]:
            f["target"]["name"] = name
            if f["id"] in self.items:
                self._save()

    async def _remote_target(self, conn, f: dict) -> tuple[str, int] | None:
        """(host, port) to dial on the server for a remote forward, looked up now; None if the container is gone.
        By id, else by name (Compose keeps the name when it recreates a container)."""
        cfg = engines.registry.engines.get(f["remote"]["engineId"])
        if cfg is None:
            raise ForwardError("That SSH engine was removed")
        info = None
        for ref in dict.fromkeys([f["target"]["id"], f["target"]["name"]]):
            status, body = await docker_get_via(conn, cfg.mode, cfg.socketPath, f"/containers/{quote(ref, safe='')}/json")
            if status == 200 and isinstance(body, dict):
                info = body
                break
            if status != 404:
                raise ForwardError(f"the Docker API on the server answered {status}")
        if info is None:
            return None
        if info["Id"] != f["target"]["id"]:
            f["target"]["id"] = info["Id"]
            self._save()
        self._renamed(f, info)
        host, port = remote_endpoint(info, f["targetPort"])
        f["remote"]["host"], f["remote"]["port"] = host, port
        return host, port

    # ---- keeping container forwards current ------------------------------------------------------
    async def _check_remote(self, fid: str, f: dict) -> None:
        """A remote forward whose container is gone from its server goes away with it (as on a
        connection, in `handle`); a server that can't be reached only sets the problem."""
        async def look() -> tuple[str, int] | None:
            return await self._remote_target(await self._ssh_conn(f["remote"]["engineId"]), f)

        if engines.needs_sign_in(f["remote"]["engineId"]):  # never a login attempt from here
            cfg = engines.registry.engines.get(f["remote"]["engineId"])
            self.status[fid] = signed_out_text(cfg.name if cfg else f["remote"]["engineId"])
            return
        try:
            target = await asyncio.wait_for(look(), 30)
        except Exception as e:
            self.status[fid] = f"Can't check the container on the server: {e or type(e).__name__}"
            return
        if (self.status.get(fid) or "").startswith("Can't check"):
            self.status[fid] = ""
        if target is None:
            log.info("container of forward %s removed on the server: removing the forward", fid)
            await self.remove(fid)

    async def _watch(self) -> None:
        rounds = 0
        try:
            await self._me()
            await self._leave_network()  # left by a run that was killed
        except Exception as e:
            log.debug("can't look for a forward network left behind: %s", e)
        while True:
            await asyncio.sleep(CHECK_EVERY_S)
            rounds += 1
            try:
                running = {(c.get("Labels") or {}).get(FORWARD_LABEL) for c in await self._helpers() if c.get("State") == "running"}
            except Exception as e:
                log.debug("can't list the forward helpers: %s", e)
                continue  # the engine doesn't answer: nothing can be checked or started
            for fid, f in list(self.items.items()):
                if f["kind"] == "remote":
                    if fid not in running:  # it never started, or somebody removed it
                        await self._again(fid, f)
                    if rounds % REMOTE_CHECK_ROUNDS == 0:  # over SSH: less often
                        await self._check_remote(fid, f)
                    continue
                if f["kind"] != "container":
                    continue
                try:
                    async with self._lock:
                        if self.items.get(fid) is not f:
                            continue  # removed while this waited
                        target = f["target"]["id"]
                        try:
                            upstream, _ = await self._container_upstream(f)
                        except ForwardError as e:
                            if f["target"]["id"] != target:
                                continue  # recreated meanwhile (retarget): checked again next round
                            if isinstance(e, ContainerGone):
                                log.info("container of forward %s removed: removing the forward", fid)
                                await self._stop(fid)
                                self.items.pop(fid, None)
                                self.status.pop(fid, None)
                                self._save()
                            else:
                                self.status[fid] = str(e)
                            continue
                        if list(upstream) != f.get("_upstream") or self.status.get(fid) or fid not in running:
                            await self._retry(fid, f)  # new IP after a restart, or recovering
                except Exception as e:
                    self.status[fid] = str(e)

    async def _again(self, fid: str, f: dict) -> None:
        async with self._lock:
            if self.items.get(fid) is not f:
                return  # removed meanwhile
            try:
                await self._retry(fid, f)
            except Exception as e:
                self.status[fid] = str(e)

    async def _retry(self, fid: str, f: dict) -> None:
        """Stop and start a forward again; after a failure, only once a growing pause is over."""
        due, pause = self._pauses.get(fid, (0.0, 0.0))
        if time.monotonic() < due:
            return
        try:
            await self._stop(fid)
            await self._start(f)
            self._pauses.pop(fid, None)
        except Exception:
            pause = min(max(2 * pause, 2 * CHECK_EVERY_S), RETRY_MAX_S)
            self._pauses[fid] = (time.monotonic() + pause, pause)
            raise

    # ---- API ---------------------------------------------------------------------------------------
    def list(self) -> list[dict]:
        return [{**{k: v for k, v in f.items() if not k.startswith("_")}, "problem": self.status.get(f["id"], "")} for f in self.items.values()]

    async def add_container(self, container_id: str, target_port: int, host_port: int) -> dict:
        info = await self.docker._query_json(f"containers/{container_id}/json")
        f = {
            "id": secrets.token_hex(6),
            "kind": "container",
            "hostPort": host_port,
            "targetPort": target_port,
            "target": {"id": info["Id"], "name": info["Name"].lstrip("/")},
            "createdAt": time.time(),
        }
        return await self._add(f)

    async def add_remote(self, engine_id: str, container: dict, target_port: int, host_port: int) -> dict:
        """`container`: the inspect data from the SSH engine (the active engine when this is called)."""
        cfg = engines.registry.engines.get(engine_id)
        if engine_id == LOCAL_ID or cfg is None:
            raise ForwardError("Remote forwards need an SSH engine")
        host, port = remote_endpoint(container, target_port)
        f = {
            "id": secrets.token_hex(6),
            "kind": "remote",
            "hostPort": host_port,
            "targetPort": target_port,
            "target": {"id": container["Id"], "name": container["Name"].lstrip("/")},
            "remote": {"engineId": engine_id, "engineName": cfg.name, "host": host, "port": port},
            "createdAt": time.time(),
        }
        return await self._add(f)

    async def _add(self, f: dict) -> dict:
        async with self._lock:
            try:
                await self._start(f)
            except Exception:
                await self._stop(f["id"])
                await self._leave_network()
                raise
            self.items[f["id"]] = f
            self._save()
        return {k: v for k, v in f.items() if not k.startswith("_")}

    def retarget(self, engine_id: str, old_id: str, new_id: str, new_name: str | None = None) -> None:
        """A container was recreated (Pull & recreate, Edit): its forwards follow the new one. Called
        before the old one is removed, so the watch doesn't take its removal for the end of the forward."""
        changed = False
        for f in self.items.values():
            same_engine = engine_id == LOCAL_ID if f["kind"] == "container" else f.get("remote", {}).get("engineId") == engine_id
            if same_engine and f["target"]["id"] == old_id:
                f["target"]["id"] = new_id
                if new_name:
                    f["target"]["name"] = new_name
                f.pop("_upstream", None)  # the watch starts its helper again towards the new container
                changed = True
        if changed:
            self._save()

    async def remove(self, fid: str) -> None:
        async with self._lock:
            await self._stop(fid)
            self.items.pop(fid, None)
            self.status.pop(fid, None)
            self._save()
            await self._leave_network()

    async def remove_for_engine(self, engine_id: str) -> None:
        for fid, f in list(self.items.items()):
            if f["kind"] == "remote" and f["remote"]["engineId"] == engine_id:
                await self.remove(fid)
        conn = self._ssh.pop(engine_id, None)
        if conn is not None:
            conn.close()  # type: ignore[attr-defined]


def _loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def signed_out_text(engine_name: str) -> str:
    return f"Signed out: sign in to {engine_name} to use this forward."


def own_network() -> str:
    return f"pierside-forward-{install_id()}"


def remote_endpoint(container: dict, target_port: int) -> tuple[str, int]:
    """Where to reach a container's port on its server: the published port if there is one (on the
    address it is published on: loopback may be another program's), else its IP."""
    found = []
    for b in ((container.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{target_port}/tcp") or []:
        if b.get("HostPort"):
            ip = b.get("HostIp") or ""
            found.append(("127.0.0.1" if ip in ("", "0.0.0.0", "::") else ip, int(b["HostPort"])))
    if found:
        return next((x for x in found if _loopback(x[0])), found[0])
    nets = (container.get("NetworkSettings") or {}).get("Networks") or {}
    ip = next((n.get("IPAddress") for n in nets.values() if n.get("IPAddress")), None)
    if not ip:
        raise ForwardError("The container has no IP address on the server (is it running?)")
    return ip, target_port


forwards = Forwards()
