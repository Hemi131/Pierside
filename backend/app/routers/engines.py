"""Engine management: list, probe (host-key + docker check), add, remove, activate; and a short
status of any engine without switching to it."""

import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from app.services import containers as containers_svc
from app.services import builds, credentials, docker_client, imageupdates, recreate, remotecli, scanner
from app.services.mcp_folders import folders as mcp_folders
from app.services.mcp_access import clients as mcp_clients, profiles as mcp_profiles
from app.services.engines import LOCAL_ID, EngineConfig, EngineError, NeedsSignIn, engines, key_path, probe, server_host_key
from app.services.helper import forget_helpers, remove_all_helpers, stale_helpers
from app.services.hub import hub
from app.services.notifications import notifications
from app.services.watch import watch
from app.services.composereg import registry as composereg
from app.services.forwards import forwards

log = logging.getLogger("pierside.engines")
LEFT_BEHIND_S = 5  # to list what an earlier stay left on an engine, during the switch to it
LEFT_LATER_S = 60  # the same in the background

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
    remember: bool = False  # the password / passphrase: saved, or kept only until the backend restarts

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


def sign_in_needed(e: NeedsSignIn) -> HTTPException:
    """The answer for an SSH engine that can't connect until the user signs in: the UI offers its sign-in
    dialog (also main.py's handler for NeedsSignIn raised anywhere else)."""
    return HTTPException(409, {"message": str(e), "needsCredentials": True, "engine": e.engine_id, "reason": e.reason})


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
    return engines.add(cfg, p.privateKey or None, p.remember).public()


class Credentials(BaseModel):
    privateKey: str = ""  # left out with a key stored: sign in with the passphrase only
    passphrase: str = ""
    password: str = ""
    remember: bool = False  # the password / passphrase: saved, or kept only until the backend restarts


@router.put("/{engine_id}/credentials")
async def set_credentials(engine_id: str, p: Credentials):
    """Sign in to an engine: one imported without its secrets, one whose password / passphrase wasn't
    remembered across a restart, one whose server refused it; or replace its key or password. Tested
    first against the host key pinned when it was added, so they go only to that server; a refusal here
    is the user's own single attempt (never marked as refused)."""
    cfg = engines.registry.engines.get(engine_id)
    if cfg is None:
        raise HTTPException(404, "Unknown engine")
    key_text = p.privateKey or None
    if key_text is None and not p.password:
        if not cfg.hasKey:
            raise HTTPException(400, "Provide a private key or a password")
        try:  # the passphrase for the key Pierside has
            with open(key_path(cfg.id), encoding="utf-8") as f:
                stored_key = f.read()
        except OSError:
            raise HTTPException(400, "Pierside's copy of the key is gone: provide the private key again")
    else:
        stored_key = key_text
    try:
        await probe(cfg.host, cfg.port, cfg.user, stored_key, p.passphrase, "" if stored_key else p.password, cfg.socketPath, cfg.mode, cfg.hostKey)
    except EngineError as e:
        raise _err(e)
    except Exception as e:  # never a bare 500 for a connection test
        raise HTTPException(400, f"Connection test failed: {e or type(e).__name__}")
    engines.set_credentials(engine_id, key_text, p.passphrase, "" if stored_key else p.password, p.remember)
    reconnected = None
    if engine_id == engines.active_id and (engines.tunnel is None or not engines.tunnel.connected):
        # The active engine never connected (signed out since the backend started): connect it now.
        try:
            await engines.activate(engine_id, _switch)
            reconnected = True
        except Exception as e:
            reconnected = False
            engines.error = str(e)
    return {**cfg.public(), "reconnected": reconnected}


