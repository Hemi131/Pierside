"""One tool call of the MCP server, checked and carried out.

`invoke` does everything a tools/call needs except presenting the result: it looks up the tool,
checks the profile's action, picks the engine, refuses arguments the tool doesn't know, lists the call
in the activity list, asks the user where an approval-mode profile says so, runs the tool and turns
every failure into a typed outcome. routers/mcp.py renders the outcome for the client (text, and
structuredContent for clients that asked for it).

Outcomes:
  * ok: the tool did its work; `out` is its result;
  * denied: the connection doesn't allow it (action, engine, container, path, an unsafe name);
  * refused: the user refused it in Pierside, or didn't answer in time;
  * error: the call can't be carried out (unknown tool or argument, bad input, Docker refused it);
  * unreachable: the engine can't be reached (its client is dropped, so the next call reconnects);
  * internal: a bug in Pierside (logged; the assistant is told to look in the backend log);
  * planned: a call made by a script's planning run, recorded but not carried out (see `Via`).
`message` is the text the assistant reads for every outcome but ok and planned.

A call a script makes (services/mcp_scripts.py) passes a `Via`: it is marked in the activity list as
coming from that script, and its `gate` decides about the user's approval instead of the questions a
direct call asks (`_approved`). Every other check is the same as for a direct call.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

import aiodocker
import aiohttp

from app import mcp_stdio
from app.services import hostenv, mcp_question, mcp_tools
from app.services.engines import EngineError, NeedsSignIn, engines
from app.services.mcp_access import APPROVAL_WAIT_S, Profile, UnsafePath, approvals, begin, clients, profiles, record, session_code, short_target, waiting

log = logging.getLogger("pierside.mcp")

OUTCOMES = ("ok", "denied", "refused", "error", "unreachable", "internal", "planned")
PLANNED = object()  # a gate's answer: record the call, don't carry it out
# Everything a direct call does (questions to the user included) answers within this, so that the stdio
# bridge, which gives up after mcp_stdio.HTTP_TIMEOUT_S, still gets the answer. Work that takes longer
# (a pull, a scan, a Compose run) goes on in the background and the answer says so.
CALL_S = mcp_stdio.HTTP_TIMEOUT_S - 20
TOOL_MIN_S = 60  # questions to the user leave the tool at least this much of the call's time


@dataclass
class Called:
    outcome: str  # one of OUTCOMES
    message: str = ""  # what the assistant is told when the outcome isn't ok
    out: mcp_tools.Out | None = None  # the tool's result when it is


@dataclass
class Via:
    """A call made by a script. `label` marks its activity row ("script 3fa2"). `gate(name, args,
    level, target, row, engine_id)` runs after the checks that come before the user's approval (action, engine,
    arguments) and returns None to go ahead, PLANNED to record the call without carrying it out, or the
    text of a refusal. It may pin `args["container"]` to the id it checked; the tool gets those args."""

    label: str
    gate: Callable[[str, dict, str, str, dict, str], Awaitable[object]]
    deadline: float | None = None  # time.monotonic() by which the call must answer (the script's own wall)


def _engine(profile: Profile, ref) -> str:
    """The engine a call names (id or name), or the profile's default."""
    allowed = profile.engine_ids()
    if not allowed:
        if profile.can_ask():
            raise mcp_tools.ToolError("This connection has no engine; ask for one with request_access (list_engines names them)")
        raise mcp_tools.ToolError("This connection has no engine any more; the user must edit it in Pierside under AI access")
    if ref in (None, ""):
        return allowed[0]
    engine_id = mcp_tools.find_engine(ref, allowed)
    if engine_id:
        return engine_id
    other = mcp_tools.find_engine(ref, mcp_tools.known_engines())
    if other:
        raise mcp_tools.Denied(mcp_tools.engine_no_permission(profile, other, named=True))
    raise mcp_tools.Denied(f"the engine {ref!r} isn't one this connection may use (see list_engines)")


