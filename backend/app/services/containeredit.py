"""Edit a container (feature idea 7): its settings as a form, what an edit needs, and applying it.

`settings_of(info, image)` turns an inspect into the form the Edit dialog shows and sends back
(`wanted`, same shape). `plan(current, wanted)` says what changed and how it applies:
  live      restart policy, a memory / CPU limit set or changed, networks added or removed, the name
            (POST /containers/{id}/update, network connect / disconnect, rename): no restart;
  recreate  everything else (image, ports, volumes, environment, command, entrypoint, labels, network
            aliases, a limit taken away: Docker's update reads 0 as "unchanged"): the container is
            replaced through services/recreate.py, which puts the old one back if the new one fails.
The UI mirrors `plan` (ui/src/api/containerEdit.ts) for its summary; the backend's is the one applied.

Values that come from the image are marked `fromImage` (env, labels) or None (cmd, entrypoint = the
image's own); recreate.without_image_defaults leaves them out of the create, so after a change of
image the new image's apply. An image's env var or label can be given another value, not removed
(Docker merges the image's back).

The container keeps running the image it was made from, but a recreate takes the one its tag names now.
When those differ (`facts.imageTag` "moved" or "gone"), a recreate counts the image as changed, and the
dialog offers the name that keeps the image it has (`facts.keepImage`).

A volume row says what else its mount has (`options`: z, propagation, a subpath, a tmpfs size); an edited
row starts from its original entry, so those stay.

`generation(info)` (recreate.py) fingerprints what the dialog was filled from: an edit is refused (409) when the
container was changed meanwhile (another edit, docker update, a rename).
"""

import copy
import json
import re

import aiodocker

from app.services import hostenv
from app.services.recreate import KEEP_SUFFIX, SPECIAL_NETWORK_MODES, SWARM_TASK_LABEL, Replaced, anonymous_volumes, generation, own_entrypoint, replace, sharers, sourceless  # noqa: F401

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$")
NAME_RULE = "A name starts with a letter or digit and has at least 2 characters: letters, digits, _ . -"
COMPOSE_PROJECT = "com.docker.compose.project"
COMPOSE_SERVICE = "com.docker.compose.service"
COMPOSE_FILES = "com.docker.compose.project.config_files"
COMPOSE_DIR = "com.docker.compose.project.working_dir"
CHANGES_SHOWN = 50
# Runtime state (pid files, sockets) a start writes again: not worth keeping a container for.
CHANGES_IGNORED = ("/run", "/var/run")

LABELS = {
    "name": "name",
    "image": "image",
    "ports": "ports",
    "volumes": "volumes",
    "env": "environment",
    "restart": "restart policy",
    "memory": "memory limit",
    "cpus": "CPU limit",
    "cmd": "command",
    "entrypoint": "entrypoint",
    "networks": "networks",
    "labels": "labels",
}


class EditError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


PORT_RANGE = re.compile(r"(\d{1,5})-(\d{1,5})")
PROPAGATION = {"private", "rprivate", "shared", "rshared", "slave", "rslave"}


# ---- the form ---------------------------------------------------------------------------------------
def _port_key(p: str) -> str:
    p = str(p).strip()
    return p if "/" in p else f"{p}/tcp"


def _ports(info: dict) -> list[dict]:
    host = info.get("HostConfig") or {}
    actual = (info.get("NetworkSettings") or {}).get("Ports") or {}
    out = []
    for port, binds in sorted((host.get("PortBindings") or {}).items(), key=lambda kv: _sort_port(kv[0])):
        for b in binds or [{}]:
            hp = (b or {}).get("HostPort") or ""
            now = next((a.get("HostPort") for a in actual.get(port) or [] if a.get("HostPort")), None) if not hp else None
            out.append({"container": port, "host": hp, "hostIp": (b or {}).get("HostIp") or "", "actual": now})
    return out


def _sort_port(p: str) -> tuple:
    n, _, proto = p.partition("/")
    return (int(n) if n.isdigit() else 0, proto)


