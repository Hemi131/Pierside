"""WS /ws/exec/{id}: interactive TTY shell via the Docker exec API.

Query: shell=auto|sh|bash|debug|<path>, user=, workdir=, cols=, rows=

shell=debug: for containers without a shell (distroless, scratch). A helper container joins the
target's PID and network namespaces (services/debughelper.py), and Pierside's own busybox runs its
shell chrooted into the target's filesystem: `/` is the container's (its tmpfs and volumes included),
its processes and network are the container's, the tools are busybox's. The helper is removed when the
session ends.

shell=snapshot: for a stopped container (services/snapshot.py). Pierside commits it (only while it is
verifiably stopped) and runs a throwaway from that image, without network, its volumes read-only, with
Pierside's busybox; the changes made there can be written back into the stopped container later. `ready`
carries `snapshot: {id}`. WS /ws/image-shell?image=<ref>: the same in a throwaway from an image.
client -> text JSON  {"type": "input", "data": str} | {"type": "resize", "cols": n, "rows": n}
server -> binary     raw terminal output bytes (UTF-8 may be split across frames; xterm handles it)
          text JSON  {"type": "ready", "execId": str} | {"type": "exit", "code": n|null} | {"type": "error", "message": str}

When the socket closes, the exec is cleaned up: if its process is still running (e.g. `top`, `vim`)
it gets SIGHUP, then SIGKILL. Signalling needs `pid: host` on the backend service (the exec's Pid is
a VM-namespace PID); without it we log a warning.
"""

import asyncio
import json
import logging
import os
import signal

import aiodocker
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services import debughelper, snapshot
from app.services.docker_client import NO_DETACH, get_docker
from app.services.engines import LOCAL_ID, engines
from app.ws.common import accept_authorized

router = APIRouter()
log = logging.getLogger("pierside.exec")

_live_execs: set[str] = set()
# Open shell sessions (handler task -> its socket), so they can be ended before an engine switch.
_sessions: dict[asyncio.Task, WebSocket] = {}
_closing: set[asyncio.Task] = set()  # being ended by close_all_sessions: their socket errors are expected


async def close_all_sessions(timeout: float = 15.0) -> None:
    """End every open shell session now: closing its socket ends the handler the normal way, and its
    clean-up kills the process and removes its debug helper on the session's own engine, while that
    engine's client is still open (the switch waits for this). Handlers still running after `timeout`
    are cancelled; their process may then be left running on the old engine."""
    open_ = {t: ws for t, ws in _sessions.items() if not t.done()}
    _closing.update(open_)
    for ws in open_.values():
        try:
            await ws.close(code=1012)  # "service restart": the UI offers to reconnect
        except Exception:
            pass
    if open_:
        _done, pending = await asyncio.wait(open_.keys(), timeout=timeout)
        for t in pending:
            t.cancel()

# ---- shell integration -------------------------------------------------------------------------
# The prompt gets an invisible OSC 133;B marker ("prompt ends, user input starts") so the UI knows
# exactly where the editable command line begins and when the shell (not some program) is waiting.
#   bash:        PROMPT_COMMAND appends the marker to whatever PS1 the rc files set (every prompt).
#   busybox sh:  PS1 is exported with the marker (its default prompt, `\w \$ `, plus the marker).
#   dash & co.:  no prompt escapes -> no integration; the UI falls back gracefully.
BASH_PROMPT_COMMAND = r'case "$PS1" in *"133;B"*) ;; *) PS1="$PS1\[\e]133;B\a\]";; esac'
BUSYBOX_PS1 = r"\w \$ \[\033]133;B\007\]"
_LAUNCH = (
    '{try_bash}case "$(readlink -f /bin/sh 2>/dev/null)" in *busybox*) export PS1="$PIERSIDE_ASH_PS1";; esac; '
    "unset PIERSIDE_ASH_PS1; exec /bin/sh"
)


def _command(shell: str) -> list[str]:
    if shell in ("", "auto"):
        return ["/bin/sh", "-c", _LAUNCH.format(try_bash="[ -x /bin/bash ] && exec /bin/bash; ")]
    if shell == "sh":
        return ["/bin/sh", "-c", _LAUNCH.format(try_bash="")]
    if shell == "bash":
        return ["/bin/bash"]
    return [shell]