def needs_confirm(profile: Profile, level: str) -> bool:
    """Whether the profile's `confirm` setting asks the user before a call of this level. Never for
    run_script's own level: it asks about the script itself (services/mcp_scripts.py)."""
    if level == "script":
        return False
    return (profile.confirm == "all" and level != "read") or (profile.confirm == "destructive" and level == "destroy")


async def _level(profile: Profile, session: str, engine: str, name: str, args: dict, script: bool = False) -> str:
    """The call's level. What its arguments don't tell is looked up on the engine, when the user may have to be
    asked. In a script's plan the service may not be there yet: then it counts as the higher one."""
    if name != "scale_service" or profile.auth != "approval" or not needs_confirm(profile, "destroy"):
        return mcp_tools.call_level(name, args)
    try:
        return await mcp_tools.scale_level(mcp_tools.Ctx(profile, engine, await clients.get(engine), session), args)
    except mcp_tools.ToolError:
        if not script:
            raise
        return "destroy"


def shown(args: dict, target: str) -> mcp_question.Asked:
    """A call's arguments as the user reads them in its question; ToolError when they couldn't be shown whole."""
    try:
        return mcp_question.asked(args, target)
    except mcp_question.TooLong as e:
        raise mcp_tools.ToolError(str(e)) from None


def _as_it_is_now(profile: Profile, session: str, entry: mcp_tools.Tool, engine: str) -> Profile:
    """The connection after a wait for the user, who may have changed it meanwhile: what it allows now
    counts, not what it allowed when the call came. Denied when that no longer covers the call."""
    stored = profiles.get(profile.id)
    if stored is None or not stored.enabled or stored.auth != profile.auth or not approvals.session_ok(stored, session):
        raise mcp_tools.Denied("the user switched this connection off or changed it meanwhile; nothing was done")
    now = approvals.effective(stored, session)
    if entry.action is not None and not now.allows(entry.action):
        raise mcp_tools.Denied(_not_allowed(now, session))
    if engine and engine not in now.engine_ids():
        raise mcp_tools.Denied(mcp_tools.engine_no_permission(now, engine, named=True))
    return now


async def _approved(profile: Profile, session: str, name: str, args: dict, target: str, row: dict, deadline: float, engine: str) -> tuple[str | None, Profile, str]:
    """Approval-mode profiles: ask the user where needed. Returns why not, or None to go ahead, the
    connection as it is after the wait (_as_it_is_now), and the call's level.
    The questions leave the tool TOOL_MIN_S of the call's time. On Allow, `args["container"]` becomes the
    id of the container the question showed. It is looked up only once the session is allowed: a session
    that isn't learns nothing, not even from an error. A name that means no container is told at once:
    there is nothing for the user to decide."""

    def wait() -> float:
        return deadline - time.monotonic() - TOOL_MIN_S

    where = f"{hostenv.phrase('pierside')} under AI access"
    if not approvals.session_ok(profile, session):
        waiting(row, True)
        answer = await approvals.ask(profile, session, "session", name, target, "", wait=wait())
        waiting(row, False)
        if answer == "deny":
            return f"The user refused this connection in {where}.", profile, ""
        if answer == "timeout":
            return (  # the Claude Code add-on reads the code out of exactly this text (match.ts, codesIn)
                f"The user has to allow this connection first. Tell them now, in your reply, that the code is {session_code(session)}: "
                f"they open {where}, check that the request there shows the same code, and allow it. "
                "Then call the tool again; that call waits up to a minute for their answer."
            ), profile, ""
        profile = _as_it_is_now(profile, session, mcp_tools.TOOLS[name], engine)
    level = await _level(profile, session, engine, name, args)
    if needs_confirm(profile, level):
        question = shown(args, target)
        cx = was = None
        if "container" in args:
            cx = mcp_tools.Ctx(profile, engine, await clients.get(engine), session)
            was = await mcp_tools.meant(cx, args["container"])
            if was.id is None:
                await mcp_tools._resolve(cx, args["container"])  # its error, before asking about a container that isn't there
                was = await mcp_tools.meant(cx, args["container"])  # (made this moment)
        waiting(row, True)
        answer = await approvals.ask(profile, session, "call", name, target, "", asked=question, meant=was, wait=wait())
        waiting(row, False)
        if answer == "deny":
            return "The user refused this action.", profile, level
        if answer == "timeout":
            return f"The user didn't answer within {APPROVAL_WAIT_S} seconds. Ask them to open {where}, then call the tool again; they are asked each time.", profile, level
        profile = _as_it_is_now(profile, session, mcp_tools.TOOLS[name], engine)
        if was is not None:
            await mcp_tools.bind(cx, args, was)
    return None, profile, level