def _mount_options(m: dict) -> str:
    """What a --mount entry has besides the columns, in words for the row."""
    b, v, t = m.get("BindOptions") or {}, m.get("VolumeOptions") or {}, m.get("TmpfsOptions") or {}
    out = [b.get("Propagation")]
    out += [text for key, text in (("NonRecursive", "not recursive"), ("ReadOnlyNonRecursive", "read-only not recursive"), ("ReadOnlyForceRecursive", "read-only recursive")) if b.get(key)]
    out += ["nocopy" if v.get("NoCopy") else None, f"subpath {v['Subpath']}" if v.get("Subpath") else None]
    out += [f"driver {v['DriverConfig'].get('Name') or 'local'}" if v.get("DriverConfig") else None]
    out += [f"size {t['SizeBytes'] / 1024 / 1024:g} MB" if t.get("SizeBytes") else None, f"mode {t['Mode']:o}" if t.get("Mode") else None]
    out += [m["Consistency"] if m.get("Consistency") not in (None, "", "default") else None]
    return ", ".join(o for o in out if o)


def _volumes(info: dict) -> list[dict]:
    host = info.get("HostConfig") or {}
    out = []
    for i, b in enumerate(host.get("Binds") or []):
        parts = b.split(":")
        if len(parts) < 2:
            continue
        src, dst, opts = parts[0], parts[1], parts[2].split(",") if len(parts) > 2 else []
        out.append({"ref": f"b{i}", "kind": "bind" if src.startswith("/") else "volume", "source": src, "target": dst, "readOnly": "ro" in opts, "options": ", ".join(o for o in opts if o not in ("ro", "rw", ""))})
    for i, m in enumerate(host.get("Mounts") or []):
        if sourceless(m):
            continue  # an anonymous volume: listed below with its name
        kind = m.get("Type") or "volume"
        out.append({"ref": f"m{i}", "kind": kind, "source": m.get("Source") or "", "target": m.get("Target") or "", "readOnly": bool(m.get("ReadOnly")), "options": _mount_options(m)})
    for i, m in enumerate(anonymous_volumes(info)):
        out.append({"ref": f"a{i}", "kind": "anonymous", "source": m["Source"], "target": m["Target"], "readOnly": m["ReadOnly"], "options": ""})
    return out


def _cpus(host: dict) -> tuple[float, str]:
    if host.get("NanoCpus"):
        return host["NanoCpus"] / 1e9, "nano"
    if host.get("CpuQuota") and host.get("CpuQuota") > 0:
        return round(host["CpuQuota"] / (host.get("CpuPeriod") or 100000), 3), "quota"
    return 0, "none"


def _networks(info: dict) -> list[dict]:
    cid = info.get("Id", "")
    nets = (info.get("NetworkSettings") or {}).get("Networks") or {}
    return [{"name": n, "aliases": [a for a in s.get("Aliases") or [] if a != cid[:12]]} for n, s in nets.items()]


def _image_value(value, image_value):
    """None when the container's value is the image's own."""
    return None if value == image_value else value


def settings_of(info: dict, image: dict | None, tag: dict | None = None) -> dict:
    """The Edit form, filled from the container's inspect and its image's (None when the image is gone).
    `tag` = tag_facts()."""
    config, host = info.get("Config") or {}, info.get("HostConfig") or {}
    img = (image or {}).get("Config") or {}
    image_env = set(img.get("Env") or [])
    image_labels = img.get("Labels") or {}
    env = []
    for e in config.get("Env") or []:
        k, _, v = e.partition("=")
        env.append({"key": k, "value": v, "fromImage": e in image_env})
    labels = [{"key": k, "value": v, "fromImage": image_labels.get(k) == v} for k, v in sorted((config.get("Labels") or {}).items())]
    entrypoint = config.get("Entrypoint") or None
    if image and not own_entrypoint(config, img):  # [] = none, though the image has one (--entrypoint "")
        entrypoint = _image_value(entrypoint or [], img.get("Entrypoint") or [])
    if entrypoint is None:
        cmd = _image_value(config.get("Cmd"), img.get("Cmd")) if image else config.get("Cmd")
    else:
        cmd = config.get("Cmd") or None  # with an entrypoint of its own, no command means none
    rp = host.get("RestartPolicy") or {}
    cpus, cpu_source = _cpus(host)
    mode = host.get("NetworkMode") or "default"
    labels_all = config.get("Labels") or {}
    state = info.get("State") or {}
    name = (info.get("Name") or "").lstrip("/")
    return {
        "name": name,
        "image": config.get("Image") or "",
        "ports": _ports(info),
        "volumes": _volumes(info),
        "env": env,
        "restart": {"name": rp.get("Name") or "no", "maxRetries": rp.get("MaximumRetryCount") or 0},
        "memory": host.get("Memory") or 0,
        "cpus": cpus,
        "cmd": cmd,
        "entrypoint": entrypoint,
        "networks": _networks(info),
        "labels": labels,
        # Read-only facts for the dialog.
        "facts": {
            "id": info.get("Id"),
            "imageId": info.get("Image"),
            **(tag or {"imageTag": "same", "keepImage": None}),
            "imageCmd": img.get("Cmd"),
            "imageEntrypoint": img.get("Entrypoint"),
            "exposed": sorted((img.get("ExposedPorts") or {}).keys(), key=_sort_port),
            "cpuSource": cpu_source,
            "networkMode": mode,
            "networksEditable": not mode.startswith(SPECIAL_NETWORK_MODES),
            "autoRemove": bool(host.get("AutoRemove")),
            "running": bool(state.get("Running")),
            "paused": bool(state.get("Paused")),
            "compose": {
                "project": labels_all.get(COMPOSE_PROJECT),
                "service": labels_all.get(COMPOSE_SERVICE),
                "configFiles": labels_all.get(COMPOSE_FILES),
                "workingDir": labels_all.get(COMPOSE_DIR),
            } if labels_all.get(COMPOSE_PROJECT) else None,
            "refusal": refusal(info),
        },
    }


