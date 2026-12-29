"""EngineHub: one Docker events subscription + per-container stats, fanned out to WS clients.

Messages (JSON, `type` field):
  {"type": "engine", "ok": bool, "error"?: str, "info"?: {...}, "unsupported"?: "podman"}
  {"type": "containers", "containers": [...]}        full snapshot, after changes (debounced)
  {"type": "stats", "stats": {id: {...}}, "totals": {...}}   every ~2 s while clients connected
  {"type": "event", "event": {"type", "action", "id", "name", "detail"?, "exitCode"?}}  engine events
  {"type": "event", "event": {"type": "alert", "action": kind, "severity", "name", "id", "detail": text, "serviceId"?}}
      a problem found in those events or in the Swarm tasks (see alerts.py)
  {"type": "event", "event": {"type": "imageUpdates", "action": "checked", "id": engine id}}
      the image update check's result changed (GET /image-updates, services/imageupdates.py)
"""

import asyncio
import logging
import time
from typing import Any

from app.services import containers as containers_svc, imageupdates
from app.services.alerts import _timestamp, alerts, confirm
from app.services.composereg import registry as composereg
from app.services.docker_client import get_docker, new_client, query_json, stream_json_lines
from app.services.engines import engines
from app.services.hostenv import is_podman

log = logging.getLogger("pierside.hub")

DEBOUNCE_S = 0.15
STATS_INTERVAL_S = 2.0
# Live stats use a Docker client of their own (`_stats_client`), so they never take the connections every
# other request needs: one stream per running container used to fill the shared client's 100 and freeze
# the rest of Pierside (an SSH server with ~50 containers plus Swarm / CI runner ones replacing each other).
# Above STREAM_MAX running containers, stats are sampled in turn instead (one-shot reads, SAMPLE_CONCURRENCY
# at a time), and streamed again only at or below STREAM_RESUME, so a CI runner's coming and going doesn't
# flip between the two.
STREAM_MAX = 40
STREAM_RESUME = 30
SAMPLE_CONCURRENCY = 6
SAMPLE_TIMEOUT_S = 10.0
IDLE_SHUTDOWN_S = 10.0
PODMAN_RECHECK_S = 60.0  # an unsupported Podman engine is asked again this rarely
SWARM_WATCH_S = 30.0  # how often the Swarm tasks are looked at for ones that keep failing
# Events after which the image update check looks again (locally; the registry's answers are kept).
_IMAGE_ACTIONS = {"image": ("pull", "tag", "untag", "delete", "load", "import"), "container": ("start", "destroy")}
_IGNORED_ACTIONS = ("exec_create", "exec_start", "exec_die", "top", "attach", "resize", "commit", "archive-path", "extract-to-dir")


def cpu_percent(s: dict) -> float:
    cpu, pre = s.get("cpu_stats") or {}, s.get("precpu_stats") or {}
    try:
        cpu_delta = cpu["cpu_usage"]["total_usage"] - pre["cpu_usage"]["total_usage"]
        sys_delta = cpu["system_cpu_usage"] - pre["system_cpu_usage"]
    except (KeyError, TypeError):
        return 0.0
    online = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {}).get("percpu_usage") or []) or 1
    if sys_delta > 0 and cpu_delta >= 0:
        return cpu_delta / sys_delta * online * 100.0
    return 0.0


def mem_usage(s: dict) -> tuple[int, int]:
    m = s.get("memory_stats") or {}
    usage = m.get("usage") or 0
    st = m.get("stats") or {}
    # Same as the docker CLI: subtract page cache (cgroup v2: inactive_file, v1: total_inactive_file).
    cache = st.get("inactive_file", st.get("total_inactive_file", 0)) or 0
    return max(usage - cache, 0), m.get("limit") or 0