def _not_allowed(profile: Profile, session: str) -> str:
    """Why a tool's permission is missing. After an edit of the connection took back what was allowed
    for this session only, say so: the tool may have worked a moment ago."""
    ask = " ask again with request_access if the task still needs it" if profile.can_ask() else " they can allow it in Pierside under AI access"
    if session and approvals.withdrawn(session):
        return "the user changed the connection, which withdrew what they had allowed for this session only;" + ask + "."
    return "the user hasn't allowed this for the connection." + (" Ask for it with request_access if the task needs it." if profile.can_ask() else " They can change that in Pierside under AI access.")


_KINDS = {"boolean": (bool, "true or false"), "array": (list, "a list"), "object": (dict, "an object of names and values")}
MAX_TARGET = 10_000  # longer than any name or path can be: such a call fails anyway


def _target(args) -> str:
    """What the call is about, for the activity list and the user's prompt."""
    if not isinstance(args, dict):
        return ""
    target = str(args.get("container") or "")
    for key in ("project", "volume", "network", "image", "service"):
        if not target and args.get(key):
            target = str(args[key])
    if args.get("path"):
        target += f":{args['path']}"
    if len(target) > MAX_TARGET:
        target = target[:MAX_TARGET] + "…"
    return mcp_question.one_line(target)[0]