def refusal(info: dict) -> str | None:
    """Why this container can't be edited or renamed here, or None. Compose containers can (with a warning)."""
    labels = (info.get("Config") or {}).get("Labels") or {}
    name = (info.get("Name") or "").lstrip("/")
    if hostenv.is_protected(labels, name) or name.startswith("k8s_"):
        return "Pierside doesn't change its own, extensions' or Kubernetes' containers."
    if labels.get(SWARM_TASK_LABEL):
        return "Swarm manages this container; change its service instead."
    return None


# ---- what changed ------------------------------------------------------------------------------------
def _norm(field: str, value):
    """A field's value in a form that compares equal when the result is the same."""
    if field == "ports":
        return sorted((_port_key(p.get("container", "")), (p.get("hostIp") or "").strip(), str(p.get("host") or "").strip()) for p in value or [] if str(p.get("container", "")).strip())
    if field == "volumes":
        return sorted((v.get("source", "").strip(), v.get("target", "").strip(), bool(v.get("readOnly"))) for v in value or [] if v.get("target", "").strip())
    if field in ("env", "labels"):
        return sorted((e["key"].strip(), e.get("value") or "") for e in value or [] if e.get("key", "").strip())
    if field == "restart":
        v = value or {}
        name = v.get("name") or "no"
        return (name, int(v.get("maxRetries") or 0) if name == "on-failure" else 0)
    if field == "networks":
        return sorted((n["name"], tuple(sorted(n.get("aliases") or []))) for n in value or [])
    if field in ("cmd", "entrypoint"):
        return list(value) if value is not None else None
    if field == "memory":
        return int(value or 0)
    if field == "cpus":
        return round(float(value or 0), 3)
    return (value or "").strip() if isinstance(value, str) else value


def changed(current: dict, wanted: dict) -> list[str]:
    return [f for f in LABELS if f in wanted and _norm(f, current.get(f)) != _norm(f, wanted.get(f))]


def plan(current: dict, wanted: dict, newer_image: bool = False) -> dict:
    """{changed, live, recreate, mode: none | live | recreate}: what an edit changes and how. `newer_image`:
    the image was asked for by the name it has; when that means another one by now, it is a change."""
    facts = current.get("facts") or {}
    fields = changed(current, wanted)
    live, again = [], []
    for f in fields:
        if f in ("name", "restart"):
            live.append(f)
        elif f == "memory":
            (live if int(wanted.get("memory") or 0) > 0 else again).append(f)
        elif f == "cpus":
            (live if float(wanted.get("cpus") or 0) > 0 and facts.get("cpuSource") != "quota" else again).append(f)
        elif f == "networks":
            have = dict(_norm("networks", current.get("networks")))
            want = dict(_norm("networks", wanted.get("networks")))
            kept_same = all(have[n] == want[n] for n in have.keys() & want.keys())
            (live if kept_same and facts.get("networksEditable", True) else again).append(f)
        else:
            again.append(f)
    if (again or newer_image) and "image" not in fields and facts.get("imageTag", "same") != "same":
        fields.insert(1 if "name" in fields else 0, "image")  # a recreate takes what the tag names now
        again.insert(0, "image")
    return {"changed": fields, "live": live, "recreate": again, "mode": "recreate" if again else "live" if live else "none"}


