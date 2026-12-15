"""Engine management: list, probe (host-key + docker check), add, remove, activate; and a short
status of any engine without switching to it."""

import asyncio
import re

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from app.services import containers as containers_svc
from app.services import builds, credentials, docker_client, imageupdates, scanner
from app.services.mcp_access import clients as mcp_clients, profiles as mcp_profiles
from app.services.engines import LOCAL_ID, EngineConfig, EngineError, engines, probe, server_host_key
from app.services.helper import forget_helpers, remove_all_helpers
from app.services.hub import hub
from app.services.watch import watch
from app.services.composereg import registry as composereg
from app.services.forwards import forwards

router = APIRouter(prefix="/engines", tags=["engines"])


class SshParams(BaseModel):
    name: str = ""
    host: str
    port: int = 22
    user: str = "root"
    privateKey: str = ""
    passphrase: str = ""
    password: str = ""
    socketPath: str = "/var/run/docker.sock"
    mode: str = "auto"  # auto | socket | stdio
    publicHost: str = ""


def _check_color(v: str | None) -> str | None:
    """Engine colour: "#rrggbb", or "" for none."""
    if not v:
        return v
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
        raise ValueError("color must be #rrggbb")
    return v.lower()


class AddEngine(SshParams):
    hostKey: str  # confirmed by the user after /probe
    resolvedMode: str  # socket | stdio, as returned by /probe
    color: str = ""

    @field_validator("color")
    @classmethod
    def _color(cls, v: str) -> str:
        return _check_color(v)


class UpdateEngine(BaseModel):
    name: str | None = None
    color: str | None = None

    @field_validator("color")
    @classmethod
    def _color(cls, v: str | None) -> str | None:
        return _check_color(v)


def _err(e: Exception) -> HTTPException:
    return HTTPException(400, str(e))


@router.get("")
async def list_engines():
    return {"engines": engines.list(), "active": engines.active_meta(), "error": engines.error}


class HostKeyParams(BaseModel):
    host: str
    port: int = 22


@router.post("/host-key")
async def host_key(p: HostKeyParams):
    """Step 1 of adding an engine: the server's host key, without logging in."""
    try:
        return await server_host_key(p.host.strip(), p.port)
    except EngineError as e:
        raise _err(e)


class ProbeParams(SshParams):
    hostKey: str  # confirmed by the user after /host-key: credentials go only to this server


@router.post("/probe")
async def probe_engine(p: ProbeParams):
    if not p.privateKey and not p.password:
        raise HTTPException(400, "Provide a private key or a password")
    try:
        return await probe(p.host.strip(), p.port, p.user.strip(), p.privateKey or None, p.passphrase, p.password, p.socketPath.strip(), p.mode, p.hostKey.strip())
    except EngineError as e:
        raise _err(e)
    except Exception as e:  # never a bare 500 for a connection test
        raise HTTPException(400, f"Connection test failed: {e or type(e).__name__}")


@router.post("")
async def add_engine(p: AddEngine):
    if p.resolvedMode not in ("socket", "stdio"):
        raise HTTPException(400, "Invalid connection mode")
    cfg = EngineConfig(
        id="",
        name=p.name.strip() or f"{p.user}@{p.host}",
        host=p.host.strip(),
        port=p.port,
        user=p.user.strip(),
        socketPath=p.socketPath.strip(),
        mode=p.resolvedMode,
        publicHost=p.publicHost.strip(),
        hostKey=p.hostKey.strip(),
        passphrase=p.passphrase,
        password=p.password,
        color=p.color,
    )
    return engines.add(cfg, p.privateKey or None).public()


@router.patch("/{engine_id}")
async def update_engine(engine_id: str, p: UpdateEngine):
    try:
        engines.update(engine_id, p.name, p.color)
    except EngineError as e:
        raise _err(e)
    if engine_id == engines.active_id:
        hub.refresh_engine_meta()
    return {"ok": True}


@router.delete("/{engine_id}")
async def remove_engine(engine_id: str):
    if engine_id == LOCAL_ID:
        raise HTTPException(400, "The local engine can't be removed")
    try:
        engines.remove(engine_id)
    except EngineError as e:
        raise _err(e)
    composereg.forget_engine(engine_id)  # its remembered compose projects go with it
    await forwards.remove_for_engine(engine_id)  # and its port forwards
    mcp_profiles.forget_engine(engine_id)  # and the AI access connections set up for it
    await mcp_clients.close(engine_id)  # also a pull or Compose run still going on it
    await watch.forget(engine_id)  # and its background watching
    scanner.forget_engine(engine_id)  # and where its scanner came from
    imageupdates.forget_engine(engine_id)  # and its image update results
    builds.forget_engine(engine_id)  # and the builds Pierside ran there
    credentials.forget_engine(engine_id)  # and the server's docker logins read for it (memory only)
    return {"ok": True}


async def _before_switch() -> None:
    """Runs while the Docker client still points at the engine being left: end its open shells (their
    clean-up kills the processes there) and remove Pierside's helpers there."""
    from app.ws.exec import close_all_sessions  # late: the ws modules import routers' helpers
    from app.services import hostperf, snapshot

    try:
        await asyncio.gather(close_all_sessions(), hostperf.release_for_switch())
        await snapshot.drop_all()  # stopped containers' snapshots there (after their shells ended)
        await remove_all_helpers()
    finally:
        # Cut short (the engine being left is unreachable, see EngineManager.activate): what was left
        # there can't be reached anyway, and the new engine mustn't be asked about it.
        hostperf.forget_helper()
        forget_helpers()


async def _switch(url: str) -> None:
    await docker_client.close_docker()  # next get_docker() connects to `url`
    containers_svc.invalidate()
    try:
        from app.routers.volumes import invalidate_sizes

        invalidate_sizes()
    except Exception:
        pass
    await hub.restart()


class CancelSwitch(BaseModel):
    engine: str


@router.post("/switch/cancel")
async def cancel_switch(body: CancelSwitch):
    """Stop a switch to this engine that is still connecting (an offline server would hold it until the
    time limit) or waiting for another switch to finish."""
    return {"cancelled": engines.cancel_switch(body.engine)}


@router.post("/{engine_id}/activate")
async def activate_engine(engine_id: str):
    try:
        await engines.activate(engine_id, _switch, _before_switch)
    except EngineError as e:
        raise _err(e)
    except Exception as e:
        raise HTTPException(502, f"Couldn't connect: {e}")
    return {"ok": True, "active": engines.active_meta()}
