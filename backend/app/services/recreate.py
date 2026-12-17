"""Replace a container with a fresh one (Pull & recreate, Edit, MCP's recreate_container).

The old container is stopped and renamed aside, the new one is created under its name (or the new
name an edit gives it) from the old one's Config + HostConfig, or from the edited ones, joined to every
network, and started if the old one ran. If anything fails, the new one is removed and the old one gets
its name and state back. Data in the old container's writable layer is lost unless the old container is
kept (Edit's "keep the old container": stopped, restart policy "no", under a name of its own); volumes
(named and anonymous) are kept, because the new container mounts the same ones (HostConfig.Mounts /
Binds, and the anonymous volumes by Mounts).

What the old container only had from its image (inspect shows Env, Labels, WorkingDir, User, Cmd, ...
merged with the image's) is left out of the new create, so the new container takes it from its own
image: after a pull or an edit to another tag, the new image's values apply instead of the old one's.
"""

import json
import time
from dataclasses import dataclass
from typing import Callable

import aiodocker

SWARM_TASK_LABEL = "com.docker.swarm.task.id"
SPECIAL_NETWORK_MODES = ("container:", "host", "none")


class RecreateError(Exception):
    """The new container couldn't be made; the old one was put back. The message is for the user."""


@dataclass
class Replaced:
    id: str
    kept: str | None = None  # the old container's name when it was kept


def sourceless(m: dict) -> bool:
    """A HostConfig.Mounts volume without a name (`--mount type=volume,target=/x`): Docker makes a new
    anonymous volume for it at every create, so a recreate must name the one the container has."""
    return m.get("Type") == "volume" and not m.get("Source")


def anonymous_volumes(info: dict) -> list[dict]:
    """The container's anonymous volumes as Mounts, so the new container gets the same data (a create
    from Config alone would make new empty ones for the image's VOLUMEs, and so would a sourceless
    Mounts entry)."""
    host = info.get("HostConfig") or {}
    taken = {m.get("Target") for m in host.get("Mounts") or [] if not sourceless(m)} | {b.split(":")[1] for b in host.get("Binds") or [] if b.count(":") >= 1}
    out = []
    for m in info.get("Mounts") or []:
        if m.get("Type") == "volume" and m.get("Destination") not in taken and m.get("Name"):
            out.append({"Type": "volume", "Source": m["Name"], "Target": m["Destination"], "ReadOnly": not m.get("RW", True)})
    return out


_anonymous_volumes = anonymous_volumes  # the old name


def _pairs(items: list[str] | None) -> dict[str, str]:
    out = {}
    for e in items or []:
        k, _, v = e.partition("=")
        out[k] = v
    return out


def without_image_defaults(config: dict, image_config: dict) -> dict:
    """`config` without what equals its image's own (Docker merges the image's back at create): so a
    new image's values apply. Env and Labels entry by entry, the rest field by field."""
    config = dict(config)
    img = image_config or {}
    if img:
        image_env = set(img.get("Env") or [])
        if config.get("Env") is not None:
            config["Env"] = [e for e in config["Env"] if e not in image_env]
        image_labels = img.get("Labels") or {}
        if config.get("Labels"):
            config["Labels"] = {k: v for k, v in config["Labels"].items() if image_labels.get(k) != v}
        for key in ("WorkingDir", "User", "Healthcheck", "StopSignal", "Shell", "Volumes"):
            if key in config and config[key] == img.get(key):
                config.pop(key)
        if config.get("Entrypoint") == img.get("Entrypoint"):
            config.pop("Entrypoint", None)
            if config.get("Cmd") == img.get("Cmd"):
                config.pop("Cmd", None)
        exposed = set(img.get("ExposedPorts") or {})
        if config.get("ExposedPorts"):
            config["ExposedPorts"] = {p: v for p, v in config["ExposedPorts"].items() if p not in exposed}
    config.pop("OnBuild", None)
    config.pop("ArgsEscaped", None)
    return config


