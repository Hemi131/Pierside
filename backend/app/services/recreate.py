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

Being cut off: a replacement runs on a client of its own (`start`), so an engine switch or a closed
dialog doesn't end it. Its steps are written to /data/recreating.json first, so when the connection or
Pierside itself goes in the middle, `recover` finishes it (the new container ran already) or puts the
old one back, as soon as the engine can be reached again. The same retries start the containers a volume
transfer had stopped when it was cut off (volumexfer.start_left).

While it runs, the container and those that follow it are held in services/busy.py: everything else that would
change them is refused.

Containers that share this one's network, PID or IPC namespace (`--network container:x`) name it by its
id and would never start again: they are recreated after it, onto the new one, and so are the ones that
share those (`sharers`, the whole chain). The same goes for containers that `--link` to it on the default
bridge: Docker ties a link to the container itself, not to its name.
"""

import asyncio
import hashlib
import json
import logging
import os
import posixpath
import re
import secrets
import time
from dataclasses import dataclass, field
from itertools import chain, repeat
from typing import Awaitable, Callable

import aiodocker

from app.services import busy, hostenv, volumexfer
from app.services.conflicts import port_failure
from app.services.containers import ONEOFF_LABEL, PROJECT_LABEL, SERVICE_LABEL
from app.services.engines import DATA_DIR, LOCAL_ID, NeedsSignIn, engines
from app.services.store import keep_unreadable, write_json

log = logging.getLogger("pierside.recreate")

SWARM_TASK_LABEL = "com.docker.swarm.task.id"
SPECIAL_NETWORK_MODES = ("container:", "host", "none")
JOURNAL = os.path.join(DATA_DIR, "recreating.json")
KEEP_SUFFIX = "-before-edit"
LINK = "link"  # in a sharer's `how`, beside the words of SHARED_MODES
SHARED_MODES = {"NetworkMode": "network", "PidMode": "PID namespace", "IpcMode": "IPC namespace"}
NO_TIME = "0001-01-01T"  # Docker's StartedAt of a container that never ran
SHUTDOWN_S = 5  # for replacements under way when Pierside ends; the rest is finished at the next start


class RecreateError(Exception):
    """The new container couldn't be made; the old one was put back. The message is for the user."""


class _Gone(RecreateError):
    """The container was deleted before anything replaced it."""


class Unsafe(RecreateError):
    """`before_start` refuses the container's mounts: the old one has them too, so it isn't started either."""


class Interrupted(RecreateError):
    """The engine can't be reached in the middle of it: the journal says how it goes on."""


@dataclass
class Replaced:
    id: str
    kept: str | None = None  # the old container's name when it was kept
    also: list[str] = field(default_factory=list)  # containers sharing its network, recreated after it
    problems: list[str] = field(default_factory=list)  # what went wrong with those
    remarks: list[str] = field(default_factory=list)  # what else the user should know, nothing wrong

    def note(self) -> str:
        """For the message: what happened to the containers that share this one's network."""
        out = f" {', '.join(self.also)} {'was' if len(self.also) == 1 else 'were'} recreated too, to work with it again." if self.also else ""
        return out + "".join(f" {p}" for p in [*self.remarks, *self.problems])


def auto_removed(info: dict) -> str | None:
    """Why a recreate would lose this container: it was started with --rm and runs, so Docker deletes it
    and its anonymous volumes the moment it is stopped; there would be nothing to carry over or put back."""
    if (info.get("HostConfig") or {}).get("AutoRemove") and (info.get("State") or {}).get("Running"):
        return "This container was started with --rm: Docker deletes it, with its unnamed volumes, as soon as it stops, so Pierside can't recreate it. Nothing was changed."
    return None


def sourceless(m: dict) -> bool:
    """A HostConfig.Mounts volume without a name (`--mount type=volume,target=/x`): Docker makes a new
    anonymous volume for it at every create, so a recreate must name the one the container has."""
    return m.get("Type") == "volume" and not m.get("Source")


def clean_path(path: str | None) -> str:
    """A path in the container as Docker lists it in Mounts: `-v data:/data/` and `//data` are /data there."""
    return posixpath.normpath("/" + (path or "").lstrip("/"))


def mount_targets(host: dict) -> set[str]:
    """Where a HostConfig mounts something named, as Docker lists the paths."""
    return {clean_path(m.get("Target")) for m in host.get("Mounts") or [] if not sourceless(m)} | {clean_path(b.split(":")[1]) for b in host.get("Binds") or [] if b.count(":") >= 1}


def anonymous_volumes(info: dict) -> list[dict]:
    """The container's anonymous volumes as Mounts, so the new container gets the same data (a create
    from Config alone would make new empty ones for the image's VOLUMEs, and so would a sourceless
    Mounts entry)."""
    taken = mount_targets(info.get("HostConfig") or {})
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


def own_entrypoint(config: dict, img: dict) -> bool:
    """The image's entrypoint, but not its command: only `--entrypoint` with the image's own one gives that. Without
    an entrypoint in the create, Docker would fill in both."""
    return bool(config.get("Entrypoint") and config["Entrypoint"] == img.get("Entrypoint") and img.get("Cmd") and not config.get("Cmd"))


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
        if own_entrypoint(config, img):
            pass  # both stay: given an entrypoint, Docker adds no command
        elif config.get("Entrypoint") == img.get("Entrypoint"):
            config.pop("Entrypoint", None)
            if config.get("Cmd") == img.get("Cmd"):
                config.pop("Cmd", None)
        elif not config.get("Entrypoint"):
            config["Entrypoint"] = [""]  # cleared (--entrypoint ""): null would mean the image's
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
    out = {"Aliases": aliases, "IPAMConfig": net.get("IPAMConfig"), "Links": net.get("Links"), "DriverOpts": net.get("DriverOpts")}
    if net.get("GwPriority"):
        out["GwPriority"] = net["GwPriority"]
    return out


