import asyncio
import json
from typing import Literal

import aiodocker
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services import hostenv, imagecopy, registry, remotecli
from app.services.conflicts import docker_message, safe_start
from app.services.containers import PROJECT_LABEL
from app.services.docker_client import get_docker, query_json
from app.services.engines import EngineError, NeedsSignIn, engines
from app.services.helper import HELPER_LABEL
from app.services.notifications import notifications

router = APIRouter(prefix="/images", tags=["images"])


def is_system(repo: str, labels: dict) -> bool:
    """Rancher/k8s plumbing and extension images; hidden by default (like Docker Desktop)."""
    return repo.startswith(hostenv.SYSTEM_IMAGE_REPOS) or hostenv.EXTENSION_LABEL in labels


def split_ref(ref: str) -> tuple[str, str]:
    """'repo/name:tag' -> ('repo/name', 'tag'); handles registry ports ('host:5000/x')."""
    if "@" in ref:
        return ref.split("@", 1)[0], "<digest>"
    name, sep, tag = ref.rpartition(":")
    if not sep or "/" in tag:
        return ref, "latest"
    return name, tag


async def _usage() -> dict[str, list[dict]]:
    """image id -> containers using it (helpers excluded)."""
    containers = await query_json("containers/json", params={"all": "1"})
    out: dict[str, list[dict]] = {}
    for c in containers:
        labels = c.get("Labels") or {}
        if labels.get(HELPER_LABEL):
            continue
        out.setdefault(c.get("ImageID"), []).append(
            {"id": c["Id"], "name": hostenv.own_name(c), "state": c.get("State"), "project": labels.get(PROJECT_LABEL)}
        )
    return out


@router.get("")
async def list_images():
    images, usage = await asyncio.gather(query_json("images/json", params={"all": "0"}), _usage())
    rows = []
    for img in images:
        if (img.get("Labels") or {}).get(HELPER_LABEL) == "snapshot":
            continue  # a stopped container's snapshot (services/snapshot.py), Pierside's own
        users = usage.get(img["Id"], [])
        base = {
            "id": img["Id"],
            "created": img.get("Created"),
            "size": img.get("Size"),
            "inUse": bool(users),
            "containers": len(users),
            "digests": img.get("RepoDigests") or [],
            "labels": img.get("Labels") or {},
        }
        tags = [t for t in (img.get("RepoTags") or []) if t != "<none>:<none>"]
        if not tags:
            repo = (img.get("RepoDigests") or ["<none>@"])[0].split("@")[0]
            rows.append({**base, "ref": img["Id"], "repo": repo, "tag": "<none>", "dangling": True, "isSystem": False})
        for t in tags:
            repo, tag = split_ref(t)
            rows.append({**base, "ref": t, "repo": repo, "tag": tag, "dangling": False, "isSystem": is_system(repo, base["labels"])})
    return rows


class CopyImage(BaseModel):
    image: str
    target: str  # engine id


# Before the /{ref:path} routes, which would otherwise match /copy/...
@router.post("/copy")
async def copy_image(body: CopyImage):
    """Stream `docker save` from the active engine into `docker load` on another engine (background job)."""
    try:
        engines.require_signed_in(body.target)
        return await imagecopy.start_copy(body.image, body.target)
    except NeedsSignIn:
        raise  # main.py: 409 needsCredentials
    except EngineError as e:
        raise HTTPException(400, str(e))


@router.get("/copy/{jid}")
async def copy_status(jid: str):
    job = imagecopy.get_job(jid)
    if job is None:
        raise HTTPException(404, "Unknown copy job")
    return imagecopy.public(job)


@router.delete("/copy/{jid}")
async def copy_cancel(jid: str):
    return {"cancelled": imagecopy.cancel(jid)}


@router.get("/{ref:path}/details")
async def image_details(ref: str):
    info, history, usage = await asyncio.gather(query_json(f"images/{ref}/json"), query_json(f"images/{ref}/history"), _usage())
    return {"inspect": info, "history": history, "containers": usage.get(info["Id"], [])}


class PullBody(BaseModel):
    ref: str


@router.post("/pull")
async def pull_image(body: PullBody):
    """Blocking pull (the UI uses WS /ws/images/pull for progress)."""
    from app.ws.pull import PullError, pull_here  # late: ws.pull imports this module

    async def ignore(_msg: dict) -> None:
        return None

    try:
        await pull_here(body.ref, ignore)
    except PullError as e:
        raise HTTPException(502, str(e)) from None
    return {"ok": True}


