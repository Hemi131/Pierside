"""Builds view: Pierside's own build runs, the build cache's size, and the docker CLI on an SSH engine's server.

The docker CLI does the building, where the user's files, buildx and registry logins are: the UI runs it on
this computer for the local engine (host.dockerCli) and records each finished run here (POST /builds/runs);
for an SSH engine the backend runs it on the server (services/remotecli.py), as a job for a build and as a
short read for BuildKit's history (`docker buildx history …`), which the backend can't read itself.
"""

import json
import shlex
import time
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.routers.system import summarise_df
from app.services import remotecli
from app.services.builds import MAX_LOG_LINES, RECIPE_MAX_CHARS, builds
from app.services.docker_client import query_json
from app.services.engines import LOCAL_ID, engines
from app.services.notifications import notifications

router = APIRouter(prefix="/builds", tags=["builds"])

CANCELLED = -2  # the UI's code for a run stopped with Stop (ui/src/api/cli.ts)


def _recipe(value: dict) -> dict:
    if len(json.dumps(value)) > RECIPE_MAX_CHARS:
        raise ValueError("recipe too large")
    return value


@router.get("/runs")
async def list_runs():
    """The active engine's runs, newest first."""
    meta = engines.active_meta()
    return {"engine": {"id": meta["id"], "type": meta["type"]}, "runs": builds.runs(engines.active_id)}


@router.get("/runs/{run_id}/log")
async def run_log(run_id: str):
    lines = builds.log(engines.active_id, run_id)
    if lines is None:
        raise HTTPException(404, "Unknown build")
    return {"lines": lines}


@router.delete("/runs/{run_id}")
async def remove_run(run_id: str):
    return {"removed": builds.remove(engines.active_id, run_id)}


def _note(engine_id: str, run: dict, lines: list[str], seen: bool) -> None:
    """A finished run in the notification center (none for a stopped one)."""
    if run["state"] not in ("done", "lost"):
        return
    link = {"route": ["builds", run["id"]], "engineId": engine_id}
    name = run.get("name") or "Build"
    if run["state"] == "lost":
        notifications.add("job", "warning", "Build: connection lost", f"{name}: {remotecli.LOST_TEXT}", engine_id=engine_id, link=link, ref=f"build:{run['id']}", read=seen)
    elif run["code"] == 0:
        images = run.get("images") or []
        text = f"{name}: built {', '.join(images[:3])}{' …' if len(images) > 3 else ''}." if images else f"{name}: done."
        notifications.add("job", "success", "Build finished", text, engine_id=engine_id, link=link, ref=f"build:{run['id']}", read=seen)
    else:
        tail = "\n".join(lines[-8:])
        notifications.add("job", "error", "Build failed", f"{name}: exited with code {run['code']}.\n{tail}".strip(), engine_id=engine_id, link=link, ref=f"build:{run['id']}", read=seen)


class Line(BaseModel):
    """A line of output: text, stream, and when it came (ms; None = unknown)."""

    m: str
    s: Literal["stdout", "stderr"] = "stdout"
    t: float | None = Field(None, ge=0)


class LocalRun(BaseModel):
    """A run the UI did with the user's own docker CLI on the local engine, once it ended."""

    id: str = Field(pattern=r"^[0-9a-f]{12}$")
    kind: Literal["build", "bake"]
    name: str = Field("", max_length=300)
    recipe: dict
    startedAt: float
    duration: float = Field(0, ge=0)
    code: int
    lines: list[Line | str] = Field(default_factory=list, max_length=MAX_LOG_LINES)
    seen: bool = False  # a window showed its end: the notification arrives read

    @field_validator("recipe")
    @classmethod
    def check_recipe(cls, v: dict) -> dict:
        return _recipe(v)


@router.post("/runs")
async def record_run(body: LocalRun):
    run = {
        "id": body.id, "kind": body.kind, "name": body.name, "recipe": body.recipe, "where": "local",
        "startedAt": body.startedAt, "duration": body.duration, "code": body.code,
        "state": "cancelled" if body.code == CANCELLED else "done",
    }
    lines = [{"m": x} if isinstance(x, str) else x.model_dump() for x in body.lines]
    entry = builds.add(LOCAL_ID, run, lines)
    _note(LOCAL_ID, entry, [x["m"] for x in lines], body.seen)
    return entry


@router.get("/cache")
async def build_cache():
    """The build cache's size (the engine's own figures where it has them), fast unlike all of `system df`."""
    df = await query_json("system/df", params={"type": "build-cache"})
    part = summarise_df({"BuildCache": df.get("BuildCache") or [], "BuildCacheUsage": df.get("BuildCacheUsage")})["buildCache"]
    return {k: part[k] for k in ("count", "active", "size", "reclaimable")}