async def chosen_mac(docker: aiodocker.Docker, cid: str) -> str | None:
    """The MAC address the container was given (--mac-address), None for one Docker made up. The current
    API shows only the address in use, whichever it is; up to 1.45 Config.MacAddress has the chosen one
    (also of a stopped container). An older engine refuses 1.44 and has it in the ordinary inspect."""
    try:
        info = await docker._query_json(f"v1.44/containers/{cid}/json", versioned_api=False)
    except aiodocker.DockerError as e:
        if not _refused(e):
            raise
        return None
    return (info.get("Config") or {}).get("MacAddress") or None


def generation(info: dict) -> str:
    """A fingerprint of a container's settings; its state (a restart) doesn't count."""
    nets = {n: sorted(s.get("Aliases") or []) for n, s in ((info.get("NetworkSettings") or {}).get("Networks") or {}).items()}
    host = dict(info.get("HostConfig") or {})
    host["Links"] = sorted(host.get("Links") or [])  # Docker lists them in another order each time
    data = [info.get("Name"), info.get("Image"), info.get("Config"), host, nets]
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _message(e: Exception) -> str:
    if isinstance(e, aiodocker.DockerError):
        return (e.message.get("message") if isinstance(e.message, dict) else e.message) or str(e)
    return str(e) or type(e).__name__


def _refused(e: Exception) -> bool:
    """The engine answered no, as opposed to not answering (aiodocker's status 900: no connection)."""
    return isinstance(e, RecreateError) and not isinstance(e, Interrupted) or isinstance(e, aiodocker.DockerError) and e.status < 900


async def _ran(docker: aiodocker.Docker, cid: str) -> str | None:
    """"running", "ended", or None for a container that never ran (or is gone)."""
    state = ((await _inspect(docker, cid)) or {}).get("State") or {}
    if state.get("Running"):
        return "running"
    return "ended" if state.get("StartedAt") and not state["StartedAt"].startswith(NO_TIME) else None


# ---- another platform than the engine's own (docker run --platform) ------------------------------------
def _os_arch(platform: dict | None) -> tuple[str, str]:
    p = {k.lower(): v for k, v in (platform or {}).items()}
    return str(p.get("os") or ""), str(p.get("architecture") or "")


def _platform_text(platform: dict | None) -> str:
    p = {k.lower(): v for k, v in (platform or {}).items()}
    return "/".join(str(x) for x in (p.get("os"), p.get("architecture"), p.get("variant")) if x)


async def platform_of(docker: aiodocker.Docker, info: dict) -> str | None:
    """The platform a pull and a create for this container must name: its image's when that isn't the
    engine's own ("linux/arm64/v8"), else None. An image can hold several, so the container's own record goes first."""
    has = (info.get("ImageManifestDescriptor") or {}).get("platform")
    if not has:
        try:
            has = await docker._query_json(f"images/{info.get('Image')}/json")
        except aiodocker.DockerError as e:
            if e.status != 404:
                raise
            return None
    engine = await docker._query_json("version")
    if not all(_os_arch(has)) or _os_arch(has) == (engine.get("Os"), engine.get("Arch")):
        return None
    return _platform_text(has)


async def _has_platform(docker: aiodocker.Docker, ref: str, platform: str) -> bool:
    """Whether the engine has this image for that platform (its containerd store keeps several under one name)."""
    want = tuple(platform.split("/")[:2])
    found = await docker._query_json(f"images/{ref}/json", params={"manifests": "1"})
    return _os_arch(found) == want or any(m.get("Available") and _os_arch((m.get("ImageData") or {}).get("Platform")) == want for m in found.get("Manifests") or [])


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


# ---- containers that share this one's namespaces -------------------------------------------------------
def _shares(info: dict, cid: str) -> list[str]:
    """The HostConfig fields with which this container names the other one."""
    host = info.get("HostConfig") or {}
    return [k for k in SHARED_MODES if str(host.get(k) or "") == f"container:{cid}"]


def _links(info: dict) -> list[tuple[str, str]]:
    """(name, alias) of each container this one was started with `--link` to, on the default bridge. On a
    user's own network Docker has them elsewhere (the endpoint's Links) and goes by the name: nothing breaks."""
    out = []
    for link in (info.get("HostConfig") or {}).get("Links") or []:
        name, _, alias = str(link).partition(":")
        out.append((name.lstrip("/"), alias.rpartition("/")[2] or name.lstrip("/")))
    return sorted(out)


