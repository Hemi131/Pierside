"""The docker CLI on an SSH engine's server, run as a background job the UI polls for output.

Used where the work needs what is on the server rather than in the engine: Compose files
(routers/compose.py), the server's own registry logins (`docker push`, routers/images.py) and build
folders, buildx and BuildKit's build history (routers/builds.py). The
command runs over SSH with DOCKER_HOST set to the engine's socket, so it talks to the same daemon as the
engine (rootless Docker or a custom socket path), not whatever the server's docker CLI defaults to.

A job that changes something has an SSH connection of its own, so it goes on when Pierside switches to another
engine; forgetting the engine's login or removing the engine ends it. When that connection is lost, nobody knows
how the command ended, or whether it goes on: state "lost", never "failed".

A command's input is closed: nobody could answer a question of its own, so it must end or take its own "no" (as
Compose does), never wait for ever with the question unseen. Never answer for the user (`--yes`): one of Compose's
questions deletes a volume's data.
"""

import asyncio
import secrets
import shlex
import time
from collections.abc import Callable

from fastapi import HTTPException

from app.lazy import asyncssh
from app.services.engines import SessionRefused, engines

MAX_LINES = 5000
LOST = -3  # the code of a job in state "lost" (the UI's api/cli.ts LOST)
LOST_TEXT = "The connection to the server was lost. It may still be running there: look on the server before you start it again."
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


async def _run(job: dict, tunnel, command: str, record: Callable[[dict], None] | None, own: bool) -> None:
    conn, mine = None, None

    async def begin(c):
        nonlocal conn
        conn = c
        return await c.create_process(command, stdin=asyncssh.DEVNULL, encoding="utf-8", errors="replace")

    def lost() -> bool:
        return conn is not None and conn.is_closed() and (job.get("proc") is None or job["proc"].exit_status is None)

    def note(text: str) -> None:
        job["lines"].append({"s": "stderr", "m": f"Pierside: {text}", "t": int(time.time() * 1000)})

    try:
        if own:
            mine = await engines.connect(tunnel.cfg, patient=True)
            proc = await begin(mine)
        else:
            proc = await tunnel.session(begin)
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
        if lost():
            note(LOST_TEXT)
            job["code"], job["state"] = LOST, "lost"
        else:
            job["code"] = result.exit_status if result.exit_status is not None else -1
            job["state"] = "done"
    except asyncio.CancelledError:
        job["state"] = "cancelled"
        proc = job.get("proc")
        if proc is not None:
            proc.close()  # closes the channel, so the command doesn't run on unseen
        raise
    except Exception as e:
        gone = lost()
        note(LOST_TEXT if gone else str(e) or type(e).__name__)
        job["code"], job["state"] = (LOST, "lost") if gone else (-1, "done")
    finally:
        job["finished"] = time.monotonic()
        job.pop("proc", None)
        if mine is not None:
            mine.close()
        if record is not None:
            record(job)  # before any await: the dialog that sees the end finds its entry to mark read


async def output(command: str, timeout: float = 60.0, max_lines: int = 20000) -> dict:
    """Runs `command` (from docker_command) on the active SSH engine to its end and returns
    {code, stdout, stderr} (lists of lines, the last `max_lines` of each). A short read, not a job."""
    if engines.is_local or engines.tunnel is None:
        raise HTTPException(400, "Only for an SSH engine")
    try:
        proc = await engines.tunnel.session(lambda conn: conn.create_process(command, stdin=asyncssh.DEVNULL, encoding="utf-8", errors="replace"))
    except SessionRefused as e:
        raise HTTPException(503, str(e)) from None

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


def start(command: str, record: Callable[[dict], None] | None = None, own: bool = True, **fields) -> str:
    """Starts `command` (from docker_command) on the active SSH engine; `fields` are kept on the job for `record`.
    `own`: over a connection of its own, which an engine switch leaves alone (all that changes something).
    The server is the one active now, which `command` was made for, also if another one is by the task's first step."""
    engines.require_signed_in(engines.active_id)
    _prune()
    jid = secrets.token_hex(6)
    job = {**fields, "id": jid, "state": "running", "code": None, "lines": [], "offset": 0, "finished": 0.0, "command": command, "engine": engines.active_id}
    _jobs[jid] = job
    job["task"] = asyncio.create_task(_run(job, engines.tunnel, command, record, own), name=f"remotecli-{jid}")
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


def close_engine(engine_id: str) -> None:
    """Its login was forgotten, or the engine removed: its jobs end."""
    for job in list(_jobs.values()):
        if job["engine"] == engine_id:
            cancel(job["id"])