class EngineHub:
    def __init__(self) -> None:
        self.clients: set[asyncio.Queue] = set()
        self.containers: list[dict] = []
        self.engine: dict[str, Any] = {"type": "engine", "ok": False, "error": "connecting"}
        self.stats: dict[str, dict] = {}
        self.info: dict[str, Any] = {}
        self._tasks: list[asyncio.Task] = []
        self._stat_tasks: dict[str, asyncio.Task] = {}
        self._stats_client: Any = None  # aiodocker.Docker for the stats only, and the URL it is for
        self._stats_url: str | None = None
        self._running: set[str] = set()  # containers whose stats are wanted
        self.sampling = False  # True: sampled in turn (`_sample_loop`), False: one stream each
        self._sampler: asyncio.Task | None = None
        self._prev_cpu: dict[str, dict] = {}  # sampling: each container's cpu_stats of the last round
        self._dirty = asyncio.Event()
        self._idle_handle: asyncio.TimerHandle | None = None
        self._lock = asyncio.Lock()

    # ---- client management -------------------------------------------------
    async def add_client(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self.clients.add(q)
        if self._idle_handle:
            self._idle_handle.cancel()
            self._idle_handle = None
        async with self._lock:
            if not self._tasks:
                self._start()
        for msg in self._current():
            q.put_nowait(msg)
        return q

    def _current(self) -> list[dict]:
        """Everything a client needs to show the engine as it is now."""
        if not self.engine.get("ok"):
            return [self.engine]
        return [self.engine, {"type": "containers", "containers": self.containers}, *([self._stats_msg()] if self.stats else [])]

    def remove_client(self, q: asyncio.Queue) -> None:
        self.clients.discard(q)
        if not self.clients and self._idle_handle is None:
            # Keep running briefly so tab switches / StrictMode remounts don't restart everything.
            self._idle_handle = asyncio.get_running_loop().call_later(IDLE_SHUTDOWN_S, lambda: asyncio.ensure_future(self._stop_if_idle()))

    def broadcast(self, msg: dict) -> None:
        for q in list(self.clients):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # Slow client: its backlog goes, and with it perhaps the last container list, which comes again
                # only when something changes. So it gets everything as it is now.
                while not q.empty():
                    q.get_nowait()
                for now in self._current():
                    q.put_nowait(now)
                q.put_nowait(msg)

    # ---- lifecycle -----------------------------------------------------------
    def _start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._events_loop(), name="hub-events"),
            asyncio.create_task(self._refresh_loop(), name="hub-refresh"),
            asyncio.create_task(self._stats_broadcast_loop(), name="hub-stats"),
            asyncio.create_task(self._swarm_watch_loop(), name="hub-swarm-watch"),
            asyncio.create_task(self._image_updates_loop(), name="hub-image-updates"),
        ]

    async def _stop_if_idle(self) -> None:
        self._idle_handle = None
        if self.clients:
            return
        async with self._lock:
            await self._stop_all()
            log.info("hub idle: stopped")

    async def _stop_all(self) -> None:
        """Every task and stats stream / sampler ended, the stats client closed."""
        stat_tasks = list(self._stat_tasks.values()) + ([self._sampler] if self._sampler else [])
        for t in self._tasks + stat_tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, *stat_tasks, return_exceptions=True)
        self._tasks, self._stat_tasks, self._sampler, self.stats = [], {}, None, {}
        self._running, self.sampling, self._prev_cpu = set(), False, {}
        client, self._stats_client, self._stats_url = self._stats_client, None, None
        if client is not None:
            await client.close()

    async def restart(self) -> None:
        """Engine switched: drop all state and streams, reconnect to the new engine."""
        async with self._lock:
            await self._stop_all()
            self.containers = []
            containers_svc.invalidate()
            alerts.reset()
            self.engine = {"type": "engine", "ok": False, "error": "switching engine", "engine": engines.active_meta()}
            self.broadcast(self.engine)
            self.broadcast({"type": "containers", "containers": []})
            if self.clients:
                self._start()

    def refresh_engine_meta(self) -> None:
        """The active engine's name/colour changed: push it without reconnecting."""
        self.engine = {**self.engine, "engine": engines.active_meta()}
        self.broadcast(self.engine)

    async def shutdown(self) -> None:
        self.clients.clear()
        await self._stop_if_idle()

    # ---- engine events -------------------------------------------------------
    async def _events_loop(self) -> None:
        from app.routers.engines import engine_answers  # late: routers depend on services

        backoff = 1.0
        lost = False
        while True:
            try:
                ver = await get_docker().version()
                if is_podman(ver):
                    # Not supported: no container list (the UI's EngineGate explains), checked again rarely.
                    self.engine = {"type": "engine", "ok": False, "unsupported": "podman", "version": ver.get("Version"), "error": "Podman isn't supported","engine": engines.active_meta()}
                    self.broadcast(self.engine)
                    await asyncio.sleep(PODMAN_RECHECK_S)
                    continue
                info = await query_json("info")
                self.info = {"ncpu": info.get("NCPU"), "memTotal": info.get("MemTotal"), "name": info.get("Name"), "os": info.get("OperatingSystem"), "arch": info.get("Architecture")}
                self.engine = {"type": "engine", "ok": True, "version": ver.get("Version"), "info": self.info, "engine": engines.active_meta()}
                self.broadcast(self.engine)
                self._dirty.set()
                engine_answers(lost)
                backoff, lost = 1.0, False
                async for ev in stream_json_lines("events"):
                    self._on_event(ev)
                raise ConnectionError("event stream ended")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("events loop error: %s", e)
                lost = True
                err = engines.error or (engines.tunnel.last_error if engines.tunnel else None) or str(e) or type(e).__name__
                self.engine = {"type": "engine", "ok": False, "error": err, "engine": engines.active_meta()}
                self.broadcast(self.engine)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)

    def _on_event(self, ev: dict) -> None:
        etype = ev.get("Type")
        action, _, detail = (ev.get("Action") or "").partition(":")
        actor = ev.get("Actor") or {}
        attrs = actor.get("Attributes") or {}
        if action in _IGNORED_ACTIONS:
            return
        problem = alerts.on_event(ev)
        if problem and problem["kind"] in ("check-oom", "check-loop"):
            asyncio.ensure_future(self._confirm(problem))
        elif problem:
            self._alert(problem)
        if action in _IMAGE_ACTIONS.get(etype, ()):
            imageupdates.poke()
        if etype == "container":
            containers_svc.invalidate(actor.get("ID"))
            self._dirty.set()
        elif etype == "volume":
            from app.routers.volumes import invalidate_sizes  # late import: routers depend on services

            invalidate_sizes()
        self.broadcast(
            {
                "type": "event",
                "event": {
                    "type": etype,
                    "action": action,
                    "id": actor.get("ID"),
                    "name": attrs.get("name"),
                    # e.g. "unhealthy" for health_status, the exit code for die
                    **({"detail": detail.strip()} if detail else {}),
                    **({"exitCode": attrs["exitCode"]} if "exitCode" in attrs else {}),
                },
            }
        )

    async def _confirm(self, problem: dict) -> None:
        alert = await confirm(problem, lambda cid: query_json(f"containers/{cid}/json"), alerts)
        if alert:
            self._alert(alert)

    def _alert(self, problem: dict) -> None:
        from app.services.watch import watch  # late: watch imports this module

        # An engine watched in the background reports its own alerts, over its own connection, while that is open.
        if not watch.hears(engines.active_id):
            watch.emit(engines.active_id, problem)

    async def _swarm_watch_loop(self) -> None:
        """A failing Swarm task gets a new container each time, maybe on another node, so the
        container events above can't show a service that keeps failing: look at the tasks."""
        while True:
            await asyncio.sleep(SWARM_WATCH_S)
            try:
                info = await query_json("info")
                swarm = info.get("Swarm") or {}
                if swarm.get("LocalNodeState") != "active" or not swarm.get("ControlAvailable"):
                    continue
                tasks, services = await asyncio.gather(query_json("tasks"), query_json("services"))
                names = {s["ID"]: (s.get("Spec") or {}).get("Name") or s["ID"][:12] for s in services}
                now = _timestamp(info.get("SystemTime")) or time.time()
                for problem in alerts.swarm_alerts(tasks, names, now):
                    self._alert(problem)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug("swarm watch: %s", e)

    async def _image_updates_loop(self) -> None:
        """The active engine's image update check: once connected, then every RECHECK_S, and shortly
        after an image was pulled / tagged or a container started / removed (imageupdates.poke)."""
        wake = imageupdates.wake_event()
        while not self.engine.get("ok"):
            await asyncio.sleep(1)
        await asyncio.sleep(imageupdates.DEBOUNCE_S)  # the container list first
        while True:
            wake.clear()
            if self.engine.get("ok") and imageupdates.enabled():
                try:
                    await imageupdates.check_engine(engines.active_id, get_docker())
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.info("image update check: %s", e)
            try:
                await asyncio.wait_for(wake.wait(), imageupdates.RECHECK_S)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(imageupdates.DEBOUNCE_S)

    async def _refresh_loop(self) -> None:
        while True:
            await self._dirty.wait()
            await asyncio.sleep(DEBOUNCE_S)
            self._dirty.clear()
            engine_id = engines.active_id
            try:
                self.containers = await containers_svc.list_containers(all=True)
            except Exception as e:
                log.warning("refresh failed: %s", e)
                continue
            self.broadcast({"type": "containers", "containers": self.containers})
            try:
                if engine_id == engines.active_id:  # not across an engine switch
                    composereg.observe(engine_id, self.containers)  # remember compose file locations
            except Exception as e:
                log.warning("compose registry update failed: %s", e)
            self._sync_stat_streams()

    # ---- stats -----------------------------------------------------------------
    def _stats_docker(self) -> Any:
        """The stats' own client for the active engine (never get_docker()'s: see STREAM_MAX)."""
        url = engines.url()
        if self._stats_client is not None and self._stats_url != url:
            asyncio.get_running_loop().create_task(self._stats_client.close())
            self._stats_client = None
        if self._stats_client is None:
            self._stats_client, self._stats_url = new_client(url), url
        return self._stats_client

    def _sync_stat_streams(self) -> None:
        running = {c["id"] for c in self.containers if c["state"] in ("running", "paused", "restarting")}
        self._running = running
        for cid in list(self.stats):
            if cid not in running:
                self.stats.pop(cid, None)
        for cid in list(self._prev_cpu):
            if cid not in running:
                self._prev_cpu.pop(cid, None)
        if self.sampling and len(running) <= STREAM_RESUME:
            self.sampling = False
            log.info("stats: %d running containers, streaming again", len(running))
        elif not self.sampling and len(running) > STREAM_MAX:
            self.sampling = True
            log.info("stats: %d running containers, sampled in turn instead of one stream each", len(running))
        wanted = set() if self.sampling else running
        for cid in list(self._stat_tasks):
            if cid not in wanted:
                self._stat_tasks.pop(cid).cancel()
        for cid in wanted - self._stat_tasks.keys():
            self._stat_tasks[cid] = asyncio.create_task(self._stats_stream(cid), name=f"stats-{cid[:12]}")
        if self.sampling and self._sampler is None:
            self._sampler = asyncio.create_task(self._sample_loop(), name="hub-stats-sampler")
        elif not self.sampling and self._sampler is not None:
            self._sampler.cancel()
            self._sampler = None
            self._prev_cpu = {}

    async def _stats_stream(self, cid: str) -> None:
        me = asyncio.current_task()
        try:
            async for s in stream_json_lines(f"containers/{cid}/stats", params={"stream": "1"}, docker=self._stats_docker()):
                if self._stat_tasks.get(cid) is not me:
                    return  # replaced or dropped while a sample was on its way
                mem, limit = mem_usage(s)
                self.stats[cid] = {"cpu": round(cpu_percent(s), 2), "mem": mem, "memLimit": limit, "t": time.time()}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("stats stream %s ended: %s", cid[:12], e)
        finally:
            # Only its own entry: a container started again right after a stop already has a new task
            # under the same id, which must stay known (else it is never cancelled and holds its
            # connection for as long as the container runs).
            if self._stat_tasks.get(cid) is me:
                self._stat_tasks.pop(cid, None)
                self.stats.pop(cid, None)
        # Ended without being cancelled (a dropped connection, not a stop: that comes as an event):
        # look again shortly, which restarts the stream if the container still runs.
        asyncio.get_running_loop().call_later(2.0, self._dirty.set)

    async def _sample_loop(self) -> None:
        """Many running containers: one one-shot stats read each per round, SAMPLE_CONCURRENCY at a time,
        CPU from this read and the container's previous one (one-shot has no precpu)."""
        sem = asyncio.Semaphore(SAMPLE_CONCURRENCY)

        async def one(docker: Any, cid: str) -> None:
            async with sem:
                if cid not in self._running:
                    return
                try:
                    s = await asyncio.wait_for(docker._query_json(f"containers/{cid}/stats", params={"stream": "false", "one-shot": "true"}),
                                               SAMPLE_TIMEOUT_S)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.debug("stats sample %s failed: %s", cid[:12], e)
                    return
            if cid not in self._running or not self.sampling:
                return
            cur, prev = s.get("cpu_stats") or {}, self._prev_cpu.get(cid)
            self._prev_cpu[cid] = cur
            if prev is not None:
                cpu = cpu_percent({"cpu_stats": cur, "precpu_stats": prev})
            elif ((s.get("precpu_stats") or {}).get("system_cpu_usage") or 0) > 0:
                cpu = cpu_percent(s)  # an engine that ignores one-shot waited for a second sample itself
            else:
                return  # the first read of this container: its CPU is known from the next round on
            mem, limit = mem_usage(s)
            self.stats[cid] = {"cpu": round(cpu, 2), "mem": mem, "memLimit": limit, "t": time.time()}

        while True:
            started = time.monotonic()
            docker = self._stats_docker()
            await asyncio.gather(*(one(docker, cid) for cid in list(self._running)))
            await asyncio.sleep(max(STATS_INTERVAL_S - (time.monotonic() - started), 0.5))

    def _stats_msg(self) -> dict:
        cpu = sum(v["cpu"] for v in self.stats.values())
        mem = sum(v["mem"] for v in self.stats.values())
        return {
            "type": "stats",
            "stats": {k: {"cpu": v["cpu"], "mem": v["mem"], "memLimit": v["memLimit"]} for k, v in self.stats.items()},
            "totals": {"cpu": round(cpu, 2), "mem": mem, "ncpu": self.info.get("ncpu"), "memTotal": self.info.get("memTotal")},
        }

    async def _stats_broadcast_loop(self) -> None:
        while True:
            await asyncio.sleep(STATS_INTERVAL_S)
            if self.engine.get("ok"):
                self.broadcast(self._stats_msg())


hub = EngineHub()