# ---- the docker CLI on an SSH engine's server (services/remotecli.py) ------------------------------------


def _ssh_only() -> None:
    if engines.is_local or engines.tunnel is None:
        raise HTTPException(400, "On the local engine, Pierside runs docker from the UI with your own docker CLI")


def _build_args(args: list[str]) -> None:
    if args[:2] in (["buildx", "build"], ["buildx", "bake"]) or args[:1] == ["build"]:
        return
    raise HTTPException(400, "Only docker buildx build, docker buildx bake or docker build")


def _read_args(args: list[str]) -> None:
    """Reads about builds (and removing a history record): what the Builds view asks the server."""
    sub = args[1] if args[:1] == ["buildx"] and len(args) > 1 else None
    if sub in ("version", "ls"):
        return
    if sub == "history" and len(args) > 2 and args[2] in ("ls", "inspect", "logs", "rm"):
        return
    if sub == "build" and any(a.startswith("--call") for a in args):  # lists a Dockerfile's targets, builds nothing
        return
    if sub == "bake" and any(a == "--print" or a.startswith("--list") for a in args):
        return
    raise HTTPException(400, "Not a docker command the Builds view reads with")


def _record(job: dict) -> None:
    """A finished or stopped build on the server: kept with its output, and in the notification center."""
    if job["state"] not in ("done", "cancelled", "lost"):
        return
    lines = job["lines"]
    run = {
        "id": job["id"], "kind": job["buildKind"], "name": job["name"], "recipe": job["recipe"], "where": "ssh",
        "startedAt": job["startedAt"], "duration": max(time.time() - job["startedAt"], 0.0),
        "code": CANCELLED if job["state"] == "cancelled" else job["code"], "state": job["state"],
    }
    entry = builds.add(job["engine"], run, lines)
    _note(job["engine"], entry, [x["m"] for x in lines], seen=False)


class RemoteBuild(BaseModel):
    kind: Literal["build", "bake"]
    name: str = Field("", max_length=300)
    recipe: dict
    args: list[str] = Field(max_length=500)  # everything after `docker`
    cwd: str = Field("", max_length=4096)

    @field_validator("recipe")
    @classmethod
    def check_recipe(cls, v: dict) -> dict:
        return _recipe(v)


# The CLI on Linux doesn't print "View build details: docker-desktop://…" (Windows' does), so a buildx run on
# the server writes --metadata-file into a temporary file and this prints its records as the same lines,
# for build ("View build details: …") and bake ("  <target>: …" per target), which parse_refs and the UI read.
# A bake target's name has no dot, unlike a build's own keys (buildx.build.provenance).
_PRINT_REFS = (
    "awk '/^  \"[A-Za-z0-9_-]+\": \\{/ { t = $1; gsub(/[\":]/, \"\", t) } "
    "/\"buildx\\.build\\.ref\"/ { r = $0; sub(/.*\"buildx\\.build\\.ref\": *\"/, \"\", r); sub(/\".*/, \"\", r); "
    "if (t != \"\") print \"  \" t \": docker-desktop://dashboard/build/\" r; "
    "else print \"View build details: docker-desktop://dashboard/build/\" r }' \"$m\""
)


def _with_refs(args: list[str], cwd: str) -> str:
    """`docker buildx build|bake …` with --metadata-file, then the records it names, exiting with docker's code."""
    head = remotecli.docker_command(args[:2], cwd)
    rest = " ".join(shlex.quote(a) for a in args[2:])
    return (
        "m=$(mktemp) || exit 1; trap 'rm -f \"$m\"' EXIT; trap 'exit 129' HUP INT TERM; "
        f"{head} --metadata-file \"$m\" {rest}; rc=$?; {_PRINT_REFS}; exit $rc"
    )


@router.post("/run")
async def run_remote(body: RemoteBuild):
    _ssh_only()
    _build_args(body.args)
    buildx = body.args[:1] == ["buildx"]
    command = _with_refs(body.args, body.cwd) if buildx else remotecli.docker_command(body.args, body.cwd)
    jid = remotecli.start(command, _record, kind="build", buildKind=body.kind, name=body.name, recipe=body.recipe, startedAt=time.time())
    return {"id": jid}


@router.get("/run/{jid}")
async def run_status(jid: str, since: int = 0):
    return remotecli.status(jid, since, "build")


@router.delete("/run/{jid}")
async def run_cancel(jid: str):
    return remotecli.cancel(jid, "build")


class CliRead(BaseModel):
    args: list[str] = Field(max_length=200)
    cwd: str = Field("", max_length=4096)


@router.post("/cli")
async def cli_read(body: CliRead):
    """A short docker command on the server, its output returned whole: {code, stdout, stderr}."""
    _ssh_only()
    _read_args(body.args)
    return await remotecli.output(remotecli.docker_command(body.args, body.cwd))