@router.post("/prune")
async def prune_images(mode: Literal["dangling", "unused"] = "dangling"):
    if mode == "dangling":
        # Untagged images only: extension and Kubernetes images are always tagged, so the engine's prune is safe.
        res = await query_json("images/prune", method="POST", params={"filters": json.dumps({"dangling": ["true"]})})
        deleted = [d.get("Deleted") or d.get("Untagged") for d in res.get("ImagesDeleted") or []]
        return {"deleted": [d for d in deleted if d], "spaceReclaimed": res.get("SpaceReclaimed", 0)}
    # All unused: image by image, like AI access's prune. The engine's own prune would also take the
    # images of Rancher Desktop, Kubernetes and extensions that have no container (UI-only ones).
    from app.services.mcp_tools import image_prune_plan  # late: the tools module is large

    async def get(path: str, **params):
        return await query_json(path, params=params or None)

    deleted, failed, reclaimed = [], [], 0
    plan = await image_prune_plan(get, True)
    for e in plan:
        if e["kind"] not in ("delete", "untag"):
            continue
        try:
            for ref in e["remove"]:  # the last tag going removes the image (never forced)
                await query_json(f"images/{ref}", method="DELETE")
            deleted.append(", ".join(e["remove"]) if e["tags"] else e["id"])
            reclaimed += (e["size"] or 0) if e["kind"] == "delete" else 0
        except aiodocker.DockerError as err:
            failed.append(f"{', '.join(e['tags']) or e['id']}: {err.message}")
    kept = [", ".join(e["tags"]) or e["id"] for e in plan if e["kind"] == "protected"]
    return {"deleted": deleted, "spaceReclaimed": reclaimed, "failed": failed, "kept": kept}


class TagBody(BaseModel):
    target: str  # the new name, `repo[:tag]`


def _pushable(text: str) -> str:
    """A tag reference (`name:tag`, registry allowed), or 400: no digest, id, option or `<none>`."""
    ref = text.strip()
    parsed = registry.parse_ref(ref)
    if not ref or ref.startswith("-") or parsed is None or parsed.digest or "<none>" in ref:
        raise HTTPException(400, f"Not an image name with a tag: {ref or '(empty)'}")
    return ref


@router.post("/{ref:path}/tag")
async def tag_image(ref: str, body: TagBody):
    """Adds the name `target` to the image `ref` (Docker's `docker tag`). Removing a tag is DELETE of that tag."""
    target = _pushable(body.target)
    repo, tag = split_ref(target)
    if repo.startswith(hostenv.SYSTEM_IMAGE_REPOS):
        raise HTTPException(400, f"{repo}: names like this belong to Rancher Desktop's and Kubernetes' own images, which Pierside hides. Choose another name.")
    await query_json(f"images/{ref}/tag", method="POST", params={"repo": repo, "tag": tag})
    return {"ok": True, "ref": target if ":" in target.rsplit("/", 1)[-1] else f"{target}:latest"}


# ---- Push (SSH engines; on the local engine the UI runs the user's own docker CLI) -----------
# Before the /{ref:path} routes, which would otherwise match /push/...


class PushBody(BaseModel):
    ref: str


def _record_push(job: dict) -> None:
    """A push's result in the notification center (read once the dialog showed its end: ref)."""
    if job["state"] not in ("done", "lost"):
        return
    link = {"route": ["images", job["image"]], "engineId": job["engine"]}
    if job["state"] == "lost":
        notifications.add("job", "warning", "Push: connection lost", f"docker push {job['image']}: {remotecli.LOST_TEXT}", engine_id=job["engine"], link=link, ref=f"push:{job['id']}")
    elif job["code"] == 0:
        notifications.add("job", "success", "Image pushed", f"{job['image']} was pushed from {job['where']}.", engine_id=job["engine"], link=link, ref=f"push:{job['id']}")
    else:
        tail = "\n".join(line["m"] for line in job["lines"][-8:])
        notifications.add("job", "error", "Push failed", f"docker push {job['image']} exited with code {job['code']}.\n{tail}".strip(),
                          engine_id=job["engine"], link=link, ref=f"push:{job['id']}")


@router.post("/push")
async def push_image(body: PushBody):
    """`docker push` on the SSH engine's server, so the server's registry logins apply."""
    if engines.is_local or engines.tunnel is None:
        raise HTTPException(400, "On the local engine, Pierside pushes with your own docker CLI from the UI")
    ref = _pushable(body.ref)
    command = remotecli.docker_command(["push", ref])
    return {"id": remotecli.start(command, _record_push, kind="push", image=ref, where=engines.active_meta()["name"])}


@router.get("/push/{jid}")
async def push_status(jid: str, since: int = 0):
    return remotecli.status(jid, since, "push")


@router.delete("/push/{jid}")
async def push_cancel(jid: str):
    return remotecli.cancel(jid, "push")


@router.delete("/{ref:path}")
async def delete_image(ref: str, force: bool = False):
    """Deleting a tag ref untags it (image stays if it has other tags); deleting an id removes the image."""
    return await query_json(f"images/{ref}", method="DELETE", params={"force": str(force).lower()})


# ---- Run -------------------------------------------------------------------------------------

def host_path(p: str) -> str:
    """A bind source typed on the user's computer, as the active engine sees it (Windows drives on the local engine)."""
    return hostenv.engine_path(p) if engines.is_local else p.strip()