def check_wanted(wanted: dict) -> None:
    """Refuses (400) a form Docker would refuse in a less helpful way."""
    name = (wanted.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise EditError(400, NAME_RULE)
    if not (wanted.get("image") or "").strip():
        raise EditError(400, "The image can't be empty.")
    for p in wanted.get("ports") or []:
        c = str(p.get("container", "")).strip()
        if not c:
            if str(p.get("host") or "").strip():
                raise EditError(400, f"Give a container port for host port {str(p['host']).strip()}.")
            continue
        n, _, proto = c.partition("/")
        if not n.isdigit() or proto not in ("", "tcp", "udp", "sctp"):
            raise EditError(400, f"Container port {c!r}: a number, optionally with /tcp, /udp or /sctp.")
        h = str(p.get("host") or "").strip()
        span = PORT_RANGE.fullmatch(h)  # -p 8000-8010:80: Docker takes a free one of them
        if h and not (0 < int(span[1]) < int(span[2]) <= 65535 if span else h.isdecimal() and int(h) <= 65535):
            raise EditError(400, f"Host port {h!r}: a number up to 65535 (0 or empty for a random one), or a range like 8000-8010.")
    for v in wanted.get("volumes") or []:
        t = (v.get("target") or "").strip()
        if not t and ((v.get("source") or "").strip() or v.get("ref")):  # left out silently, the container would run without it
            raise EditError(400, f"Give a container path for {(v.get('source') or '').strip() or 'the volume'}.")
        if t and not t.startswith("/"):
            raise EditError(400, f"Container path {t!r} must start with /.")
        if t and not (v.get("source") or "").strip() and v.get("kind") not in ("tmpfs", "anonymous"):
            raise EditError(400, f"Give a host path or volume name for {t}.")
    for e in wanted.get("env") or []:
        if "=" in (e.get("key") or ""):
            raise EditError(400, f"Variable name {e['key']!r} can't contain '='.")
    for what, rows in (("variable", wanted.get("env")), ("label", wanted.get("labels"))):
        if any(not (e.get("key") or "").strip() and e.get("value") for e in rows or []):
            raise EditError(400, f"A {what} has a value but no name.")
    if wanted.get("entrypoint") == [] and not wanted.get("cmd"):
        raise EditError(400, "Without an entrypoint the container needs a command.")
    if int(wanted.get("memory") or 0) < 0 or float(wanted.get("cpus") or 0) < 0:
        raise EditError(400, "Limits can't be negative.")
    if 0 < int(wanted.get("memory") or 0) < 6 * 1024 * 1024:
        raise EditError(400, "Docker needs a memory limit of at least 6 MB.")
    rp = (wanted.get("restart") or {}).get("name") or "no"
    if rp not in ("no", "always", "unless-stopped", "on-failure"):
        raise EditError(400, f"Unknown restart policy {rp!r}.")


# ---- building the new container ----------------------------------------------------------------------
def swap_for(old_memory: int, old_swap: int, memory: int) -> int:
    """MemorySwap that goes with a new memory limit: unlimited stays unlimited, a swap the user set is
    kept while it still fits, otherwise Docker's default (twice the memory)."""
    if memory <= 0:
        return 0
    if old_swap == -1:
        return -1
    if old_swap > 0 and old_swap != 2 * old_memory and old_swap >= memory:
        return old_swap
    return 2 * memory


def _binds_entry(v: dict, host_path) -> str:
    src = (v.get("source") or "").strip()
    src = host_path(src) if src.startswith(("/", "~", ".")) or re.match(r"^[A-Za-z]:[\\/]", src) or src.startswith("\\\\") else src
    return f"{src}:{v['target'].strip()}{':ro' if v.get('readOnly') else ''}"


def _edited_mount(v: dict, bind: str | None, mount: dict | None, host_path) -> tuple[str | None, dict | None]:
    """An edited row as its Binds entry or its Mounts entry: what the row had, with the changed source,
    path and read-only. Options that only fit the other kind (a volume, a host folder) go."""
    plain = _binds_entry(v, host_path)
    src, target, read_only = plain.split(":")[0], v["target"].strip(), bool(v.get("readOnly"))
    is_bind = src.startswith("/")
    if bind is not None:
        opts = [o for o in (bind.split(":", 2) + [""])[2].split(",") if o not in ("ro", "rw", "")]
        opts = [o for o in opts if (o != "nocopy" if is_bind else o not in PROPAGATION)]
        opts = (["ro"] if read_only else []) + opts
        return f"{src}:{target}{':' + ','.join(opts) if opts else ''}", None
    assert mount is not None
    kind = mount.get("Type") or "volume"
    if kind in ("bind", "volume") and (kind == "bind") != is_bind:
        return plain, None
    out = {**copy.deepcopy(mount), "Target": target, "ReadOnly": read_only}
    if kind != "tmpfs":
        out["Source"] = src if kind in ("bind", "volume") else (v.get("source") or "").strip()
    if not read_only and out.get("BindOptions"):
        out["BindOptions"] = {k: x for k, x in out["BindOptions"].items() if not k.startswith("ReadOnly")}
    return None, out


def build(info: dict, image: dict | None, current: dict, wanted: dict, host_path=lambda p: p) -> dict:
    """The arguments for recreate.replace: config, host, name, networks, drop_anonymous."""
    config = copy.deepcopy(info.get("Config") or {})
    host = copy.deepcopy(info.get("HostConfig") or {})
    host_before = info.get("HostConfig") or {}
    img = (image or {}).get("Config") or {}
    fields = set(changed(current, wanted))
    config["Image"] = wanted["image"].strip()
    if "env" in fields:
        config["Env"] = [f"{e['key'].strip()}={e.get('value') or ''}" for e in wanted.get("env") or [] if e.get("key", "").strip()]
    if "labels" in fields:
        config["Labels"] = {e["key"].strip(): e.get("value") or "" for e in wanted.get("labels") or [] if e.get("key", "").strip()}
    if fields & {"cmd", "entrypoint"}:
        ep, cmd = wanted.get("entrypoint"), wanted.get("cmd")
        config["Entrypoint"] = list(ep) if ep is not None else img.get("Entrypoint")
        if cmd is not None:
            config["Cmd"] = list(cmd)
        else:
            # The image's command; with an entrypoint of its own, none (as `docker run --entrypoint`).
            config["Cmd"] = img.get("Cmd") if ep is None else None
    if "ports" in fields:
        bindings: dict[str, list[dict]] = {}
        for p in wanted.get("ports") or []:
            c = str(p.get("container", "")).strip()
            if c:
                bindings.setdefault(_port_key(c), []).append({"HostIp": (p.get("hostIp") or "").strip(), "HostPort": str(p.get("host") or "").strip()})
        host["PortBindings"] = bindings
        # Publishing a port exposes it too (recreate.replace, `docker run -p`): one no longer published
        # stops being exposed, unless the image exposes it itself. (A port also given with --expose
        # can't be told apart in an inspect; it goes too.)
        dropped = set((host_before.get("PortBindings") or {}).keys()) - bindings.keys() - set((img.get("ExposedPorts") or {}).keys())
        if dropped and config.get("ExposedPorts"):
            config["ExposedPorts"] = {p: v for p, v in config["ExposedPorts"].items() if p not in dropped}
    drop_anonymous: set[str] = set()
    if "volumes" in fields:
        originals = {v["ref"]: v for v in current.get("volumes") or []}
        old_binds = (info.get("HostConfig") or {}).get("Binds") or []
        old_mounts = (info.get("HostConfig") or {}).get("Mounts") or []
        binds, mounts, kept_refs = [], [], set()
        for v in wanted.get("volumes") or []:
            if not (v.get("target") or "").strip():
                continue
            ref = v.get("ref")
            o = originals.get(ref) if ref else None
            same = o is not None and _norm("volumes", [o]) == _norm("volumes", [v])
            if same:
                kept_refs.add(ref)
                if ref.startswith("b"):
                    binds.append(old_binds[int(ref[1:])])
                elif ref.startswith("m"):
                    mounts.append(old_mounts[int(ref[1:])])
                continue  # an anonymous one: recreate.replace carries it over
            if o is not None and ref[0] in "bm":
                i = int(ref[1:])
                b, m = _edited_mount(v, old_binds[i] if ref[0] == "b" else None, old_mounts[i] if ref[0] == "m" else None, host_path)
                binds += [b] if b else []
                mounts += [m] if m else []
            elif v.get("kind") == "tmpfs":
                mounts.append({"Type": "tmpfs", "Target": v["target"].strip(), "ReadOnly": bool(v.get("readOnly"))})
            else:
                binds.append(_binds_entry(v, host_path))
        drop_anonymous = {o["target"] for r, o in originals.items() if r.startswith("a") and r not in kept_refs}
        host["Binds"] = binds or None
        host["Mounts"] = mounts or None
    if "restart" in fields:
        r = wanted.get("restart") or {}
        name = r.get("name") or "no"
        host["RestartPolicy"] = {"Name": name, "MaximumRetryCount": int(r.get("maxRetries") or 0) if name == "on-failure" else 0}
    if "memory" in fields:
        memory = int(wanted.get("memory") or 0)
        host["MemorySwap"] = swap_for(host.get("Memory") or 0, host.get("MemorySwap") or 0, memory)
        host["Memory"] = memory
    if "cpus" in fields:
        host["NanoCpus"] = int(round(float(wanted.get("cpus") or 0) * 1e9))
        host["CpuQuota"], host["CpuPeriod"] = 0, 0
    networks = None
    if "networks" in fields:
        networks = {n["name"]: [a.strip() for a in n.get("aliases") or [] if a.strip()] for n in wanted.get("networks") or [] if n.get("name", "").strip()}
    return {"config": config, "host": host, "name": wanted["name"].strip(), "networks": networks, "drop_anonymous": drop_anonymous}


def live_update(current: dict, wanted: dict, info: dict) -> dict:
    """The body of POST /containers/{id}/update for the live fields that changed."""
    fields = set(plan(current, wanted)["live"])
    host = info.get("HostConfig") or {}
    body: dict = {}
    if "restart" in fields:
        r = wanted.get("restart") or {}
        name = r.get("name") or "no"
        body["RestartPolicy"] = {"Name": name, "MaximumRetryCount": int(r.get("maxRetries") or 0) if name == "on-failure" else 0}
    if "memory" in fields:
        memory = int(wanted["memory"])
        body["Memory"] = memory
        body["MemorySwap"] = swap_for(host.get("Memory") or 0, host.get("MemorySwap") or 0, memory)
    if "cpus" in fields:
        body["NanoCpus"] = int(round(float(wanted["cpus"]) * 1e9))
    return body


# ---- the writable layer ------------------------------------------------------------------------------
KINDS = {0: "modified", 1: "added", 2: "deleted"}


def layer_changes(info: dict, found: list[dict] | None) -> dict:
    """Docker's diff as the dialog lists it: without paths under the container's mounts (their data is
    kept), runtime state, and folders listed only because something inside changed."""
    mounts = [m.get("Destination") for m in info.get("Mounts") or []] + list(((info.get("HostConfig") or {}).get("Tmpfs") or {}).keys())
    skip = [p.rstrip("/") for p in [*mounts, *CHANGES_IGNORED] if p]

    def under(path: str) -> bool:
        return any(path == s or path.startswith(s + "/") for s in skip)

    items = [(c["Path"], KINDS.get(c.get("Kind"), "modified")) for c in found or [] if not under(c["Path"])]
    paths = {p for p, _ in items}
    out = [{"path": p, "kind": k} for p, k in sorted(items) if not (k == "modified" and any(q.startswith(p.rstrip("/") + "/") for q in paths))]
    return {"count": len(out), "paths": out[:CHANGES_SHOWN]}


# ---- applying ----------------------------------------------------------------------------------------
async def _post(docker: aiodocker.Docker, path: str, data: dict | None = None, **params):
    kwargs: dict = {"method": "POST", "params": params or None}
    if data is not None:
        kwargs["data"] = json.dumps(data)
        kwargs["headers"] = {"Content-Type": "application/json"}
    return await docker._query_json(path, **kwargs)


def message(e: Exception) -> str:
    if isinstance(e, aiodocker.DockerError):
        return (e.message.get("message") if isinstance(e.message, dict) else e.message) or str(e)
    return str(e) or type(e).__name__


async def image_of(docker: aiodocker.Docker, ref: str | None) -> dict | None:
    if not ref:
        return None
    try:
        return await docker._query_json(f"images/{ref}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            return None
        raise


async def tag_facts(docker: aiodocker.Docker, info: dict, image: dict | None) -> dict:
    """{imageTag: same | moved | gone, keepImage}: whether the name the container was made from still means
    the image it runs, and a name for that image (None when the engine doesn't have it any more)."""
    ref = (info.get("Config") or {}).get("Image") or ""
    now = await image_of(docker, ref)
    if now and now.get("Id") == info.get("Image"):
        return {"imageTag": "same", "keepImage": None}
    names = [r for r in (*((image or {}).get("RepoTags") or []), *((image or {}).get("RepoDigests") or [])) if not r.startswith("<none>")]
    return {"imageTag": "moved" if now else "gone", "keepImage": (names[0] if names else image.get("Id")) if image else None}


async def load(docker: aiodocker.Docker, cid: str) -> tuple[dict, dict | None, dict]:
    """(inspect, image inspect, form) of a container; EditError 404 when it's gone."""
    try:
        info = await docker._query_json(f"containers/{cid}/json")
    except aiodocker.DockerError as e:
        if e.status == 404:
            raise EditError(404, "No such container") from e
        raise
    image = await image_of(docker, info.get("Image"))
    return info, image, settings_of(info, image, await tag_facts(docker, info, image))


async def rename(docker: aiodocker.Docker, cid: str, name: str) -> str:
    """Rename a container; returns the name. EditError for a bad, taken or refused name."""
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise EditError(400, NAME_RULE)
    info, _, _ = await load(docker, cid)
    why = refusal(info)
    if why:
        raise EditError(409, why)
    if info["Name"].lstrip("/") == name:
        return name
    try:
        await _post(docker, f"containers/{info['Id']}/rename", name=name)
    except aiodocker.DockerError as e:
        if e.status == 409:
            raise EditError(409, f'A container named "{name}" already exists.') from e
        raise EditError(e.status, message(e)) from e
    return name


async def apply_live(docker: aiodocker.Docker, info: dict, current: dict, wanted: dict) -> list[str]:
    """Apply the live changes; returns what was done. EditError when a step fails (says what was done before)."""
    done: list[str] = []
    cid = info["Id"]
    p = plan(current, wanted)
    try:
        body = live_update(current, wanted, info)
        if body:
            await _post(docker, f"containers/{cid}/update", body)
            done += [LABELS[f] for f in p["live"] if f in ("restart", "memory", "cpus")]
        if "networks" in p["live"]:
            have = {n["name"] for n in current.get("networks") or []}
            want = {n["name"]: n for n in wanted.get("networks") or [] if n.get("name", "").strip()}
            for n in sorted(want.keys() - have):
                aliases = [a.strip() for a in want[n].get("aliases") or [] if a.strip()]
                await _post(docker, f"networks/{n}/connect", {"Container": cid, "EndpointConfig": {"Aliases": aliases}})
                done.append(f"connected to {n}")
            for n in sorted(have - want.keys()):
                await _post(docker, f"networks/{n}/disconnect", {"Container": cid})
                done.append(f"disconnected from {n}")
        if "name" in p["live"]:
            new = wanted["name"].strip()
            try:
                await _post(docker, f"containers/{cid}/rename", name=new)
            except aiodocker.DockerError as e:
                if e.status == 409:
                    raise EditError(409, f'A container named "{new}" already exists.') from e
                raise
            done.append("name")
    except EditError as e:
        raise EditError(e.status, f"{e}{_done_note(done)}") from e
    except aiodocker.DockerError as e:
        raise EditError(e.status if e.status >= 400 else 500, f"{message(e)}{_done_note(done)}") from e
    return done


def _done_note(done: list[str]) -> str:
    return f" (already changed: {', '.join(done)})" if done else ""


async def apply_recreate(docker: aiodocker.Docker, info: dict, image: dict | None, current: dict, wanted: dict, keep_old: bool, host_path=lambda p: p, on_phase=None, on_created=None, engine: str | None = None, before_start=None) -> Replaced:
    """Replace the container with one built from the edited form (services/recreate.replace)."""
    if (info.get("State") or {}).get("Paused"):
        raise EditError(409, "The container is paused. Resume it first: this change recreates it.")
    args = build(info, image, current, wanted, host_path)
    keep = f"{info['Name'].lstrip('/')}{KEEP_SUFFIX}" if keep_old else None
    return await replace(docker, info, keep_old=keep, on_phase=on_phase, on_created=on_created, engine=engine, before_start=before_start, **args)
