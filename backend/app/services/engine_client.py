"""A Docker client of its own to one engine, for background work that must outlive an engine switch
(image copies, vulnerability scans): the local socket, or a separate SSH tunnel with its own socket file."""

import asyncio
import os

import aiodocker

from app.services.docker_client import new_client
from app.services.engines import LOCAL_ID, LOCAL_URL, SOCK_DIR, EngineError, Tunnel, engines


async def open_engine(engine_id: str, purpose: str) -> tuple[aiodocker.Docker, Tunnel | None]:
    """(docker client, tunnel or None). `purpose` names the tunnel's socket file (unique per job), so it
    never shares the active engine's tunnel. Close both with close_engine."""
    if engine_id == LOCAL_ID:
        return new_client(LOCAL_URL), None
    cfg = engines.registry.engines.get(engine_id)
    if cfg is None:
        raise EngineError("Unknown engine")
    engines.credentials(cfg)  # signed out: NeedsSignIn now, without a login attempt
    os.makedirs(SOCK_DIR, exist_ok=True)
    tunnel = Tunnel(cfg, patient=True)
    tunnel.path = os.path.join(SOCK_DIR, f"{cfg.id}-{purpose}.sock")
    try:
        await tunnel.start()
    except BaseException:  # the caller never gets the tunnel to stop: do it here (SSH connection, socket file)
        await asyncio.shield(tunnel.stop())
        raise
    return new_client(tunnel.url), tunnel


async def close_engine(docker: aiodocker.Docker | None, tunnel: Tunnel | None) -> None:
    if docker is not None:
        await docker.close()
    if tunnel is not None:
        await tunnel.stop()
