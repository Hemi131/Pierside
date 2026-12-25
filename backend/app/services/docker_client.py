"""Shared aiodocker client and low-level helpers."""

import asyncio
import inspect
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiodocker
import aiohttp

from app.services import pageengine

# aiodocker's `_query` (0.27) yields the response and never releases it. A body read to its end gives the
# connection back by itself, but one left unfinished (a stats / logs / events stream cancelled when its
# container stops or its page closes, an exception halfway) kept its connection out of the pool until
# garbage collection, and over SSH its channel open with Docker still streaming into it. With Swarm and CI
# runner containers coming and going that used up all 100 and froze every request (2026-12-16).
# Released here for every client, also aiodocker's own helpers: an unfinished body closes the connection.
_unpatched_query = aiodocker.Docker._query


@asynccontextmanager
async def _query_released(self, *args, **kwargs):
    async with _unpatched_query(self, *args, **kwargs) as resp:
        try:
            yield resp
        finally:
            if inspect.isawaitable(done := resp.release()):  # a no-op awaitable in some aiohttp versions
                await done


if not getattr(aiodocker.Docker._query, "_pierside_released", False):
    _query_released._pierside_released = True  # type: ignore[attr-defined]
    aiodocker.Docker._query = _query_released  # type: ignore[method-assign]

_docker: aiodocker.Docker | None = None

# How long a request waits for a connection to the engine. aiohttp keeps at most 100 per client and
# queues the rest without a limit, so a client whose connections are all held by requests that never end
# (streams, a server that stopped answering) used to freeze every later request; now they fail with
# ConnectionTimeoutError (503, main.py). It only bounds getting the connection, never the answer.
POOL_WAIT_S = 30.0
CLIENT_TIMEOUT = aiohttp.ClientTimeout(connect=POOL_WAIT_S)

# For long-lived streams (events, logs, stats): no total/read timeout.
STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_read=None, connect=POOL_WAIT_S, sock_connect=10)


def new_client(url: str) -> aiodocker.Docker:
    """An aiodocker client with POOL_WAIT_S: use it for every client that serves the UI."""
    return aiodocker.Docker(url=url, timeout=CLIENT_TIMEOUT)


_docker_url: str | None = None


def get_docker() -> aiodocker.Docker:
    """Client for the *active* engine (local socket, or an SSH tunnel's local socket). Refuses (EngineChanged)
    in a request of a page that shows another engine."""
    global _docker, _docker_url
    pageengine.check()
    from app.services.engines import engines  # late import (engines imports nothing from here)

    url = engines.url()
    if _docker is not None and _docker_url != url:
        # Never keep talking to a different engine than the active one (e.g. a client created
        # before the remote engine's tunnel was up).
        stale = _docker
        asyncio.get_running_loop().create_task(stale.close())
        _docker = None
    if _docker is None:
        _docker = new_client(url)
        _docker_url = url
    return _docker


async def close_docker() -> None:
    global _docker
    if _docker is not None:
        await _docker.close()
        _docker = None


async def query_json(path: str, method: str = "GET", params: dict | None = None, data: Any = None) -> Any:
    kwargs: dict[str, Any] = {"method": method, "params": params}
    if data is not None:
        kwargs["data"] = json.dumps(data)
        kwargs["headers"] = {"Content-Type": "application/json"}
    return await get_docker()._query_json(path, **kwargs)


async def stream_json_lines(path: str, params: dict | None = None, method: str = "GET", docker: aiodocker.Docker | None = None,
                            headers: dict | None = None) -> AsyncIterator[dict]:
    """Iterate a newline-delimited JSON stream from the engine (events, stats, pull progress); the
    active engine unless another engine's client is given."""
    async with (docker or get_docker())._query(path, method=method, params=params, headers=headers, timeout=STREAM_TIMEOUT) as resp:
        buf = b""
        async for chunk in resp.content.iter_any():
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if line:
                    yield json.loads(line)