def endpoint(net: dict, cid: str, aliases: list[str] | None = None) -> dict:
    """An endpoint config for the new container from the old one's (its short id isn't an alias the new one should get)."""
    if aliases is None:
        aliases = [a for a in net.get("Aliases") or [] if a != cid[:12]]
    return {"Aliases": aliases, "IPAMConfig": net.get("IPAMConfig"), "Links": net.get("Links"), "DriverOpts": net.get("DriverOpts")}


def _message(e: Exception) -> str:
    if isinstance(e, aiodocker.DockerError):
        return (e.message.get("message") if isinstance(e.message, dict) else e.message) or str(e)
    return str(e) or type(e).__name__


async def _free_name(docker: aiodocker.Docker, want: str) -> str:
    """`want`, or want-2, want-3, ... when a container has that name."""
    for n in range(1, 100):
        name = want if n == 1 else f"{want}-{n}"
        try:
            await docker._query_json(f"containers/{name}/json")
        except aiodocker.DockerError as e:
            if e.status == 404:
                return name
            raise
    raise RecreateError(f"No free name like {want}")


async def replace(
    docker: aiodocker.Docker,
    info: dict,
    *,
    config: dict | None = None,
    host: dict | None = None,
    name: str | None = None,
    networks: dict[str, list[str]] | None = None,
    drop_anonymous: set[str] | None = None,
    keep_old: str | None = None,
    on_phase: Callable[[str], None] | None = None,
    on_created: Callable[[str, str], None] | None = None,
) -> Replaced:
    """Replace the inspected container. `config` / `host` replace its Config / HostConfig (edited),
    `name` its name, `networks` its networks (name -> aliases; None = the same ones), `drop_anonymous`
    the targets of anonymous volumes not to carry over; `keep_old` keeps
    the old container (stopped, under that name or a free one like it) instead of removing it.
    `on_phase` is told "stopping" / "creating" / "starting" / "finishing"; `on_created(old id, new id)`
    runs once the new container is there, before the old one goes. Raises RecreateError (the old one
    put back) or aiodocker.DockerError (before anything was changed)."""
    phase = on_phase or (lambda _p: None)
    old_config = info.get("Config") or {}
    config, host = dict(config if config is not None else old_config), dict(host if host is not None else info.get("HostConfig") or {})
    if (old_config.get("Labels") or {}).get(SWARM_TASK_LABEL):
        raise RecreateError("This container is a Swarm task; Swarm recreates those itself.")
    cid = info["Id"]
    old_name = info["Name"].lstrip("/")
    name = name or old_name
    was_running = bool((info.get("State") or {}).get("Running"))
    if config.get("Hostname") == cid[:12]:
        config.pop("Hostname", None)  # the default (the container id); the new one gets its own
    try:
        image_config = (await docker._query_json(f"images/{info.get('Image')}/json")).get("Config") or {}
    except aiodocker.DockerError:
        image_config = {}
    config = without_image_defaults(config, image_config)
    # Sourceless volume mounts go: their volume comes back by its name below (or not, when dropped).
    if host.get("Mounts"):
        host["Mounts"] = [m for m in host["Mounts"] if not sourceless(m)] or None
    # The anonymous volumes, except where the new container mounts something else or an edit dropped one.
    mounted = {m.get("Target") for m in host.get("Mounts") or []} | {b.split(":")[1] for b in host.get("Binds") or [] if b.count(":") >= 1}
    anonymous = [m for m in anonymous_volumes(info) if m["Target"] not in mounted and m["Target"] not in (drop_anonymous or set())]
    if anonymous:
        host["Mounts"] = [*(host.get("Mounts") or []), *anonymous]
    old_networks = (info.get("NetworkSettings") or {}).get("Networks") or {}
    # A port published without a host port (-p 80) gets a random one at every create: keep the one the
    # old container had, so its address stays the same.
    actual = (info.get("NetworkSettings") or {}).get("Ports") or {}
    if host.get("PortBindings"):
        bindings = {}
        for port, binds in host["PortBindings"].items():
            have = [b for b in actual.get(port) or [] if b.get("HostPort")]
            out = []
            for b in binds or []:
                b = dict(b)
                if not b.get("HostPort"):
                    same = next((a for a in have if (a.get("HostIp") or "") in (b.get("HostIp") or "", "0.0.0.0", "::")), None)
                    if same:
                        b["HostPort"] = same["HostPort"]
                out.append(b)
            bindings[port] = out
        host["PortBindings"] = bindings

    special = str(host.get("NetworkMode", "")).startswith(SPECIAL_NETWORK_MODES)
    if networks is None:
        wanted = {n: endpoint(s, cid) for n, s in old_networks.items()}
    else:
        wanted = {n: endpoint(old_networks.get(n) or {}, cid, aliases) for n, aliases in networks.items()}
        mode = host.get("NetworkMode") or "default"
        if not special and (mode if mode != "default" else "bridge") not in wanted:
            host["NetworkMode"] = next(iter(wanted), "none")  # the network it was created on was taken away
    mode = host.get("NetworkMode") or "default"
    first = mode if mode in wanted else "bridge" if mode == "default" and "bridge" in wanted else next(iter(wanted), None)
    # A published port must be exposed (the image's are merged back by Docker).
    if host.get("PortBindings"):
        config["ExposedPorts"] = {**(config.get("ExposedPorts") or {}), **{p: {} for p in host["PortBindings"]}}
    body = {**config, "HostConfig": host}
    if first and not special:
        body["NetworkingConfig"] = {"EndpointsConfig": {first: wanted[first]}}

    async def post(path: str, data: dict | None = None, **params):
        kwargs: dict = {"method": "POST", "params": params or None}
        if data is not None:
            kwargs["data"] = json.dumps(data)
            kwargs["headers"] = {"Content-Type": "application/json"}
        return await docker._query_json(path, **kwargs)

    parked = f"{old_name}_replaced_{int(time.time())}"
    if was_running:
        phase("stopping")
        await post(f"containers/{cid}/stop")
    await post(f"containers/{cid}/rename", name=parked)
    new_id = None
    try:
        phase("creating")
        new_id = (await post("containers/create", body, name=name))["Id"]
        for net, settings in wanted.items():
            if net != first and "NetworkingConfig" in body:
                await post(f"networks/{net}/connect", {"Container": new_id, "EndpointConfig": settings})
        if was_running:
            phase("starting")
            await post(f"containers/{new_id}/start")
    except Exception as e:
        # Put things back as they were.
        if new_id:
            try:
                await docker._query_json(f"containers/{new_id}", method="DELETE", params={"force": "true"})
            except aiodocker.DockerError:
                pass
        await post(f"containers/{cid}/rename", name=old_name)
        if was_running:
            await post(f"containers/{cid}/start")
        raise RecreateError(f"The new container couldn't be {'started' if new_id else 'created'} ({_message(e)}); the old one was put back.") from e
    phase("finishing")
    if on_created:
        on_created(cid, new_id)
    if keep_old:
        # Stopped for good: "always" would start it again when the engine restarts.
        try:
            await post(f"containers/{cid}/update", {"RestartPolicy": {"Name": "no"}})
        except aiodocker.DockerError:
            pass
        kept = parked
        try:
            kept = await _free_name(docker, keep_old)
            await post(f"containers/{cid}/rename", name=kept)
        except (aiodocker.DockerError, RecreateError):
            kept = parked
        return Replaced(new_id, kept)
    await docker._query_json(f"containers/{cid}", method="DELETE", params={"force": "true"})
    return Replaced(new_id)


async def recreate(docker: aiodocker.Docker, info: dict, on_created: Callable[[str, str], None] | None = None) -> str:
    """Recreate the inspected container with the same settings; returns the new container's id.
    Raises RecreateError (the old one put back) or aiodocker.DockerError (before anything was changed)."""
    return (await replace(docker, info, on_created=on_created)).id
