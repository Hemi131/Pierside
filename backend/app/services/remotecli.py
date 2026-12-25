"""The docker CLI on an SSH engine's server, run as a background job the UI polls for output.

Used where the work needs what is on the server rather than in the engine: Compose files
(routers/compose.py), the server's own registry logins (`docker push`, routers/images.py) and build
folders, buildx and BuildKit's build history (routers/builds.py). The
command runs over the active engine's SSH connection with DOCKER_HOST set to the engine's socket, so it
talks to the same daemon as the engine (rootless Docker or a custom socket path), not whatever the
server's docker CLI defaults to.
"""

import asyncio
import secrets
import shlex
import time
from collections.abc import Callable

from fastapi import HTTPException

from app.services.engines import engines

MAX_LINES = 5000
JOB_TTL_S = 600

_jobs: dict[str, dict] = {}


def _prune() -> None:
    now = time.monotonic()
    for jid, job in list(_jobs.items()):
        if job["state"] != "running" and now - job["finished"] > JOB_TTL_S:
            _jobs.pop(jid, None)


def docker_command(args: list[str], cwd: str = "") -> str:
    """`docker <args>` for the server's shell, against the active engine's own socket."""
    if engines.is_local or engines.tunnel is None:
        raise HTTPException(400, "Only for an SSH engine")
    socket_path = engines.tunnel.cfg.socketPath or "/var/run/docker.sock"
    command = f"DOCKER_HOST={shlex.quote('unix://' + socket_path)} docker " + " ".join(shlex.quote(a) for a in args)
    if cwd.strip():
        command = f"cd {shlex.quote(cwd.strip())} && {command}"
    return command


async def _run(job: dict, tunnel, command: str, record: Callable[[dict], None] | None) -> None:
    try:
        conn = await tunnel._connection()
        proc = await conn.create_process(command, encoding="utf-8", errors="replace")
        job["proc"] = proc

        async def pump(stream, kind: str) -> None:
            async for line in stream:
                job["lines"].append({"s": kind, "m": line.rstrip("\r\n"), "t": int(time.time() * 1000)})
                over = len(job["lines"]) - MAX_LINES
                if over > 0:
                    del job["lines"][:over]
                    job["offset"] += over  # `since` stays an absolute line number

        await asyncio.gather(pump(proc.stdout, "stdout"), pump(proc.stderr, "stderr"))
        result = await proc.wait()
        job["code"] = result.exit_status if result.exit_status is not None else -1
        job["state"] = "done"
    except asyncio.CancelledError:
        job["state"] = "cancelled"
        proc = job.get("proc")
        if proc is not None:
            proc.close()  # closes the channel, so the command doesn't run on unseen
        raise
    except Exception as e:
        job["lines"].append({"s": "stderr", "m": f"Pierside: {e}", "t": int(time.time() * 1000)})
        job["code"] = -1
        job["state"] = "done"
    finally:
        job["finished"] = time.monotonic()
        job.pop("proc", None)
        if record is not None:
            record(job)  # before any await: the dialog that sees the end finds its entry to mark read


async def output(command: str, timeout: float = 60.0, max_lines: int = 20000) -> dict:
    """Runs `command` (from docker_command) on the active SSH engine to its end and returns
    {code, stdout, stderr} (lists of lines, the last `max_lines` of each). A short read, not a job."""
    if engines.is_local or engines.tunnel is None:
        raise HTTPException(400, "Only for an SSH engine")
    conn = await engines.tunnel._connection()
    proc = await conn.create_process(command, encoding="utf-8", errors="replace")

    async def read(stream) -> list[str]:
        lines: list[str] = []
        async for line in stream:
            lines.append(line.rstrip("\r\n"))
            if len(lines) > max_lines:
                del lines[0]
        return lines

    try:
        out, err = await asyncio.wait_for(asyncio.gather(read(proc.stdout), read(proc.stderr)), timeout)
        result = await asyncio.wait_for(proc.wait(), 10)
    except asyncio.TimeoutError:
        raise HTTPException(504, f"The command on the server didn't finish within {int(timeout)} s")
    finally:
        proc.close()
    return {"code": result.exit_status if result.exit_status is not None else -1, "stdout": out, "stderr": err}


def start(command: str, record: Callable[[dict], None] | None = None, **fields) -> str:
    """Starts `command` (from docker_command) on the active SSH engine; `fields` are kept on the job for `record`.
    The server is the one active now, which `command` was made for, also if another one is by the task's first step."""
    _prune()
    jid = secrets.token_hex(6)
    job = {**fields, "id": jid, "state": "running", "code": None, "lines": [], "offset": 0, "finished": 0.0, "command": command, "engine": engines.active_id}
    _jobs[jid] = job
    job["task"] = asyncio.create_task(_run(job, engines.tunnel, command, record), name=f"remotecli-{jid}")
    return jid


def status(jid: str, since: int = 0, kind: str | None = None) -> dict:
    job = _jobs.get(jid)
    if job is None or (kind is not None and job.get("kind") != kind):
        raise HTTPException(404, "Unknown job")
    lines, offset = job["lines"], job["offset"]
    return {"state": job["state"], "code": job["code"], "lines": lines[max(0, since - offset) :], "next": offset + len(lines)}


def cancel(jid: str, kind: str | None = None) -> dict:
    job = _jobs.get(jid)
    if job is None or job["state"] != "running" or (kind is not None and job.get("kind") != kind):
        return {"cancelled": False}
    proc = job.get("proc")
    if proc is not None:
        try:
            proc.terminate()  # an SSH signal request; sshd may ignore it, so the channel is closed too
        except Exception:
            pass
        proc.close()
    job["task"].cancel()
    return {"cancelled": True}