DEBUG_PS1 = r"[debug] \w \$ \[\033]133;B\007\]"
SNAPSHOT_PS1 = r"[snapshot] \w \$ \[\033]133;B\007\]"
IMAGE_PS1 = r"[image] \w \$ \[\033]133;B\007\]"
# Run by Pierside's busybox, already chrooted into the container: `sh` (never /bin/sh, which would be the
# container's own, if it has one) is busybox's applet.
_DEBUG_LAUNCH = (
    'printf "\033[2mPierside debug shell: / is this container, its processes and network are its own; '
    'the tools (ls, ps, top, vi, wget, nc and more: busybox --list) come from Pierside.\033[0m\\n"; '
    'cd "$PIERSIDE_WORKDIR" 2>/dev/null; unset PIERSIDE_WORKDIR; export PS1="$PIERSIDE_ASH_PS1"; unset PIERSIDE_ASH_PS1; exec sh'
)
# Run by Pierside's busybox in a snapshot's throwaway (services/snapshot.py): `/` is the snapshot.
_SNAPSHOT_LAUNCH = (
    'printf "\033[2mPierside %s No network; volumes are read-only; '
    'the tools (ls, vi, find and more: busybox --list) come from Pierside.\033[0m\\n" "$PIERSIDE_WHAT"; unset PIERSIDE_WHAT; '
    'cd "$PIERSIDE_WORKDIR" 2>/dev/null; unset PIERSIDE_WORKDIR; export PS1="$PIERSIDE_ASH_PS1"; unset PIERSIDE_ASH_PS1; exec sh'
)
_SNAPSHOT_WHAT = "snapshot shell: a copy of the stopped container. Changes stay here until you write them back (Changes…)."
_IMAGE_WHAT = "image shell: a throwaway container from the image. Changes are discarded when it ends."
_DEFAULT_PATH = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_OURS = ("TERM", "COLORTERM", "PROMPT_COMMAND", "PIERSIDE_ASH_PS1", "PIERSIDE_WORKDIR", "PIERSIDE_WHAT", "HISTFILE")


def _debug_env(info: dict) -> list[str]:
    """The container's own environment (so its PATH finds its programs), without what the session sets."""
    env = [e for e in ((info.get("Config") or {}).get("Env") or []) if e.split("=", 1)[0] not in _OURS]
    if not any(e.startswith("PATH=") for e in env):
        env.append(_DEFAULT_PATH)
    return env + [f"PIERSIDE_WORKDIR={(info.get('Config') or {}).get('WorkingDir') or '/'}"]


def _int(v: str | None, default: int) -> int:
    try:
        return max(1, min(int(v or default), 1000))
    except ValueError:
        return default


async def _kill_via_container(docker, pid: int, sig: int) -> None:
    """`kill` from a short-lived container in the engine host's PID namespace (remote engines), on the
    engine of the session (`docker`), not whichever is active by now."""
    from app.services.helper import HELPER_IMAGE, helper_labels

    try:
        try:
            await docker.images.inspect(HELPER_IMAGE)
        except aiodocker.DockerError:
            await docker.images.pull(HELPER_IMAGE)
        c = await docker.containers.create(
            {
                "Image": HELPER_IMAGE,
                "Cmd": ["kill", f"-{int(sig)}", str(int(pid))],
                "Labels": helper_labels(),
                "NetworkDisabled": True,
                "HostConfig": {"PidMode": "host", "AutoRemove": True, "NetworkMode": "none"},
            }
        )
        await c.start()
    except Exception as e:
        log.warning("remote exec cleanup failed for pid %s: %s", pid, e)


INSPECT_S = 15
# Shells whose engine couldn't be reached when they were to be ended: engine -> exec ids. Docker leaves an exec
# running when its client goes, so each would stay with what runs in it until the container restarts.
_left: dict[str, set[str]] = {}


