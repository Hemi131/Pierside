"""Replace a container with a fresh one that has the same settings (Pull & recreate, MCP's
recreate_container).

The old container is stopped and renamed aside, the new one is created under its name from the old
one's Config + HostConfig, joined to every network the old one was on, and started if the old one
ran. If anything fails, the new one is removed and the old one gets its name and state back. Data
in the old container's writable layer is lost; volumes (named and anonymous) are kept, because the
new container mounts the same ones (HostConfig.Mounts / Binds, and the anonymous volumes by Mounts).
"""

import json
import time

import aiodocker

SWARM_TASK_LABEL = "com.docker.swarm.task.id"


class RecreateError(Exception):
    """The new container couldn't be made; the old one was put back. The message is for the user."""


def _anonymous_volumes(info: dict) -> list[dict]:
    """The container's anonymous volumes as Mounts, so the new container gets the same data (a create
    from Config alone would make new empty ones for the image's VOLUMEs)."""
    host = info.get("HostConfig") or {}
    taken = {m.get("Target") for m in host.get("Mounts") or []} | {b.split(":")[1] for b in host.get("Binds") or [] if b.count(":") >= 1}
    out = []
    for m in info.get("Mounts") or []:
        if m.get("Type") == "volume" and m.get("Destination") not in taken and m.get("Name"):
            out.append({"Type": "volume", "Source": m["Name"], "Target": m["Destination"], "ReadOnly": not m.get("RW", True)})
    return out


async def recreate(docker: aiodocker.Docker, info: dict) -> str:
    """Recreate the inspected container; returns the new container's id. Raises RecreateError (the
    old one put back) or aiodocker.DockerError (before anything was changed)."""
    config, host = dict(info.get("Config") or {}), dict(info.get("HostConfig") or {})
    if (config.get("Labels") or {}).get(SWARM_TASK_LABEL):
        raise RecreateError("This container is a Swarm task; Swarm recreates those itself.")
    cid = info["Id"]
    name = info["Name"].lstrip("/")
    was_running = bool((info.get("State") or {}).get("Running"))
    if config.get("Hostname") == cid[:12]:
        config.pop("Hostname", None)  # the default (the container id); the new one gets its own
    anonymous = _anonymous_volumes(info)
    if anonymous:
        host["Mounts"] = [*(host.get("Mounts") or []), *anonymous]
    networks = (info.get("NetworkSettings") or {}).get("Networks") or {}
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

    def endpoint(net: dict) -> dict:
        aliases = [a for a in net.get("Aliases") or [] if a != cid[:12]]
        return {"Aliases": aliases, "IPAMConfig": net.get("IPAMConfig"), "Links": net.get("Links"), "DriverOpts": net.get("DriverOpts")}

    first = host.get("NetworkMode") if host.get("NetworkMode") in networks else next(iter(networks), None)
    body = {**config, "HostConfig": host}
    if first and not str(host.get("NetworkMode", "")).startswith(("container:", "host", "none")):
        body["NetworkingConfig"] = {"EndpointsConfig": {first: endpoint(networks[first])}}

    async def post(path: str, data: dict | None = None, **params):
        kwargs: dict = {"method": "POST", "params": params or None}
        if data is not None:
            kwargs["data"] = json.dumps(data)
            kwargs["headers"] = {"Content-Type": "application/json"}
        return await docker._query_json(path, **kwargs)

    parked = f"{name}_replaced_{int(time.time())}"
    if was_running:
        await post(f"containers/{cid}/stop")
    await post(f"containers/{cid}/rename", name=parked)
    new_id = None
    try:
        new_id = (await post("containers/create", body, name=name))["Id"]
        for net, settings in networks.items():
            if net != first and "NetworkingConfig" in body:
                await post(f"networks/{net}/connect", {"Container": new_id, "EndpointConfig": endpoint(settings)})
        if was_running:
            await post(f"containers/{new_id}/start")
    except Exception as e:
        # Put things back as they were.
        if new_id:
            try:
                await docker._query_json(f"containers/{new_id}", method="DELETE", params={"force": "true"})
            except aiodocker.DockerError:
                pass
        await post(f"containers/{cid}/rename", name=name)
        if was_running:
            await post(f"containers/{cid}/start")
        message = (e.message.get("message") if isinstance(e.message, dict) else e.message) if isinstance(e, aiodocker.DockerError) else str(e)
        raise RecreateError(f"The new container couldn't be {'started' if new_id else 'created'} ({message}); the old one was put back.") from e
    await docker._query_json(f"containers/{cid}", method="DELETE", params={"force": "true"})
    return new_id