async def sharers(docker: aiodocker.Docker, cid: str) -> list[dict]:
    """The containers that use this one's network, PID or IPC namespace or link to it, and those that do so
    with them, each after the ones it names: [{id, name, running, how, why, of, links, through, project,
    service}]. `why` = the reason Pierside can't recreate one of them, or None; `of` = the ids it names;
    `links` = all its links as [id or None, name, alias], read before Docker rewrites them; `through` = the name
    of the one it names when that isn't this container itself; `service` only for one Compose would make again."""
    few = asyncio.Semaphore(10)

    async def look(other: str) -> dict | None:
        async with few:
            try:
                return await docker._query_json(f"containers/{other}/json")
            except aiodocker.DockerError as e:
                if e.status == 404:
                    return None
                raise

    async def image_gone(image: str) -> bool:
        try:
            await docker._query_json(f"images/{image}/json")
        except aiodocker.DockerError as e:
            if e.status != 404:
                raise
            return True
        return False

    # Never Pierside's helpers: Docker holds a transfer's helper for as long as its archive is read.
    rows = await docker._query_json("containers/json", params={"all": "1"})
    infos = [i for i in await asyncio.gather(*(look(c["Id"]) for c in rows if c["Id"] != cid and volumexfer.HELPER_LABEL not in (c.get("Labels") or {}))) if i]
    own = await look(cid)
    byname = {i["Name"].lstrip("/"): i for i in [*infos, *([own] if own else [])]}
    linked = {i["Id"]: [(byname.get(name, {}).get("Id"), name, alias) for name, alias in _links(i)] for i in infos}
    # A container starts only when those it links to run (Docker). One that runs beside a stopped one stays.
    stopped = {i["Id"]: next((n for n, _ in _links(i) if not ((byname.get(n) or {}).get("State") or {}).get("Running")), None) for i in infos if (i.get("State") or {}).get("Running")}
    names: dict[str, set[str]] = {}  # who it names -> by whom
    for i in infos:
        for other, _name, _alias in linked[i["Id"]]:
            if other:
                names.setdefault(other, set()).add(i["Id"])
        for k in SHARED_MODES:
            mode = str((i.get("HostConfig") or {}).get(k) or "")
            if mode.startswith("container:"):
                names.setdefault(mode.partition(":")[2], set()).add(i["Id"])
    chain, more = set(), [cid]
    while more:
        new = names.get(more.pop(), set()) - chain
        chain |= new
        more += new
    out: list[dict] = []
    done: dict[str, dict | None] = {cid: None}
    apart: set[str] = set()  # those linked only to one that stays as it is: nothing changes for them
    left = sorted((i for i in infos if i["Id"] in chain), key=lambda i: i["Name"])
    while left:
        # Those whose every one is placed already. A container can only name one that was there first: no circle.
        ready = [i for i in left if not any(p in chain and p not in done and p not in apart for p in [*_named(i), *(o for o, _, _ in linked[i["Id"]])])]
        for info in ready or left:
            row = await _sharer(info, cid, done, image_gone, linked[info["Id"]], stopped.get(info["Id"]))
            if row is None:
                apart.add(info["Id"])
                continue
            out.append(row)
            done[row["id"]] = row
        left = [i for i in left if i["Id"] not in done and i["Id"] not in apart]
    return out


def _named(info: dict) -> list[str]:
    """The ids of the containers whose namespaces this one uses."""
    host = info.get("HostConfig") or {}
    return list(dict.fromkeys(str(host[k]).partition(":")[2] for k in SHARED_MODES if str(host.get(k) or "").startswith("container:")))


async def _sharer(info: dict, cid: str, done: dict, image_gone, links: list[tuple], stopped: str | None) -> dict | None:
    labels, name = (info.get("Config") or {}).get("Labels") or {}, info["Name"].lstrip("/")
    of = [p for p in _named(info) if p in done]
    stuck = next((done[p]["name"] for p in of if done[p] and done[p]["why"]), None)
    # A link to one that can't be recreated goes on working, unlike its network.
    linked = [o for o, _, _ in links if o in done and not (done[o] or {}).get("why")]
    if not of and not linked:
        return None
    how = list(dict.fromkeys([*(SHARED_MODES[k] for p in of for k in _shares(info, p)), *([LINK] if linked else [])]))
    of = list(dict.fromkeys([*of, *linked]))
    why = None
    if hostenv.is_protected(labels, name) or name.startswith("k8s_"):
        why = "Pierside doesn't change its own, extensions' or Kubernetes' containers"
    elif labels.get(SWARM_TASK_LABEL):
        why = "it is a Swarm task"
    elif auto_removed(info):
        why = "it was started with --rm"
    elif (info.get("State") or {}).get("Paused"):
        why = "it is paused"
    elif stuck:
        why = f"it needs {stuck}, which can't be recreated"
    elif stopped:
        why = f"it runs and links to {stopped}, which doesn't run, so Docker would refuse to start it again"
    elif await image_gone(info.get("Image") or ""):
        why = "the image it runs isn't on this engine any more"
    service = labels.get(SERVICE_LABEL) if labels.get(ONEOFF_LABEL) != "True" else None
    return {
        "id": info["Id"], "name": name, "running": bool((info.get("State") or {}).get("Running")), "how": how, "why": why, "of": of, "links": [list(x) for x in links],
        "through": None if cid in of else next((done[p]["name"] for p in of if done[p]), None), "project": labels.get(PROJECT_LABEL), "service": service,
    }


# ---- the journal: what to do when a replacement is cut off ---------------------------------------------
# One entry per container being replaced: {engine, id, name (the old one's), parked (its name aside), new
# (id of the new one, once made), newName, image, running, startedAt, keep (name to keep the old one under), step:
# "replacing" | "finishing" (the new one is up), sharers: [{id, name, running, of, …}] to recreate after it, in
# this order, made: {old id: new id} of it and of those done already, ended: the new one ran and stopped before the
# old one was put away, of: for one of the sharers, the id of the container the whole replacement is about}.
_journal: dict[str, dict] | None = None


def _is_entry(key: str, v) -> bool:
    return (
        isinstance(v, dict) and v.get("id") == key and all(isinstance(v.get(k), str) and v[k] for k in ("engine", "name", "parked", "newName"))
        and (v.get("step") == "replacing" or v.get("step") == "finishing" and isinstance(v.get("new"), str)) and "running" in v
        and isinstance(v.get("sharers") or [], list) and all(isinstance(s, dict) and s.get("id") and s.get("name") and "running" in s for s in v.get("sharers") or [])
    )


def _entries() -> dict[str, dict]:
    global _journal
    if _journal is None:
        try:
            with open(JOURNAL, encoding="utf-8") as f:
                found = json.load(f)
            _journal = {k: v for k, v in found.items() if _is_entry(k, v)}
            if len(_journal) < len(found):
                keep_unreadable(JOURNAL, ValueError("an entry that isn't one"))
        except FileNotFoundError:
            _journal = {}
        except (OSError, ValueError, AttributeError) as e:
            keep_unreadable(JOURNAL, e)
            _journal = {}
    return _journal