async def invoke(profile: Profile, session: str, name, args, via: Via | None = None, begun: asyncio.Event | None = None) -> Called:
    """One tool call. `profile` is the connection as it applies to this session (Approvals.effective);
    `name` and `args` are as the client (or the script, `via`) sent them. `begun` is set when the
    tool itself starts: until then (the checks, a question to the user) nothing has been done."""
    deadline = via.deadline if via is not None and via.deadline is not None else time.monotonic() + CALL_S
    entry = mcp_tools.TOOLS.get(name) if isinstance(name, str) else None
    target = _target(args)
    if via is not None and name in mcp_tools.NOT_IN_SCRIPTS:
        return Called("error", f"{name} can't be called from a script")  # not listed in the activity: nothing was tried
    if entry is None or not isinstance(args, dict):
        return Called("error", f"Unknown tool {name!r}")  # not listed either
    args = dict(args)
    engine_id = profile.engine_ids()[0] if profile.engine_ids() else ""
    row = begin(profile, name, target, via.label if via else None)  # shown in the activity list from now, as running
    held = None  # the engine client, held while this call runs (a failure elsewhere mustn't close it under it)
    try:
        if entry.action is not None and not profile.allows(entry.action):
            raise mcp_tools.Denied(_not_allowed(profile, session))
        # The tools that aren't about one engine also work with none left: list_engines and
        # request_access are how the assistant gets one.
        if name in mcp_tools.NO_ENGINE and not profile.engine_ids():
            engine_id = ""
        else:
            engine_id = _engine(profile, args.pop("engine", None) if name not in mcp_tools.NO_ENGINE else None)
        # Reject what the tool doesn't know, rather than ignore it: a misspelt `timeout` must not
        # quietly run a command with the default limit.
        unknown = sorted(set(args) - set(entry.schema["properties"]))
        if unknown:
            accepted = ", ".join(sorted(entry.schema["properties"]) + ([] if name in mcp_tools.NO_ENGINE else ["engine"]))
            raise mcp_tools.ToolError(f"Unknown argument{'s' if len(unknown) > 1 else ''} {', '.join(unknown)}. {name} accepts: {accepted}")
        # Text for a yes / no or a list would be taken by its truth or letter by letter ("false" is a yes,
        # ports "80" are 8 and 0), while a question shows it as it was meant. Numbers may come as text.
        for k, v in args.items():
            kind = _KINDS.get(entry.schema["properties"][k].get("type"))
            if kind and v is not None and not isinstance(v, kind[0]):
                raise mcp_tools.ToolError(f"{k} must be {kind[1]}, not {json.dumps(v, ensure_ascii=False)[:100]}. Nothing was done.")
        mcp_tools.check_ranges(entry.schema, args)
        if len(profile.engine_ids()) > 1 and name not in mcp_tools.NO_ENGINE:
            target = f"[{mcp_tools.engine_name(engine_id)}] {target}".strip()
            row["target"] = short_target(target)
        level = ""
        if via is not None:
            level = await _level(profile, session, engine_id, name, args, script=True)
            decision = await via.gate(name, args, level, target, row, engine_id)
            if decision is PLANNED:
                record(row, "planned")
                return Called("planned")
            if decision:
                record(row, "denied", str(decision))
                return Called("refused", str(decision))
            if profile.auth == "approval":  # the gate may have waited for the user
                profile = _as_it_is_now(profile, session, entry, engine_id)
        elif profile.auth == "approval":
            refusal, profile, level = await _approved(profile, session, name, args, target, row, deadline, engine_id)
            if refusal:
                record(row, "denied", refusal)
                return Called("refused", refusal)
        # Tools that aren't about one engine don't use its client: an unreachable default engine
        # mustn't fail them (connection_info, list_engines, request_access, run_script).
        docker = None if name in mcp_tools.NO_ENGINE else await clients.get(engine_id)
        held = clients.hold(docker)
        if name == "request_access":
            waiting(row, True)  # the whole call is a question to the user
        if begun is not None:
            begun.set()
        out = await entry.fn(mcp_tools.Ctx(profile, engine_id, docker, session, row, deadline, up_only=name == "scale_service" and level == "change"), args)
        # From here the tool has done its work: nothing may report it as failed.
        record(row, "ok")
        return Called("ok", out=out)
    except (mcp_tools.Denied, UnsafePath) as e:
        record(row, "denied", str(e))
        return Called("denied", f"Not allowed: {e}")
    except mcp_tools.ToolError as e:
        record(row, "error", str(e))
        return Called("error", str(e))
    except aiodocker.DockerError as e:
        message = e.message if isinstance(e.message, str) else json.dumps(e.message)
        record(row, "error", message)
        return Called("error", f"Docker refused: {message}")
    except (EngineError, OSError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        if engine_id:
            await clients.drop(engine_id)  # reconnect on the next call
        if isinstance(e, NeedsSignIn) or (engine_id and engines.needs_sign_in(engine_id)):
            # Never a question from here: only the user, in Pierside, can sign in.
            message = f"Engine {mcp_tools.engine_name(engine_id)} is signed out: the user has to sign in to it in Pierside first."
            record(row, "error", message)
            return Called("unreachable", message)
        record(row, "error", str(e))
        return Called("unreachable", f"The Docker engine can't be reached: {e or type(e).__name__}")
    except Exception as e:  # a bug in a tool must not take the whole exchange down
        log.exception("MCP tool %s failed", name)
        record(row, "error", f"{type(e).__name__}: {e}")
        return Called("internal", f"Pierside hit an internal error running this tool ({type(e).__name__}); the user can find details in the backend log.")
    finally:
        if row["outcome"] in ("running", "waiting"):  # the request was dropped (the client went away)
            record(row, "error", "The script was stopped before this call finished" if via else "The assistant stopped waiting for the answer")
        await asyncio.shield(clients.release(held))
