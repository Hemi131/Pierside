"""WS /ws/logs/container/{id}: live logs as batched JSON.

server -> {"type": "lines", "lines": [{t, k, s, m}, ...]}
          {"type": "status", "state": "streaming" | "stopped" | "removed"}
          {"type": "dropped", "count": n}      client too slow; oldest pending lines dropped
          {"type": "unreadable", "services": [{svc, message}]}   merged logs: whose logs the engine refuses, and why (all of them, [] = none)
          {"type": "error", "message": str}
"""

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Callable

import aiodocker
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services import hostenv
from app.services.containers import SERVICE_LABEL, project_containers
from app.services.docker_client import query_json
from app.services.logs import LogLine, follow_container_logs, raw_log_lines, transient
from app.ws.common import accept_authorized

router = APIRouter()
log = logging.getLogger("pierside.ws.logs")

FLUSH_S = 0.05
MAX_PENDING = 20_000
MAX_PENDING_CHARS = 16_000_000  # …or this much text: a line can have 64 KB
MESSAGE_LINES, MESSAGE_CHARS = 5000, 1_000_000  # in one message (a single line always fits)


def _size(line: LogLine) -> int:
    return len(line["m"]) + 100


class BatchedSender:
    """Coalesces lines and sends at most every FLUSH_S; drops oldest if the client can't keep up."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.pending: deque[LogLine] = deque()
        self.chars = 0
        self.dropped = 0
        self.wake = asyncio.Event()

    def add(self, lines: list[LogLine]) -> None:
        for line in lines:
            self.pending.append(line)
            self.chars += _size(line)
        while len(self.pending) > MAX_PENDING or self.chars > MAX_PENDING_CHARS:
            self.chars -= _size(self.pending.popleft())
            self.dropped += 1
        self.wake.set()

    def _next(self) -> list[LogLine]:
        """The next message's lines."""
        chunk: list[LogLine] = []
        room = MESSAGE_CHARS
        while self.pending and len(chunk) < MESSAGE_LINES and (not chunk or _size(self.pending[0]) <= room):
            line = self.pending.popleft()
            size = _size(line)
            self.chars -= size
            room -= size
            chunk.append(line)
        return chunk

    async def run(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            await asyncio.sleep(FLUSH_S)
            if self.dropped:
                await self.ws.send_json({"type": "dropped", "count": self.dropped})
                self.dropped = 0
            while self.pending:
                await self.ws.send_json({"type": "lines", "lines": self._next()})


async def run_until_disconnect(ws: WebSocket, *coros, on_message: Callable[[str], None] | None = None) -> None:
    """Run producer coroutines until they finish or the client disconnects, then cancel all.
    What the client sends meanwhile goes to `on_message`, if any."""

    async def drain():
        while True:
            text = await ws.receive_text()
            if on_message:
                on_message(text)

    tasks = [asyncio.create_task(c) for c in coros] + [asyncio.create_task(drain())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            exc = t.exception()
            if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                raise exc
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/ws/logs/container/{cid}")
async def ws_container_logs(ws: WebSocket, cid: str):
    if not await accept_authorized(ws):
        return
    tail = ws.query_params.get("tail", "1000")
    sender = BatchedSender(ws)

    async def status(state: str):
        # Flush lines first so status ordering is preserved.
        sender.wake.set()
        await asyncio.sleep(FLUSH_S * 2)
        await ws.send_json({"type": "status", "state": state})

    async def produce():
        async for batch in follow_container_logs(cid, tail=tail, on_status=status):
            sender.add(batch)
        # Container removed: keep the socket open (client shows the state) until it disconnects.
        await asyncio.Event().wait()

    try:
        await run_until_disconnect(ws, produce(), sender.run())
    except aiodocker.DockerError as e:
        await _send_error(ws, e.message if isinstance(e.message, str) else str(e.message))
    except Exception as e:
        log.exception("logs ws failed")
        await _send_error(ws, str(e))


REORDER_HOLD_S = 0.3  # lines are held this long so streams that arrive slightly late sort correctly
INITIAL_HOLD_S = 2.0  # at the start, the tails of all streams are held this long and sorted together
PROJECT_POLL_S = 2.0
UNREADABLE_RETRY_S = 60.0  # logs the engine refuses (--log-driver none) are asked for again after this, or when the container's state changes


async def _look(ask):
    """`await ask()`, tried again while the engine can't be reached: the followers survive a dropped
    connection too, and an error here would end the whole view."""
    while True:
        try:
            return await ask()
        except Exception as e:
            if not transient(e):
                raise
            log.info("merged logs: %s; looking again", e)
            await asyncio.sleep(PROJECT_POLL_S)


class ReorderBuffer:
    """Holds lines briefly and releases them sorted by engine timestamp (ties: arrival order)."""

    def __init__(self, sink: BatchedSender) -> None:
        self.sink = sink
        self.pending: deque[tuple[float, int, LogLine]] = deque()
        self.chars = 0
        self.seq = 0
        # A slow service's tail can arrive a second after a fast one's newer lines: hold the start longer.
        self.start_until = time.monotonic() + INITIAL_HOLD_S

    def add(self, lines: list[LogLine]) -> None:
        now = time.monotonic()
        for line in lines:
            self.pending.append((now, self.seq, line))
            self.chars += _size(line)
            self.seq += 1
        while self.chars > MAX_PENDING_CHARS:  # the start's hold, or a flood within the short one
            self.chars -= _size(self.pending.popleft()[2])
            self.sink.dropped += 1

    async def run(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            if not self.pending or time.monotonic() < self.start_until:
                continue
            cutoff = time.monotonic() - REORDER_HOLD_S
            ready = []
            while self.pending and self.pending[0][0] <= cutoff:  # in the order they came
                ready.append(self.pending.popleft())
                self.chars -= _size(ready[-1][2])
            if not ready:
                continue
            ready.sort(key=lambda p: (p[2]["k"], p[1]))
            self.sink.add([p[2] for p in ready])


def _service_labels(containers: list[dict]) -> dict[str, str]:
    """container id -> display name: service, or service-N when a service has several replicas."""
    by_service: dict[str, list[dict]] = {}
    for c in containers:
        svc = (c.get("Labels") or {}).get(SERVICE_LABEL) or hostenv.own_name(c) or "?"
        by_service.setdefault(svc, []).append(c)
    out = {}
    for svc, cs in by_service.items():
        for c in cs:
            num = (c.get("Labels") or {}).get("com.docker.compose.container-number")
            out[c["Id"]] = f"{svc}-{num}" if len(cs) > 1 and num else svc
    return out


@router.websocket("/ws/logs/project/{name}")
async def ws_project_logs(ws: WebSocket, name: str):
    """Merged logs of all containers in a compose project; each line carries `svc`."""
    if not await accept_authorized(ws):
        return
    tail = ws.query_params.get("tail", "1000")
    sender = BatchedSender(ws)
    reorder = ReorderBuffer(sender)
    followers: dict[str, asyncio.Task] = {}
    unreadable: dict[str, tuple[str, str, float]] = {}  # container: why, its state then, when to ask again

    async def follow(cid: str, label_of: dict[str, str], state: str):
        try:
            async for batch in follow_container_logs(cid, tail=tail):
                unreadable.pop(cid, None)
                svc = label_of.get(cid, cid[:12])
                for line in batch:
                    line["svc"] = svc  # type: ignore[typeddict-unknown-key]
                reorder.add(batch)
        except aiodocker.DockerError as e:  # not a removed container: follow_container_logs just ends then
            reason = e.message if isinstance(e.message, str) else str(e.message)
            unreadable[cid] = (reason, state, time.monotonic() + UNREADABLE_RETRY_S)
        finally:
            followers.pop(cid, None)

    async def watch_project():
        labels: dict[str, str] = {}
        sent: list[str] | None = None
        told: list[dict] = []
        while True:
            containers = await _look(lambda: project_containers(name))
            labels.clear()
            labels.update(_service_labels(containers))
            for c in containers:
                cid, state = c["Id"], c.get("State") or ""
                why = unreadable.get(cid)
                if cid not in followers and (not why or state != why[1] or time.monotonic() > why[2]):
                    followers[cid] = asyncio.create_task(follow(cid, labels, state))
            for cid in unreadable.keys() - labels.keys():
                del unreadable[cid]
            services = sorted(set(labels.values()))
            if services != sent:
                sent = services
                await ws.send_json({"type": "services", "services": services})
            now = sorted(({"svc": labels[cid], "message": why[0]} for cid, why in unreadable.items()), key=lambda u: u["svc"])
            if now != told:
                told = now
                await ws.send_json({"type": "unreadable", "services": now})
            await asyncio.sleep(PROJECT_POLL_S)

    try:
        await run_until_disconnect(ws, watch_project(), reorder.run(), sender.run())
    except Exception as e:
        log.exception("project logs ws failed")
        await _send_error(ws, str(e))
    finally:
        for t in list(followers.values()):
            t.cancel()
        await asyncio.gather(*followers.values(), return_exceptions=True)


async def _send_error(ws: WebSocket, message: str) -> None:
    try:
        await ws.send_json({"type": "error", "message": message})
        await ws.close()
    except Exception:
        pass


# ---- Swarm service / stack logs ----------------------------------------------------------------

_DETAILS_PREFIX = "com.docker.swarm."


def _split_details(line: LogLine) -> dict[str, str]:
    """With details=1, service log messages start with 'k=v,k=v <message>'."""
    msg = line["m"]
    if not msg.startswith(_DETAILS_PREFIX):
        return {}
    details, _, rest = msg.partition(" ")
    line["m"] = rest
    out = {}
    for kv in details.split(","):
        k, _, v = kv.partition("=")
        out[k] = v
    return out


async def _follow_service(sid: str, tail: str, on_batch, label_for_task) -> None:
    """Follow one service's logs (all tasks), reopening after the stream ends while the service exists."""
    # A service stream interleaves its tasks with slightly out-of-order timestamps, so dedupe per
    # task (only relevant after a reopen) instead of against one global watermark.
    last_by_task: dict[str, int] = {}
    seen_by_task: dict[str, int] = {}  # as of the last reopen: only those lines are duplicates
    first = True
    while True:
        try:
            svc = await query_json(f"services/{sid}")
        except Exception as e:
            if isinstance(e, aiodocker.DockerError) and e.status == 404:
                return  # service removed
            if not transient(e):
                raise
            await asyncio.sleep(2.0)
            continue
        tty = bool(((svc.get("Spec") or {}).get("TaskTemplate") or {}).get("ContainerSpec", {}).get("TTY"))
        params = {"follow": "1", "stdout": "1", "stderr": "1", "timestamps": "1", "details": "1"}
        if first:
            params["tail"] = tail
        else:
            seen_by_task = dict(last_by_task)
            since = max(max(last_by_task.values(), default=0) - 2_000_000_000, 0)
            params["since"] = f"{since // 1_000_000_000}.{since % 1_000_000_000:09d}"
        try:
            async for batch in raw_log_lines(sid, tty, params, path=f"services/{sid}/logs"):
                out = []
                for line in batch:
                    task = _split_details(line).get("com.docker.swarm.task.id", "")
                    if line["k"] and line["k"] <= seen_by_task.get(task, 0):
                        continue
                    if line["k"]:
                        last_by_task[task] = max(line["k"], last_by_task.get(task, 0))
                    line["svc"] = await label_for_task(task)  # type: ignore[typeddict-unknown-key]
                    out.append(line)
                if out:
                    on_batch(out)
        except Exception as e:
            if not transient(e):
                raise
            log.info("log stream of service %s broke (%s); reopening", sid[:12], e)  # from the last line
        first = first and not last_by_task
        await asyncio.sleep(1.0)


class _TaskLabels:
    """task id -> 'service.slot' (service name without the stack prefix), refreshed on unknown ids."""

    def __init__(self, filters: dict) -> None:
        self.filters = filters
        self.map: dict[str, str] = {}
        self.active: set[str] = set()
        self.lock = asyncio.Lock()
        self.last_refresh = 0.0

    async def refresh(self) -> None:
        services = {s["ID"]: s for s in await query_json("services", params={"filters": json.dumps({k: v for k, v in self.filters.items() if k != "service"})})}
        tasks = await query_json("tasks", params={"filters": json.dumps(self.filters)})
        fresh: dict[str, str] = {}
        self.active: set[str] = set()
        for t in tasks:
            svc = services.get(t.get("ServiceID")) or {}
            spec = svc.get("Spec") or {}
            name = spec.get("Name") or t.get("ServiceID", "")[:12]
            stack = (spec.get("Labels") or {}).get("com.docker.stack.namespace")
            if stack and name.startswith(stack + "_"):
                name = name[len(stack) + 1 :]
            slot = t.get("Slot")
            label = f"{name}.{slot}" if slot else f"{name}.{(t.get('NodeID') or '')[:6]}"
            fresh[t["ID"]] = label
            if t.get("DesiredState") == "running":
                self.active.add(label)
        self.map = fresh
        self.last_refresh = time.monotonic()

    async def __call__(self, task_id: str) -> str:
        if task_id not in self.map and time.monotonic() - self.last_refresh > 1.0:
            async with self.lock:
                if task_id not in self.map:
                    await self.refresh()
        return self.map.get(task_id, task_id[:12] or "?")


async def _swarm_logs(ws: WebSocket, service_ids_fn, task_filters: dict) -> None:
    tail = ws.query_params.get("tail", "500")
    sender = BatchedSender(ws)
    reorder = ReorderBuffer(sender)
    labels = _TaskLabels(task_filters)
    followers: dict[str, asyncio.Task] = {}

    async def watch():
        sent = None
        while True:
            ids = await _look(service_ids_fn)
            for sid in ids:
                if sid not in followers or followers[sid].done():
                    followers[sid] = asyncio.create_task(_follow_service(sid, tail, reorder.add, labels))
            await _look(labels.refresh)
            names = sorted(labels.active)
            if names != sent:
                sent = names
                await ws.send_json({"type": "services", "services": names})
            await asyncio.sleep(PROJECT_POLL_S)

    try:
        await run_until_disconnect(ws, watch(), reorder.run(), sender.run())
    except Exception as e:
        log.exception("swarm logs ws failed")
        await _send_error(ws, str(e))
    finally:
        for t in followers.values():
            t.cancel()
        await asyncio.gather(*followers.values(), return_exceptions=True)


@router.websocket("/ws/logs/service/{sid}")
async def ws_service_logs(ws: WebSocket, sid: str):
    if not await accept_authorized(ws):
        return
    try:
        svc = await query_json(f"services/{sid}")
    except aiodocker.DockerError as e:
        await _send_error(ws, str(e.message))
        return

    async def ids():
        return [svc["ID"]]

    labels = (svc.get("Spec") or {}).get("Labels") or {}
    stack = labels.get("com.docker.stack.namespace")
    filters = {"service": [svc["ID"]]}
    if stack:
        filters["label"] = [f"com.docker.stack.namespace={stack}"]
    await _swarm_logs(ws, ids, filters)


@router.websocket("/ws/logs/stack/{name}")
async def ws_stack_logs(ws: WebSocket, name: str):
    if not await accept_authorized(ws):
        return
    label = {"label": [f"com.docker.stack.namespace={name}"]}

    async def ids():
        return [s["ID"] for s in await query_json("services", params={"filters": json.dumps(label)})]

    await _swarm_logs(ws, ids, label)