def _note(entry: dict, **changes) -> None:
    """Write a step down before it is taken."""
    entry.update(changes)
    if entry.get("engine"):
        _entries()[entry["id"]] = entry
        write_json(JOURNAL, _entries())


def _forget(entry: dict) -> None:
    if entry.get("engine") and _entries().pop(entry["id"], None) is not None:
        write_json(JOURNAL, _entries())


async def _post(docker: aiodocker.Docker, path: str, data: dict | None = None, **params):
    kwargs: dict = {"method": "POST", "params": params or None}
    if data is not None:
        kwargs["data"] = json.dumps(data)
        kwargs["headers"] = {"Content-Type": "application/json"}
    return await docker._query_json(path, **kwargs)


async def _inspect(docker: aiodocker.Docker, ref: str) -> dict | None:
    try:
        return await docker._query_json(f"containers/{ref}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise


async def _delete(docker: aiodocker.Docker, cid: str) -> None:
    try:
        await docker._query_json(f"containers/{cid}", method="DELETE", params={"force": "true"})
    except aiodocker.DockerError as e:
        if e.status != 404:
            raise


async def _undo(docker: aiodocker.Docker, entry: dict, resumed: bool = False) -> bool:
    """Put the old container back: the new one gone, its name, its state. Safe to repeat. True: it had been stopped,
    and was started again.
    `resumed`: picked up later (`recover`), when the stop that was sent may still be going on."""
    old = await _inspect(docker, entry["id"])
    if old is None:
        raise RecreateError(f"the old container ({entry['parked']}) is gone")
    if entry.get("new"):
        await _delete(docker, entry["new"])
    elif old["Name"].lstrip("/") == entry["parked"]:
        # The create may have come through without its answer: only one that never ran, from this image.
        made = await _inspect(docker, entry["newName"])
        if made and made["Id"] != entry["id"] and (made.get("State") or {}).get("Status") == "created" and (made.get("Config") or {}).get("Image") == entry.get("image"):
            await _delete(docker, made["Id"])
    if old["Name"].lstrip("/") == entry["parked"]:
        await _post(docker, f"containers/{entry['id']}/rename", name=entry["name"])
    state = old.get("State") or {}
    running = bool(state.get("Running"))
    if entry["running"] and running and resumed and old["Name"].lstrip("/") == entry["name"] and state.get("StartedAt") == entry.get("startedAt"):
        # Docker goes on with a stop whose caller is gone: another one waits for it to end.
        await _post(docker, f"containers/{entry['id']}/stop")
        running = False
    if not entry["running"] or running:
        return False
    else:
        await _post(docker, f"containers/{entry['id']}/start")
        # Those that share its network lost it when it stopped, as with any restart of it. A link is kept up by Docker.
        for s in entry.get("sharers") or []:
            if s["running"] and s.get("how") != [LINK]:
                try:
                    await _post(docker, f"containers/{s['id']}/restart")
                except aiodocker.DockerError as e:
                    if not _refused(e):
                        raise
                    log.warning("can't restart %s: %s", s["name"], _message(e))
    return True


async def _finish(docker: aiodocker.Docker, entry: dict, on_created: Callable[[str, str], None] | None = None, before_start=None) -> Replaced:
    """The new container is up: the old one goes (or is kept), then the ones sharing its network follow.
    Safe to repeat. Interrupted or no connection: the journal entry stays."""
    done = Replaced(entry["new"])
    cid = entry["id"]
    made = {cid: entry["new"], **(entry.get("made") or {})}
    old = await _inspect(docker, cid)
    if old is None:
        pass
    elif entry.get("keep") and old["Name"].lstrip("/") != entry["parked"]:
        done.kept = old["Name"].lstrip("/")  # before it was cut off
    elif entry.get("keep"):
        # Stopped for good: "always" would start it again when the engine restarts.
        try:
            await _post(docker, f"containers/{cid}/update", {"RestartPolicy": {"Name": "no"}})
        except aiodocker.DockerError as e:
            if not _refused(e):
                raise
        done.kept = entry["parked"]
        try:
            name = await _free_name(docker, entry["keep"])
            await _post(docker, f"containers/{cid}/rename", name=name)
            done.kept = name
        except (aiodocker.DockerError, RecreateError) as e:
            if not _refused(e):
                raise
    else:
        try:
            await _delete(docker, cid)
        except aiodocker.DockerError as e:
            if not _refused(e):
                raise
            # The new one runs: not a failed recreate, only a leftover.
            log.warning("can't remove the replaced container %s: %s", entry["parked"], _message(e))
            done.kept = entry["parked"]
    if entry.get("ended") and done.kept:
        done.remarks.append(f"The new {entry['newName']} started but has stopped since, so the old container was kept, stopped, as {done.kept}: compare them, and delete the one you don't need.")
    for s in list(entry.get("sharers") or []):
        try:
            follower = await _follow(docker, entry, s, made, on_created, before_start)
            if follower:
                made[s["id"]] = follower.id
                done.also.append(s["name"])
                done.remarks += follower.remarks
        except (RecreateError, aiodocker.DockerError) as e:
            if not _refused(e):
                raise
            # What was refused before its first step says "Nothing was changed": not so for the one it needs.
            reason = re.sub(r"\s*Nothing was changed[^.]*\.", "", _message(e)).rstrip(".")
            how = s.get("how") or ["network"]
            shared = " and ".join(h for h in how if h != LINK)
            whose, whom = (s["through"] + "'s", s["through"]) if s.get("through") else ("its", "it")
            relation = " and ".join([*([f"shares {whose} {shared}"] if shared else []), *([f"links to {whom}"] if LINK in how else [])])
            left = "It doesn't work until it is made again." if shared else "Its link doesn't work, and it can't be started again, until it is made again."
            done.problems.append(f"{s['name']}, which {relation}, couldn't be recreated: {reason}. {left}")
        _note(entry, sharers=[x for x in entry["sharers"] if x["id"] != s["id"]], made=made)
    _forget(entry)
    return done


async def _follow(docker: aiodocker.Docker, entry: dict, sharer: dict, made: dict[str, str], on_created, before_start=None) -> Replaced | None:
    """Recreate a container that shares the replaced one's network (or that of one that followed it), onto
    the new ones (`made`: old id -> new id), from the image it runs: only its network was asked about.
    Files changed inside it are kept with its old container, as an edit offers. None: it's gone."""
    from app.services.containeredit import image_of, layer_changes, tag_facts  # late: it imports this module

    if sharer.get("why"):
        raise RecreateError(sharer["why"])
    links = sharer.get("links") or []
    lost = [p for p in sharer.get("of") or [] if p not in made]
    info = await _inspect(docker, sharer["id"])
    if any(p not in {o for o, _, _ in links} or info and _shares(info, p) for p in lost):
        raise RecreateError("it needs one that couldn't be recreated")
    if lost and len(lost) == len(sharer["of"]):
        return None  # it links only to one that stayed as it was
    if info is None:
        # Deleted meanwhile, or done just before this was cut off: then the new one names the new ones.
        there = await _inspect(docker, sharer["name"])
        names = set(_named(there)) if there else set()
        for name, _alias in _links(there) if there else []:
            names.add(((await _inspect(docker, name)) or {}).get("Id"))
        return Replaced(there["Id"]) if there and names & set(made.values()) else None
    host = dict(info.get("HostConfig") or {})
    for old, new in made.items():
        for k in _shares(info, old):
            host[k] = f"container:{new}"
    if links:  # as they were at first: Docker has renamed them after the old container since, or dropped them
        host["Links"] = [f"{made.get(other) or name}:{alias}" for other, name, alias in links]
    config, remarks = dict(info.get("Config") or {}), []
    tag = await tag_facts(docker, info, await image_of(docker, info.get("Image")))
    if tag["imageTag"] != "same":
        if not tag["keepImage"]:
            raise RecreateError("the image it runs isn't on this engine any more")
        remarks.append(f"{sharer['name']} keeps the image it runs, now as {tag['keepImage']}: {config.get('Image')} {'means another one' if tag['imageTag'] == 'moved' else 'is gone'}.")
        config["Image"] = tag["keepImage"]
    changed = layer_changes(info, await docker._query_json(f"containers/{sharer['id']}/changes"))["count"]
    keep = f"{sharer['name']}{KEEP_SUFFIX}" if changed else None
    done = await replace(docker, info, config=config, host=host, keep_old=keep, on_created=on_created, engine=entry.get("engine"), follows={"of": entry["id"], "running": sharer["running"]}, before_start=before_start)
    done.remarks = remarks
    return done


# ---- replacing -----------------------------------------------------------------------------------------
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
    engine: str | None = None,
    follows: dict | None = None,
    before_start: Callable[[aiodocker.Docker, str], Awaitable[None]] | None = None,
) -> Replaced:
    """Replace the inspected container. `config` / `host` replace its Config / HostConfig (edited),
    `name` its name, `networks` its networks (name -> aliases; None = the same ones), `drop_anonymous`
    the targets of anonymous volumes not to carry over; `keep_old` keeps
    the old container (stopped, under that name or a free one like it) instead of removing it.
    `on_phase` is told "stopping" / "creating" / "starting" / "finishing"; `on_created(old id, new id)`
    runs once a new container is up, before its old one goes. `engine` = the id to keep the journal under.
    `follows` = {of, running}: this one shares the network of a container just replaced, and whether it ran.
    `before_start(docker, new id)` looks at the finished new container, and at those that follow, just
    before the start; what it raises puts the old one back (Unsafe: stopped).
    Raises RecreateError: its message says what state the container is in."""
    phase = on_phase or (lambda _p: None)
    try:
        now, body, wanted, first, others, platform, leave = await _prepare(docker, info, config, host, name, networks, drop_anonymous, follows is not None)
    except RecreateError:
        raise
    except Exception as e:
        raise (RecreateError if _refused(e) or follows is None else Interrupted)(f"{_message(e)}. Nothing was changed.") from e
    cid, old_name = now["Id"], now["Name"].lstrip("/")
    name = name or old_name
    try:
        busy.extend(engine or "", (follows or {}).get("of") or cid, {cid: old_name, **{s["id"]: s["name"] for s in others}})
    except busy.Busy as e:
        raise RecreateError(str(e)) from e
    was_running = bool((now.get("State") or {}).get("Running"))
    entry = {
        "engine": engine, "id": cid, "name": old_name, "parked": f"{old_name}_replaced_{int(time.time())}", "new": None, "newName": name, "image": body.get("Image"),
        # One that follows can't run any more on the network it had: nothing to start again.
        "running": was_running and follows is None, "startedAt": (now.get("State") or {}).get("StartedAt"), "keep": keep_old, "step": "replacing", "sharers": others, "of": (follows or {}).get("of"),
    }
    _note(entry)
    new_id = None
    parked = False
    try:
        if was_running:
            phase("stopping")
            await _post(docker, f"containers/{cid}/stop")
            # The stop took its time, and busy.py doesn't see the user's terminal.
            meanwhile = await _settled(docker, cid)
            if meanwhile is None:
                raise _Gone(f"{old_name} was deleted while it was being stopped, so no new container was made.")
            if generation(meanwhile) != generation(now):
                raise RecreateError("it was changed meanwhile")
        await _post(docker, f"containers/{cid}/rename", name=entry["parked"])
        parked = True
        phase("creating")
        new_id = (await _post(docker, "containers/create", body, name=name, **({"platform": platform} if platform else {})))["Id"]
        _note(entry, new=new_id)
        busy.extend(engine or "", (follows or {}).get("of") or cid, {new_id: name})
        for net, settings in wanted.items():
            if net != first and "NetworkingConfig" in body:
                await _post(docker, f"networks/{net}/connect", {"Container": new_id, "EndpointConfig": settings})
        if leave:
            await _post(docker, f"networks/{leave}/disconnect", {"Container": new_id})
        if before_start:
            await before_start(docker, new_id)
        if follows["running"] if follows else was_running:
            phase("starting")
            await _post(docker, f"containers/{new_id}/start")
    except _Gone:
        _forget(entry)
        raise
    except Exception as e:
        if isinstance(e, Unsafe):
            _note(entry, running=False)
        up = None
        again_up = False
        what = f"The new container couldn't be {'started' if new_id else 'created'}" if parked else f"The container couldn't be {'stopped and ' if was_running else ''}set aside"
        try:
            if new_id and not _refused(e):  # no answer: the start may have come through
                up = await _ran(docker, new_id)
            if not up:
                again_up = await _undo(docker, entry)
        except Exception as again:
            if not _refused(again):
                later = "Pierside puts the old one back as soon as it reaches the engine again" if engine else f"The old one may be stopped, as {entry['parked']}"
                raise Interrupted(f"{what}: the connection to the engine was lost ({_message(again)}). {later}.") from e
            _forget(entry)
            raise RecreateError(f"{what} ({_message(e)}), and putting the old one back failed too ({_message(again)}). Look for {entry['parked']} or {old_name} and check its state.") from e
        if not up:
            _forget(entry)
            raise RecreateError(f"{what} ({_message(e)}); " + (("the old one was put back, stopped." if isinstance(e, Unsafe) and was_running else "the old one was put back.") if parked else "it had been stopped meanwhile and was started again." if again_up else "it was left as it was.")) from e
        _came_up(entry, up)
    phase("finishing")
    _note(entry, step="finishing")
    if on_created:
        on_created(cid, new_id)
    try:
        return await _finish(docker, entry, on_created, before_start)
    except Exception as e:  # the new one is up: only the tidying up is left, for `recover`
        if follows:
            raise Interrupted(_message(e)) from e
        log.warning("replacing %s: %s", old_name, _message(e))
        return Replaced(new_id, entry["parked"], problems=[f"The connection to the engine was lost before the old container ({entry['parked']}) was cleaned up; Pierside does that once it reaches the engine again."])


