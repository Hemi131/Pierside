"""Compose projects Pierside remembers, and running `docker compose` for remote engines.

On the local engine the UI runs the real `docker compose` on the user's machine itself (through
Rancher's docker CLI, in the project folder), since that's where the compose files are. For an SSH
engine the files are on the server, so the backend runs `docker compose` there over the engine's
SSH connection, as a background job the UI polls for output.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services import busy, composelabels, containers as containers_svc, mcp_question, remotecli
from app.services.composereg import registry
from app.services.engines import engines
from app.services.notifications import notifications

router = APIRouter(prefix="/compose", tags=["compose"])


def _shown(entry: dict) -> dict:
    """What the user confirms: everything a run would take from the entry, with nothing hidden in it."""
    options = entry.get("options") if isinstance(entry.get("options"), dict) else {}
    up, down = [o if isinstance(o := options.get(k), dict) else {} for k in ("up", "down")]
    rows = [("Compose file", f) for f in entry.get("configFiles") or []]
    rows += [("Project folder", entry.get("workingDir") or "")]
    rows += [("Env file", f) for f in entry.get("envFiles") or []]
    rows += [("Env files set in the options", up.get("envFile")), ("Profiles", ", ".join(map(str, up.get("profiles") or [])))]
    rows += [("Extra arguments for up", up.get("extra")), ("Extra arguments for down", down.get("extra"))]
    items, hidden = [], False
    for label, value in rows:
        if value:
            text, unseen = mcp_question.one_line(str(value))
            items.append({"label": label, "value": text})
            hidden = hidden or unseen
    return {"items": items, "hidden": hidden}


def _public(entry: dict) -> dict:
    files = entry.get("configFiles") or []
    needs = composelabels.needs_confirm(entry)
    return {
        "configFiles": files,
        "workingDir": entry.get("workingDir") or "",
        "envFiles": entry.get("envFiles") or [],
        "options": entry.get("options") or {},
        "lastSeen": entry.get("lastSeen"),
        "needsConfirm": needs,  # the UI shows the location before anything reads it
        "confirm": _shown(entry) if needs else None,
        "remote": any(composelabels.is_remote(f) for f in files),
        "optionsOnly": needs and not composelabels.place_needs_confirm(entry),  # only the options are in question
    }


@router.get("/projects")
async def list_projects():
    """Remembered projects of the active engine with their live state (also ones that are down)."""
    containers = await containers_svc.list_containers(all=True)
    registry.observe(engines.active_id, containers)
    live: dict[str, list[dict]] = {}
    for c in containers:
        if c.get("project") and not c.get("isExtension"):
            live.setdefault(c["project"], []).append(c)
    out = []
    for name, entry in registry.projects(engines.active_id).items():
        cs = live.get(name, [])
        out.append(
            {
                "name": name,
                **_public(entry),
                "containers": len(cs),
                "running": sum(1 for c in cs if c["state"] == "running"),
                "services": sorted({c["service"] for c in cs if c.get("service")}),
            }
        )
    meta = engines.active_meta()
    return {"engine": {"id": meta["id"], "type": meta["type"]}, "projects": sorted(out, key=lambda p: p["name"]), "keepRemoved": registry.keep_removed}


class ComposeSettings(BaseModel):
    keepRemoved: bool


@router.get("/settings")
async def get_settings():
    return {"keepRemoved": registry.keep_removed}


@router.put("/settings")
async def put_settings(body: ComposeSettings):
    """Turned off, projects without containers are forgotten at the next listing of their engine."""
    registry.set_keep_removed(body.keepRemoved)
    return {"keepRemoved": registry.keep_removed}


class ProjectUpdate(BaseModel):
    configFiles: list[str] | None = None
    workingDir: str | None = None
    options: dict | None = None


@router.put("/projects/{name}")
async def update_project(name: str, body: ProjectUpdate):
    if not name.strip():
        raise HTTPException(400, "A project name is required")
    return _public(registry.upsert(engines.active_id, name, body.configFiles, body.workingDir, body.options))


class Location(BaseModel):
    configFiles: list[str]
    workingDir: str = ""
    envFiles: list[str] = []
    options: dict | None = None  # as they were shown


@router.post("/projects/{name}/confirm")
async def confirm_project(name: str, shown: Location):
    """The user was shown this location and these options and says they are theirs."""
    try:
        return _public(registry.confirm(engines.active_id, name, shown.model_dump(exclude={"options"}), shown.options))
    except KeyError:
        raise HTTPException(404, "Pierside doesn't remember this project any more")
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.delete("/projects/{name}")
async def forget_project(name: str):
    registry.forget(engines.active_id, name)
    return {"ok": True}


# ---- remote runner (services/remotecli.py) -------------------------------------------------------


class RunCompose(BaseModel):
    args: list[str]  # everything after `docker compose`
    cwd: str = ""


def _record(job: dict) -> None:
    """The run's result in the notification center (unread until the dialog showed it: ref)."""
    if job["state"] not in ("done", "lost"):
        return
    sub = next((a for a in job["args"] if a in _SUBCOMMANDS), "")
    if not sub:  # `config`, `ps` and the like: the dialog's probes, nothing that changed
        return
    what = f"docker compose {sub}"
    link = {"route": ["projects", job["project"]] if job["project"] else ["containers"], "engineId": job["engine"]}
    if job["state"] == "lost":
        notifications.add("job", "warning", "Compose: connection lost", f"{what} ({job['project'] or 'project'}): {remotecli.LOST_TEXT}", engine_id=job["engine"], link=link, ref=f"compose:{job['id']}")
    elif job["code"] == 0:
        notifications.add("job", "success", "Compose finished", f"{what} ({job['project'] or 'project'}) finished.", engine_id=job["engine"], link=link, ref=f"compose:{job['id']}")
    else:
        tail = composelabels.without_values("\n".join(line["m"] for line in job["lines"]))  # kept in a file
        tail = "\n".join(tail.splitlines()[-8:])
        notifications.add("job", "error", "Compose failed", f"{what} ({job['project'] or 'project'}) exited with code {job['code']}.\n{tail}".strip(),
                          engine_id=job["engine"], link=link, ref=f"compose:{job['id']}")


_SUBCOMMANDS = {"up", "down", "start", "stop", "restart", "pull", "build", "rm", "create", "kill", "pause", "unpause", "push"}


def _project_of(args: list[str]) -> str:
    for i, a in enumerate(args):
        if a in ("-p", "--project-name") and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--project-name="):
            return a.split("=", 1)[1]
    return ""


@router.post("/run")
async def run_remote(body: RunCompose):
    if engines.is_local or engines.tunnel is None:
        raise HTTPException(400, "On the local engine, Pierside runs docker compose from the UI")
    project = _project_of(body.args)
    if project and not {"pull", "build", "push"} & set(body.args):
        busy.check_containers(engines.active_id, *(c["Id"] for c in await containers_svc.project_containers(project)))
    command = remotecli.docker_command(["compose", *body.args], body.cwd)
    return {"id": remotecli.start(command, _record, own=any(a in _SUBCOMMANDS for a in body.args), kind="compose", args=body.args, project=project)}


@router.get("/run/{jid}")
async def run_status(jid: str, since: int = 0):
    return remotecli.status(jid, since, "compose")


@router.delete("/run/{jid}")
async def run_cancel(jid: str):
    return remotecli.cancel(jid, "compose")