async def end_left_behind(engine_id: str, docker) -> None:
    """The engine answers again: end the shells left on it."""
    for eid in list(_left.get(engine_id) or ()):
        await _end(docker, engine_id, eid)


async def _end(docker, engine_id: str, eid: str) -> None:
    """Stop an exec's process, later if the engine can't be reached now."""
    _left.setdefault(engine_id, set()).add(eid)  # also when this is cancelled (an engine switch that took too long)
    if await _cleanup(docker, eid, engine_id == LOCAL_ID):
        _left[engine_id].discard(eid)


async def _inspect(docker, eid: str) -> dict | None:
    """The exec; {} when it is gone, None when the engine doesn't say."""
    try:
        async with asyncio.timeout(INSPECT_S):
            return await docker._query_json(f"exec/{eid}/json")
    except aiodocker.DockerError as e:
        return {} if e.status == 404 else None
    except Exception:
        return None


async def _cleanup(docker, eid: str, local: bool) -> bool:
    """Stop the exec's process; False when the engine couldn't be asked. `local`: whether it is the local one."""
    info = await _inspect(docker, eid)
    if info is None:
        return False
    pid = info.get("Pid")
    if not info.get("Running") or not pid:
        return True
    for sig, wait in ((signal.SIGHUP, 1.0), (signal.SIGKILL, 0.5)):
        if not local:
            # The process lives on another machine: signal it from a throwaway container there.
            await _kill_via_container(docker, pid, sig)
        else:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                return True
            except PermissionError:
                log.warning("cannot signal exec pid %s (is the backend running with pid: host?)", pid)
                return True
        await asyncio.sleep(wait)
        info = await _inspect(docker, eid)
        if info is None:
            return False
        if not info.get("Running"):
            return True
    log.warning("exec %s still running after SIGKILL", eid[:12])
    return True


@router.websocket("/ws/exec/{cid}")
async def ws_exec(ws: WebSocket, cid: str):
    if not await accept_authorized(ws):
        return
    await _serve(ws, cid, None)


@router.websocket("/ws/image-shell")
async def ws_image_shell(ws: WebSocket):
    """A debug shell in a throwaway container from an image (?image=<ref>)."""
    if not await accept_authorized(ws):
        return
    await _serve(ws, None, ws.query_params.get("image") or "")