@router.delete("/{engine_id}/credentials")
async def forget_credentials(engine_id: str, what: str):
    """Forget the password / passphrase (`what=secret`: saved and in memory) or the key (`what=key`, with
    its passphrase). The server's authorized_keys isn't touched."""
    if engine_id not in engines.registry.engines:
        raise HTTPException(404, "Unknown engine")
    try:
        await engines.forget(engine_id, what)
        remotecli.close_engine(engine_id)
    except EngineError as e:
        raise _err(e)
    if engine_id == engines.active_id:
        hub.refresh_engine_meta()
    return engines.registry.engines[engine_id].public()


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
    from app.services import hostfs

    hostfs.forget_engine(engine_id)  # what was allowed there (root terminal, Docker for Server files)
    composereg.forget_engine(engine_id)  # its remembered compose projects go with it
    await forwards.remove_for_engine(engine_id)  # and its port forwards
    mcp_profiles.forget_engine(engine_id)  # and the AI access connections set up for it
    remotecli.close_engine(engine_id)  # its builds, pushes and Compose runs
    await mcp_clients.close(engine_id)  # also a pull or Compose run still going on it
    mcp_folders.forget_engine(engine_id)  # and the folders those connections could write to there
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
    await asyncio.gather(hub.restart(), _sweep_left_behind())


_sweeping: set[asyncio.Task] = set()
_unswept = False  # the active engine couldn't say what was left on it: asked again when it answers


def sweep_later() -> None:
    """The active engine didn't list its leftovers at the backend's start (away, or too slow to wait for)."""
    global _unswept
    _unswept = True


def engine_answers(was_lost: bool) -> None:
    """The active engine answers (the hub, each time it connects): what could only wait for that."""
    from app.ws.exec import end_left_behind  # late, as in _before_switch

    notifications.engine_answers(engines.active_id)
    if was_lost:
        recreate.engine_ready(engines.active_id)
    jobs = [end_left_behind(engines.active_id, docker_client.get_docker())]
    if _unswept:
        jobs.append(_sweep_left_behind(LEFT_LATER_S))
    for job in jobs:
        task = asyncio.create_task(job, name="engine-answers")
        _sweeping.add(task)
        task.add_done_callback(_sweeping.discard)


async def _sweep_left_behind(limit: float = LEFT_BEHIND_S) -> None:
    """What an earlier stay on this engine couldn't remove (Pierside was ended there, the server was out of
    reach): listed now, for at most a moment, and removed in the background. As at the backend's own start,
    only what is listed goes."""
    global _unswept
    from app.services import snapshot

    _unswept = False
    try:
        async with asyncio.timeout(limit):
            helpers, images = await asyncio.gather(stale_helpers(before=True), snapshot.stale_images(before=True))
    except Exception as e:
        log.debug("can't look for what was left on this engine: %s", e)
        _unswept = True
        return
    if not helpers and not images:
        return

    async def sweep(docker) -> None:
        await remove_all_helpers(only=helpers)
        await snapshot.sweep_images(only=images, docker=docker)  # after their throwaways

    task = asyncio.create_task(sweep(docker_client.get_docker()), name="left-behind")
    _sweeping.add(task)
    task.add_done_callback(_sweeping.discard)


class CancelSwitch(BaseModel):
    engine: str


@router.post("/switch/cancel")
async def cancel_switch(body: CancelSwitch):
    """Stop a switch to this engine that is still connecting (an offline server would hold it until the
    time limit) or waiting for another switch to finish."""
    return {"cancelled": engines.cancel_switch(body.engine)}


async def _would_lose(engine_id: str) -> list[dict]:
    """What a switch away (or a reconnect, which keeps the shells) would break off or delete, in any window."""
    from app.services import hostfs, snapshot

    return [*(await snapshot.unwritten() if engine_id != engines.active_id else []), *hostfs.under_way()]


@router.post("/{engine_id}/activate")
async def activate_engine(engine_id: str, lose: bool = False):
    """`lose`: the user was shown what the switch loses (409 wouldLose) and wants it all the same."""
    # Signed out (imported without its secrets, a password kept only until a restart, refused): the UI
    # asks the user to sign in and switches then (main.py's NeedsSignIn handler: 409 needsCredentials).
    try:
        engines.require_signed_in(engine_id)
        if not lose and (losing := await _would_lose(engine_id)):
            raise HTTPException(409, {"message": "Switching now would lose work on the current engine", "wouldLose": losing})
        await engines.activate(engine_id, _switch, _before_switch)
    except NeedsSignIn as e:
        raise sign_in_needed(e)
    except EngineError as e:
        raise _err(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Couldn't connect: {e}")
    recreate.engine_ready(engine_id)
    return {"ok": True, "active": engines.active_meta()}