def _came_up(entry: dict, up: str) -> None:
    """The new container ran though nobody saw it start: what it wrote stays. When it has ended since, nobody
    can say whether it worked, so the old one stays too."""
    if up == "ended" and not entry.get("keep"):
        entry.update(keep=f"{entry['name']}{KEEP_SUFFIX}", ended=True)


async def _settled(docker: aiodocker.Docker, cid: str) -> dict | None:
    """The container after its stop; None when it's deleted. A `docker rm -f` kills it first, so a stop
    that waited returns while Docker still removes it ("removing")."""
    for _ in range(100):
        info = await _inspect(docker, cid)
        status = ((info or {}).get("State") or {}).get("Status")
        if status != "removing":
            return None if status == "dead" else info
        await asyncio.sleep(0.1)
    return None


async def _prepare(docker, info, config, host, name, networks, drop_anonymous, follows) -> tuple[dict, dict, dict, str | None, list[dict], str | None, str | None]:
    """Everything read and checked before the first change: (inspect as it is now, the create's body,
    its networks, the one it is created on, the containers that share its network, the platform to name,
    the network to take it off again before its start)."""
    now = await _inspect(docker, info["Id"])
    if now is None:
        raise RecreateError("The container no longer exists.")
    if generation(now) != generation(info):
        raise RecreateError("The container was changed meanwhile. Nothing was changed; try again.")
    old_config = info.get("Config") or {}
    config, host = dict(config if config is not None else old_config), dict(host if host is not None else info.get("HostConfig") or {})
    if (old_config.get("Labels") or {}).get(SWARM_TASK_LABEL):
        raise RecreateError("This container is a Swarm task; Swarm recreates those itself.")
    if why := auto_removed(now):
        raise RecreateError(why)
    cid = info["Id"]
    shared_net = str(host.get("NetworkMode") or "").startswith("container:")
    # The default (the container id): the new one gets its own. In another's network (or the host's
    # names) inspect shows the other's, which Docker refuses to be given, as it does exposed ports.
    if config.get("Hostname") == cid[:12] or shared_net or host.get("UTSMode") == "host":
        config.pop("Hostname", None)
    if shared_net:
        config.pop("Domainname", None)
    try:
        image_config = (await docker._query_json(f"images/{info.get('Image')}/json")).get("Config") or {}
    except aiodocker.DockerError:
        image_config = {}
    try:
        await docker._query_json(f"images/{config.get('Image')}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            raise RecreateError(f"The image {config.get('Image')} isn't on this engine (any more); pull it first. Nothing was changed.") from e
        raise
    platform = await platform_of(docker, info)
    if platform and not await _has_platform(docker, config["Image"], platform):
        if config["Image"] == old_config.get("Image"):
            raise RecreateError(f"The container runs {platform}, and {config['Image']} isn't on this engine for that platform; pull it with --platform {platform} first. Nothing was changed.")
        platform = None  # an edit to another image: whatever that one is made for
    config = without_image_defaults(config, image_config)
    if shared_net:
        config.pop("ExposedPorts", None)
    # Sourceless volume mounts go: their volume comes back by its name below (or not, when dropped).
    if host.get("Mounts"):
        host["Mounts"] = [m for m in host["Mounts"] if not sourceless(m)] or None
    # The anonymous volumes, except where the new container mounts something else or an edit dropped one.
    mounted = mount_targets(host)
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
    leave = None
    if networks is None and not old_networks and not special and not port_failure((info.get("State") or {}).get("Error") or ""):
        # The user took it off every network (Docker does it only after a port failure): the create would
        # put it back on its first one. The mode stays, so it can be connected again ("none" can't).
        leave = "bridge" if mode == "default" else mode
        try:
            await docker._query_json(f"networks/{leave}")
        except aiodocker.DockerError as e:
            if e.status != 404:
                raise
            leave, host["NetworkMode"] = None, "none"
    first = mode if mode in wanted else "bridge" if mode == "default" and "bridge" in wanted else next(iter(wanted), None)
    # A published port must be exposed (the image's are merged back by Docker).
    if host.get("PortBindings"):
        config["ExposedPorts"] = {**(config.get("ExposedPorts") or {}), **{p: {} for p in host["PortBindings"]}}
    mac = config.get("MacAddress") or await chosen_mac(docker, cid)
    config.pop("MacAddress", None)
    if mac:
        old_mode = str((info.get("HostConfig") or {}).get("NetworkMode") or "default")
        on = "bridge" if old_mode == "default" else old_mode
        if not special and first == on:
            config["MacAddress"] = wanted[first]["MacAddress"] = mac  # the field engines before 25 read, too
    body = {**config, "HostConfig": host}
    if first and not special:
        body["NetworkingConfig"] = {"EndpointsConfig": {first: wanted[first]}}
    return now, body, wanted, first, [] if follows else await sharers(docker, cid), platform, leave


async def recreate(docker: aiodocker.Docker, info: dict, on_created: Callable[[str, str], None] | None = None, engine: str | None = None, before_start=None) -> Replaced:
    """Recreate the inspected container with the same settings. Raises RecreateError."""
    return await replace(docker, info, on_created=on_created, engine=engine, before_start=before_start)


# ---- running one, and picking up one that was cut off --------------------------------------------------
_tasks: set[asyncio.Task] = set()
_later_tasks: dict[str, asyncio.Task] = {}
_recovering: dict[str, asyncio.Lock] = {}
RETRY_S = (3, 10, 30, 60, 120, 300, 600)  # then every LATER_S, for as long as Pierside runs
LATER_S = 600


def start(engine: str, cid: str, work: Callable[[aiodocker.Docker], Awaitable[Replaced]]) -> asyncio.Task:
    """Run `work(docker)`, a replacement of this container, on a connection of its own to the engine.
    Await the task shielded: it goes on to the end whatever happens to the caller."""
    task = asyncio.ensure_future(_run(engine, cid, work))
    _tasks.add(task)

    def over(t: asyncio.Task) -> None:
        _tasks.discard(t)
        _ = t.cancelled() or t.exception()  # read even when nobody waits any more

    task.add_done_callback(over)
    return task


async def _run(engine: str, cid: str, work) -> Replaced:
    from app.services.engine_client import close_engine, open_engine  # late, like the other jobs

    hold = busy.replacing(engine, cid)
    try:
        hold.__enter__()
    except busy.Busy as e:
        raise RecreateError(str(e)) from None
    held = True
    docker = tunnel = None
    try:
        try:
            docker, tunnel = await open_engine(engine, f"recreate-{secrets.token_hex(4)}")
        except Exception as e:
            raise RecreateError(f"Couldn't connect to the engine ({_message(e)}). Nothing was changed.") from e
        if cid in _entries():
            hold.__exit__(None, None, None)
            held = False
            try:
                await recover(docker, engine)
            except Exception as e:
                raise RecreateError(f"An earlier replacement of this container was cut off, and Pierside can't put that right yet ({_message(e)}).") from e
            raise RecreateError("An earlier replacement of this container was cut off; Pierside put that right just now. Look at the container and try again.")
        return await work(docker)
    finally:
        if held:
            hold.__exit__(None, None, None)
        await asyncio.shield(_close(close_engine, docker, tunnel))
        _pick_up(engine, RETRY_S)


async def _close(close_engine, docker, tunnel) -> None:
    try:
        await close_engine(docker, tunnel)
    except Exception as e:
        log.debug("closing a recreate's connection: %s", e)


def _left(engine: str) -> list[dict]:
    """Replacements of this engine that nobody is working on, those that follow another one first."""
    return sorted((e for e in _entries().values() if e["engine"] == engine and not busy.is_replaced(engine, e.get("of") or e["id"])), key=lambda e: not e.get("of"))


def _unfinished(engine: str) -> bool:
    return bool(_left(engine) or volumexfer.left(engine) or volumexfer.broken_off(engine))


_waiting: set[str] = set()  # engines whose next try waits for its time (never cancelled while it works)


def _pick_up(engine: str, delays: tuple[int, ...]) -> None:
    """Finish or undo what was cut off on this engine (also a volume transfer's stopped containers and a volume left half replaced), in the background, trying again while it can't be reached."""
    if not _unfinished(engine) or _stopping:
        return
    running = _later_tasks.get(engine)
    if running and not running.done():
        if delays[0] or engine not in _waiting:
            return
        running.cancel()  # it waits; the engine is there now
    _later_tasks[engine] = asyncio.ensure_future(_recover_later(engine, delays))


async def _recover_later(engine: str, delays: tuple[int, ...]) -> None:
    from app.services.engine_client import close_engine, open_engine

    for delay in chain(delays, repeat(LATER_S)):
        _waiting.add(engine)
        try:
            await asyncio.sleep(delay)
        finally:
            _waiting.discard(engine)
        if not _unfinished(engine) or (engine != LOCAL_ID and engine not in engines.registry.engines):
            return
        docker = tunnel = None
        try:
            docker, tunnel = await open_engine(engine, f"recover-{secrets.token_hex(4)}")
            await recover(docker, engine)
            return
        except NeedsSignIn:
            _tell_signed_out(engine)
            return  # goes on once the user signs in (engine_ready)
        except Exception as e:
            log.info("can't finish a cut off recreate on %s yet: %s", engine, _message(e))
        finally:
            await asyncio.shield(_close(close_engine, docker, tunnel))


def _tell_signed_out(engine: str) -> None:
    from app.services.notifications import notifications

    names = [e["name"] for e in _left(engine) if not e.get("of")]
    stopped = list(volumexfer.left(engine).values())
    volumes = [e["volume"] for e in volumexfer.broken_off(engine)]
    what = "; ".join(x for x in (
        f"replacing {', '.join(names)} was cut off" if names else "",
        f"{', '.join(stopped)} {'was' if len(stopped) == 1 else 'were'} stopped for a volume transfer" if stopped else "",
        f"a restore or copy into {', '.join(volumes)} was cut off" if volumes else "",
    ) if x)
    if what:
        notifications.add(
            "job", "warning", "Sign in to finish this", f"{what[0].upper()}{what[1:]}, and Pierside is signed out of the engine. Sign in to it, and Pierside puts it right.",
            engine_id=engine, link={"route": ["containers"], "engineId": engine}, key=f"unfinished:{engine}",
        )


async def recover(docker: aiodocker.Docker, engine: str) -> None:
    """Finish or undo this engine's replacements that were cut off, and start what a volume transfer left
    stopped. Raises when it can't be reached."""
    async with _recovering.setdefault(engine, asyncio.Lock()):
        await _recover(docker, engine)
        await volumexfer.start_left(docker, engine)
        from app.services.notifications import notifications

        notifications.mark_key_read(f"unfinished:{engine}")


async def _recover(docker: aiodocker.Docker, engine: str) -> None:
    from app.services.forwards import forwards
    from app.services.notifications import notifications

    for entry in _left(engine):
        with busy.replacing(engine, entry["id"], entry["name"]):  # Busy: tried again later
            busy.extend(engine, entry["id"], {s["id"]: s["name"] for s in entry.get("sharers") or []})
            await _recover_one(docker, engine, entry, notifications, forwards)


async def _recover_one(docker: aiodocker.Docker, engine: str, entry: dict, notifications, forwards) -> None:
    name = entry["newName"]
    follow = lambda old, new: forwards.retarget(engine, old, new)  # noqa: E731
    try:
        up = await _ran(docker, entry["new"]) if entry["step"] == "replacing" and entry.get("new") else None
        if up:  # it was cut off before that was written down, or the user started it since
            _came_up(entry, up)
            _note(entry, step="finishing")
        if entry["step"] == "finishing" and await _inspect(docker, entry["new"]):
            follow(entry["id"], entry["new"])
            done = await _finish(docker, entry, follow)
            kept = f" The old container was kept, stopped, as {done.kept}." if done.kept and not entry.get("ended") else ""
            severity, text, link = "warning" if done.problems or entry.get("ended") else "success", f"Replacing {name} was cut off; the new container is there and Pierside finished the rest.{kept}{done.note()}", entry["new"]
            first = _entries().get(entry.get("of") or "")
            if first:  # done: the one it follows needn't recreate it again
                _note(first, sharers=[x for x in first["sharers"] if x["id"] != entry["id"]], made={first["id"]: first["new"], **(first.get("made") or {}), entry["id"]: entry["new"]})
        else:
            await _undo(docker, entry, resumed=True)
            _forget(entry)
            severity, text, link = "warning", f"Replacing {entry['name']} was cut off (Pierside ended or lost the engine). The old container was put back.", entry["id"]
    except (RecreateError, aiodocker.DockerError) as e:
        if not _refused(e):
            raise
        _forget(entry)
        severity, text, link = "error", f"Replacing {entry['name']} was cut off, and it couldn't be put right: {_message(e)}. Look for {entry['parked']}.", None
    if not entry.get("of"):
        notifications.add("job", severity, "Recreate was cut off", text, engine_id=engine, link={"route": ["containers", link] if link else ["containers"], "engineId": engine, "name": name})


_stopping = False


def startup() -> None:
    """After the engines are known: what the last run left half done."""
    global _stopping
    _stopping = False
    for engine in {e["engine"] for e in _entries().values()} | volumexfer.engines_left():
        if engine == LOCAL_ID or engine in engines.registry.engines:
            _pick_up(engine, (0, *RETRY_S))
        else:
            for e in [e for e in _entries().values() if e["engine"] == engine]:
                _forget(e)
            volumexfer.forget_engine(engine)


def engine_lost(engine: str) -> None:
    """A volume transfer couldn't start its containers again: tried later, as after a cut off replacement."""
    _pick_up(engine, RETRY_S)


def engine_ready(engine: str) -> None:
    """The engine was just connected (again): no need to wait for the next try."""
    _pick_up(engine, (0, *RETRY_S))


async def shutdown() -> None:
    global _stopping
    _stopping = True
    if _tasks:
        await asyncio.wait(list(_tasks), timeout=SHUTDOWN_S)
    left = [*_tasks, *(t for t in _later_tasks.values() if not t.done())]
    for t in left:
        t.cancel()  # its journal entry stays: the next start picks it up
    await asyncio.gather(*left, return_exceptions=True)