async def _serve(ws: WebSocket, cid: str | None, image: str | None):
    me = asyncio.current_task()
    if me:
        _sessions[me] = ws
    # This session's engine, for its whole life: its clean-up must signal and remove there, even when
    # it runs while the active engine is being switched.
    docker, engine_id = get_docker(), engines.active_id
    q = ws.query_params
    cols, rows = _int(q.get("cols"), 80), _int(q.get("rows"), 24)
    exe = None
    stream = None
    debug_helper = None
    shot: snapshot.Shell | None = None
    debug = q.get("shell") == "debug" and image is None
    snap = image is not None or q.get("shell") == "snapshot"
    try:
        env = [
            "TERM=xterm-256color",
            "COLORTERM=truecolor",
            f"PROMPT_COMMAND={BASH_PROMPT_COMMAND}",
            f"PIERSIDE_ASH_PS1={IMAGE_PS1 if image is not None else SNAPSHOT_PS1 if snap else DEBUG_PS1 if debug else BUSYBOX_PS1}",
        ]
        if debug:
            debug_helper, info = await debughelper.create(docker, cid, shell=True)
            env = _debug_env(info) + env
        elif snap:
            if image is not None:
                shot = await snapshot.open_image_shell(docker, image)
            else:
                # `snapshot`: take up a kept snapshot of this container again (its changes go on);
                # a new one when that one has gone.
                kept = q.get("snapshot")
                if kept:
                    shot = await snapshot.resume(kept, (await docker.containers.get(cid or "")).id)
                if shot is None:
                    shot = await snapshot.open_shell(docker, cid or "")
            what = _IMAGE_WHAT if image is not None else _SNAPSHOT_WHAT
            env = _debug_env(shot.snap.info) + env + [f"PIERSIDE_WHAT={what}", f"HISTFILE={snapshot.TOOLS}/history"]
        container = docker.containers.container(shot.sid if shot else debug_helper or cid)
        if debug:
            command = debughelper.chrooted(["sh", "-c", _DEBUG_LAUNCH])
        elif snap:
            command = [snapshot.BUSYBOX, "sh", "-c", _SNAPSHOT_LAUNCH]
        else:
            command = _command(q.get("shell", "auto"))
        exe = await container.exec(
            command,
            stdin=True,
            tty=True,
            user="0" if debug or snap else q.get("user", ""),
            workdir=None if debug or snap else (q.get("workdir") or None),
            environment=env,
            detach_keys=NO_DETACH,
        )
        _live_execs.add(exe.id)
        stream = exe.start(detach=False)
        await stream.__aenter__()
        try:
            await exe.resize(h=rows, w=cols)
        except aiodocker.DockerError:
            pass  # process may not be up yet; the client re-sends its size on ready
        ready = {"type": "ready", "execId": exe.id}
        if shot:
            ready["snapshot"] = shot.describe()
        await ws.send_json(ready)

        async def pump_out():
            head = b""  # start of the output, to recognise a shell that couldn't start
            while True:
                msg = await stream.read_out()
                if msg is None:
                    break
                if len(head) < 2048:
                    head += msg.data
                await ws.send_bytes(msg.data)
            code = None
            try:
                code = (await exe.inspect()).get("ExitCode")
            except Exception:
                pass
            # The runtime reports a missing shell as terminal output (+ exit 126/127), not as an API
            # error: pass it on as an error so the UI can explain it (and offer the debug shell).
            if code in (126, 127) and b"OCI runtime exec failed" in head:
                await _send_error(ws, head.decode("utf-8", "replace").strip())
            await ws.send_json({"type": "exit", "code": code})

        async def pump_in():
            while True:
                m = await ws.receive()
                if m["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(m.get("code", 1000))
                if m.get("bytes") is not None:
                    await stream.write_in(m["bytes"])
                    continue
                data = json.loads(m.get("text") or "{}")
                if data.get("type") == "input":
                    await stream.write_in(data.get("data", "").encode())
                elif data.get("type") == "resize":
                    try:
                        await exe.resize(h=_int(str(data.get("rows")), rows), w=_int(str(data.get("cols")), cols))
                    except aiodocker.DockerError:
                        pass

        tasks = [asyncio.create_task(pump_out()), asyncio.create_task(pump_in())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except aiodocker.DockerError as e:
        msg = e.message.get("message") if isinstance(e.message, dict) else str(e.message)
        await _send_error(ws, msg)
    except debughelper.Unavailable as e:
        await _send_error(ws, f"The debug shell can't reach this container: {e}" if debug else f"The snapshot shell can't start: {e}")
    except snapshot.SnapshotError as e:
        await _send_error(ws, f"No snapshot shell: {e}")
    except WebSocketDisconnect:
        pass
    except Exception as e:
        if me in _closing:
            pass  # its socket was closed for an engine switch: output still on the way fails, as expected
        else:
            log.exception("exec ws failed")
            await _send_error(ws, str(e))
    finally:
        try:
            if stream is not None:
                try:
                    await stream.close()
                except Exception:
                    pass
            # First, so a new session can take the snapshot up at once (stopping the exec can take
            # seconds on an SSH engine); kept a while when it has changes to write back.
            if shot is not None:
                await snapshot.session_ended(shot)
            if exe is not None:
                await _end(docker, engine_id, exe.id)
                _live_execs.discard(exe.id)
            if debug_helper is not None:
                await debughelper.remove(docker, debug_helper)
            try:
                await ws.close()
            except Exception:
                pass
        finally:
            if me:  # also when the clean-up above was cancelled
                _sessions.pop(me, None)
                _closing.discard(me)


async def _send_error(ws: WebSocket, message: str) -> None:
    try:
        await ws.send_json({"type": "error", "message": message})
    except Exception:
        pass


@router.get("/exec/sessions")
async def live_sessions():
    """Debug: exec sessions currently bridged (should be empty when no shell tab is open)."""
    return {"sessions": sorted(_live_execs)}