class PortSpec(BaseModel):
    host: str = ""  # empty -> random host port
    container: str  # "80" or "80/udp"


class VolumeSpec(BaseModel):
    source: str  # volume name, Linux path or Windows path
    target: str
    readOnly: bool = False


class EnvSpec(BaseModel):
    key: str
    value: str = ""


class RestartSpec(BaseModel):
    name: str = "no"
    maxRetries: int = 0


class NetworkSpec(BaseModel):
    name: str
    aliases: list[str] = []


class RunBody(BaseModel):
    image: str
    name: str = ""
    ports: list[PortSpec] = []
    volumes: list[VolumeSpec] = []
    env: list[EnvSpec] = []
    restart: RestartSpec = RestartSpec()
    memory: int = 0
    cpus: float = 0
    cmd: list[str] | None = None
    entrypoint: list[str] | None = None
    networks: list[NetworkSpec] = []
    labels: list[EnvSpec] = []


@router.get("/{ref:path}/run-defaults")
async def run_defaults(ref: str):
    info = await query_json(f"images/{ref}/json")
    cfg = info.get("Config") or {}
    return {
        "exposedPorts": sorted((cfg.get("ExposedPorts") or {}).keys(), key=lambda p: int(p.split("/")[0]) if p.split("/")[0].isdigit() else 0),
        "volumes": sorted((cfg.get("Volumes") or {}).keys()),
        "env": cfg.get("Env") or [],
    }


@router.post("/run")
async def run_image(body: RunBody):
    exposed: dict[str, dict] = {}
    bindings: dict[str, list[dict]] = {}
    for p in body.ports:
        cport = p.container.strip()
        if not cport:
            if p.host.strip():
                raise HTTPException(400, f"Give a container port for host port {p.host.strip()}")
            continue
        key = cport if "/" in cport else f"{cport}/tcp"
        exposed[key] = {}
        bindings.setdefault(key, []).append({"HostIp": "", "HostPort": p.host.strip()})
    binds = []
    for v in body.volumes:
        if v.source.strip() and not v.target.strip():
            raise HTTPException(400, f"Give a container path for {v.source.strip()}")
        if not v.source.strip():
            continue  # a VOLUME of the image: Docker makes an unnamed one there
        binds.append(f"{host_path(v.source)}:{v.target.strip()}{':ro' if v.readOnly else ''}")
    if any(not e.key.strip() and e.value for e in [*body.env, *body.labels]):
        raise HTTPException(400, "A variable or label has a value but no name")
    policy = body.restart.name if body.restart.name in ("no", "always", "unless-stopped", "on-failure") else "no"
    host_config: dict = {
        "PortBindings": bindings,
        "Binds": binds,
        "RestartPolicy": {"Name": policy, "MaximumRetryCount": body.restart.maxRetries if policy == "on-failure" else 0},
    }
    if body.memory > 0:
        host_config["Memory"] = body.memory
    if body.cpus > 0:
        host_config["NanoCpus"] = int(round(body.cpus * 1e9))
    config: dict = {
        "Image": body.image,
        "Env": [f"{e.key}={e.value}" for e in body.env if e.key.strip()],
        "ExposedPorts": exposed,
        "Labels": {e.key.strip(): e.value for e in body.labels if e.key.strip()},
        "HostConfig": host_config,
    }
    if body.entrypoint is not None:
        config["Entrypoint"] = body.entrypoint or [""]  # none at all (--entrypoint ""): [] would mean the image's
    if body.cmd is not None:
        config["Cmd"] = body.cmd
    networks = [n for n in body.networks if n.name.strip()]
    if networks:
        first = networks[0]
        host_config["NetworkMode"] = first.name
        config["NetworkingConfig"] = {"EndpointsConfig": {first.name: {"Aliases": first.aliases}}}
    docker = get_docker()
    try:
        c = await docker.containers.create(config, name=body.name.strip() or None)
    except aiodocker.DockerError as e:
        if e.status == 404:
            raise HTTPException(404, f"Image {body.image} not found locally; pull it first")
        raise
    # busy: just created
    for n in networks[1:]:
        try:
            await docker._query_json(f"networks/{n.name}/connect", method="POST", data=json.dumps({"Container": c.id, "EndpointConfig": {"Aliases": n.aliases}}), headers={"Content-Type": "application/json"})
        except aiodocker.DockerError as e:
            raise HTTPException(e.status, f"Container created, but connecting it to {n.name} failed: {docker_message(e)}")
    # Keep the created container (like `docker run`), but report why it didn't start.
    try:
        await safe_start(c.id)
    except HTTPException as e:
        msg = e.detail.get("message") if isinstance(e.detail, dict) else e.detail
        raise HTTPException(e.status_code, f"Container created but failed to start: {msg}")
    except aiodocker.DockerError as e:
        raise HTTPException(e.status, f"Container created but failed to start: {docker_message(e)}")
    return {"id": c.id}
