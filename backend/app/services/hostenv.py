"""Two facts the rest of the backend used to assume: where Pierside runs, and what the local engine is.

  * Where Pierside runs (`PIERSIDE_HOST`, set by whoever starts the backend): `rancher-extension`
    (docker-compose.yaml; also the default, so an older compose file means the same) or `app` (Pierside's
    own desktop app, later). It decides how the user updates Pierside, which page origins may call the
    TCP port, and how messages name the place where Pierside is ("Pierside (Rancher Desktop)").
  * What the local engine is: read from its `GET /info` at startup (`detect_local_engine`). `rancher`,
    `docker-desktop`, `wsl` (someone's own Docker Engine in a WSL2 distro) or `other`. It decides the
    local engine's name, where Windows drives are inside the engine, and whose extensions the protected
    containers belong to.

The two are separate on purpose: the app may run on Rancher Desktop's engine, and an extension may run
in Docker Desktop. Until detection answers, the engine is the one the host implies (Rancher for the
extension), so nothing changes on Rancher while the engine is slow.

Lists of what is never shared or deleted stay the union of every known host (denying more is the safe
direction); they live here so there is one place to extend.
"""

import asyncio
import logging
import os
import re

import aiodocker

log = logging.getLogger("pierside.hostenv")

# ---- where Pierside runs ---------------------------------------------------------------------------

HOSTS = ("rancher-extension", "app")
_DEFAULT_HOST = "rancher-extension"


def _read_host() -> str:
    value = (os.environ.get("PIERSIDE_HOST") or "").strip() or _DEFAULT_HOST
    if value not in HOSTS:
        log.warning("unknown PIERSIDE_HOST %r, using %s", value, _DEFAULT_HOST)
        return _DEFAULT_HOST
    return value


HOST = _read_host()

# The extension's compose file is the same for Rancher Desktop and Docker Desktop (PIERSIDE_HOST =
# rancher-extension in both); which one runs it shows in the engine it runs on: an extension on Docker
# Desktop's engine is Docker Desktop's (current_host, once the engine is detected).
DOCKER_DESKTOP_EXTENSION = "docker-desktop-extension"


def current_host() -> str:
    if HOST == "rancher-extension" and _engine == "docker-desktop":
        return DOCKER_DESKTOP_EXTENSION
    return HOST

# How messages name things, per host. Rancher's wording is the text Pierside always had.
_PHRASES = {
    "rancher-extension": {
        "hostName": "Rancher Desktop",
        "pierside": "Pierside (Rancher Desktop)",  # where the user answers, e.g. "... in Pierside (Rancher Desktop)"
        "piersideAccess": "Pierside (Rancher Desktop, AI access)",
        "openFrom": "Pierside in Rancher Desktop",  # "Open the window again from ..."
        "hostWindow": "Rancher Desktop's window",  # "Compose there runs through ..."
    },
    DOCKER_DESKTOP_EXTENSION: {
        "hostName": "Docker Desktop",
        "pierside": "Pierside (Docker Desktop)",
        "piersideAccess": "Pierside (Docker Desktop, AI access)",
        "openFrom": "Pierside in Docker Desktop",
        "hostWindow": "Docker Desktop's window",
    },
    "app": {
        "hostName": "the Pierside app",
        "pierside": "Pierside",
        "piersideAccess": "Pierside (AI access)",
        "openFrom": "the Pierside app",
        "hostWindow": "the Pierside app",
    },
}


def phrase(key: str) -> str:
    return _PHRASES[current_host()][key]


def host_name() -> str:
    return phrase("hostName")


def update_commands(repo: str, tag: str, latest: str, versioned: bool) -> list[str]:
    """What the user runs to update. `versioned`: installed by version tag (else a moving tag like latest)."""
    host = current_host()
    if host == "app":
        return []  # the app updates itself and the backend image with it
    if host == DOCKER_DESKTOP_EXTENSION:
        # Docker Desktop updates an installed extension in place, keeping its data.
        if versioned:
            return [f"docker extension update {repo}:{latest}"]
        return [f"docker pull {repo}:{tag}", f"docker extension update {repo}:{tag}"]
    if versioned:
        # Installed by version: the new tag has never been on this machine, so install pulls it.
        return [f"rdctl extension uninstall {repo}:{tag}", f"rdctl extension install {repo}:{latest}"]
    # A moving tag (latest): Rancher reuses the local image and never pulls, so pull first.
    return [f"docker pull {repo}:{tag}", f"rdctl extension uninstall {repo}:{tag}", f"rdctl extension install {repo}:{tag}"]


# Pages of these origins may call the TCP port (downloads, uploads, WebSockets); every request still
# needs the token (security.py). The Rancher extension frame is always allowed: a page's origin says
# nothing about who started the backend, and refusing it would only break a mixed setup.
ORIGIN_PREFIXES = ("x-rd-extension://",)
# Docker Desktop loads an extension's UI from files (%APPDATA%\Docker\extensions\…), so its page's
# origin is "file://" (verified). Any local HTML file has that origin too, so it is allowed only where
# Docker Desktop runs this backend; the token is needed either way.
FILE_ORIGIN = "file://"


def origin_allowed(origin: str) -> bool:
    if origin == FILE_ORIGIN:
        return current_host() == DOCKER_DESKTOP_EXTENSION
    return origin.startswith(ORIGIN_PREFIXES)


def origin_regex() -> str:
    """For CORSMiddleware's allow_origin_regex (which only lets a page read answers; security.py decides)."""
    return "|".join([*(re.escape(p) + ".*" for p in ORIGIN_PREFIXES), re.escape(FILE_ORIGIN)])


# ---- what the local engine is ------------------------------------------------------------------------

# The daemon label of Pierside's own engine (app/engine/pierside-engine.sh, dockerd_flags).
OWN_ENGINE_LABEL = "com.pierside.engine"

ENGINES = ("rancher", "docker-desktop", "pierside", "wsl", "other")
_engine: str = "rancher" if HOST == "rancher-extension" else "other"
_detected = False


def classify_engine(info: dict) -> str | None:
    """`GET /info` -> engine kind, or None when it says nothing either way."""
    os_name = str(info.get("OperatingSystem") or "").lower()
    name = str(info.get("Name") or "").lower()
    if "docker desktop" in os_name or name == "docker-desktop":
        return "docker-desktop"
    # Windows: "Rancher Desktop WSL Distribution" (verified); macOS/Linux: Lima VM "lima-rancher-desktop".
    if "rancher desktop" in os_name or "rancher-desktop" in name:
        return "rancher"
    # Pierside's own engine (the app's WSL2 distro, pierside-engine.sh dockerd_flags): a daemon label of its own.
    if any(str(label).startswith(f"{OWN_ENGINE_LABEL}=") for label in info.get("Labels") or []):
        return "pierside"
    # Docker Engine installed in a WSL2 distro (Rancher's and Docker Desktop's run on WSL2 too, so they
    # are told apart above): "6.6.87.2-microsoft-standard-WSL2" (verified).
    if "microsoft-standard-wsl2" in str(info.get("KernelVersion") or "").lower():
        return "wsl"
    return None


def is_podman(version: dict) -> bool:
    """`GET /version` of Podman's Docker-compatible API: a component "Podman Engine" (verified on 6.2.1;
    its `/info` names nothing Podman-specific). Pierside supports moby only, so Podman is refused with a
    message instead of half working."""
    return any("podman" in str((c or {}).get("Name") or "").lower() for c in version.get("Components") or [])


_ARCHS = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm", "armv6l": "arm", "i686": "386", "i386": "386"}
_local_arch: str | None = None


def arch_name(info: dict) -> str:
    """The architecture in `GET /info` (as uname says it) by the name images use."""
    said = str(info.get("Architecture") or "").lower()
    return _ARCHS.get(said) or re.sub(r"[^a-z0-9]", "", said) or "unknown"


def local_arch() -> str | None:
    """The local engine's architecture; None as long as it hasn't answered."""
    return _local_arch


def set_local_arch(arch: str) -> None:
    global _local_arch
    _local_arch = arch


def set_local_engine(info: dict) -> str:
    global _engine, _detected
    set_local_arch(arch_name(info))
    kind = classify_engine(info)
    if kind is None:
        # An engine that doesn't name itself. Under the extension that is still Rancher's (Docker
        # Desktop's engine always names itself); for the app it is someone's own dockerd.
        kind = "rancher" if HOST == "rancher-extension" else "other"
    _engine, _detected = kind, True
    return kind


def local_engine() -> str:
    return _engine


async def detect_local_engine(url: str = "unix:///var/run/docker.sock", timeout: float = 10.0) -> None:
    """Once at startup; failures keep the host's default (logged)."""
    if _detected:
        return
    docker = aiodocker.Docker(url=url)
    try:
        info = await asyncio.wait_for(docker.system.info(), timeout)
        log.info("local engine: %s (%s)", set_local_engine(info), info.get("OperatingSystem"))
    except Exception as e:  # engine down or slow: the default stands
        log.info("local engine not detected (%s); assuming %s", e or type(e).__name__, _engine)
    finally:
        await docker.close()


_LOCAL_NAMES = {"rancher": "Local (Rancher Desktop)", "docker-desktop": "Local (Docker Desktop)", "wsl": "Local (Docker in WSL)", "pierside": "Local (Pierside's engine)", "other": "Local engine"}


def local_engine_name() -> str:
    return _LOCAL_NAMES[_engine]


_LABELS = {"rancher": "Rancher Desktop", "docker-desktop": "Docker Desktop"}


def engine_label() -> str | None:
    """The desktop program behind the local engine ("Rancher Desktop"), None for a plain dockerd."""
    return _LABELS.get(_engine)


def extension_host() -> str:
    """Whose extensions run on the local engine: "other Rancher Desktop extensions"."""
    return engine_label() or "Docker"


_WIN_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def engine_path(p: str) -> str:
    r"""A Windows path as the local engine sees it; anything else unchanged.

    Rancher (WSL), Docker Engine in a WSL distro and Pierside's own engine expose Windows drives at /mnt/<drive> (WSL's
    default automount root): 'C:\x\y' -> '/mnt/c/x/y'. Docker Desktop's API takes Windows paths itself,
    so they are left alone there (not verified yet: the Docker Desktop work checks it), and so is any
    other engine's.
    """
    p = p.strip()
    m = _WIN_PATH.match(p)
    if not m or _engine not in ("rancher", "wsl", "pierside"):
        return p
    return f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")


def info() -> dict:
    """GET /system/host."""
    return {
        "host": current_host(),
        "hostName": host_name(),
        "engine": _engine,
        "engineLabel": engine_label(),
        "localEngineName": local_engine_name(),
        "extensionHost": extension_host(),
    }


# ---- never shared, never deleted by default -----------------------------------------------------------

# Compose project of a Rancher Desktop extension: rd-extension-<sanitised image>.
EXTENSION_PROJECT_PREFIX = "rd-extension-"
# Compose project of a Docker Desktop extension: <image, "/" → "_">-desktop-extension (e.g.
# pierside_pierside-extension-desktop-extension; verified). Docker Desktop hides extension containers
# from the Docker API, so their volumes and networks can be told only by this project name.
EXTENSION_PROJECT_SUFFIX = "-desktop-extension"
# Docker Desktop's extension names: containers <project>-<service>-<n>, volumes / networks <project>_<name>.
_DD_EXTENSION_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]*" + re.escape(EXTENSION_PROJECT_SUFFIX) + r"[-_]")
# Label on every extension image / container (Docker Desktop's format, which Rancher follows).
EXTENSION_LABEL = "com.docker.desktop.extension.api.version"
# The desktop app's data volume (app/src-tauri/src/backend.rs VOLUME). `docker run -v` creates it
# without labels, so it is known by its name alone.
APP_VOLUME = "pierside-app-data"
# Its backend's container (backend.rs CONTAINER).
APP_CONTAINER = "pierside-app"
# The vulnerability scanner's database (services/scanner.py CACHE_VOLUME), one per engine.
SCAN_CACHE_VOLUME = "pierside-scan-cache"
# Images hidden in the Images list unless "Show system images" (Rancher/k8s plumbing).
SYSTEM_IMAGE_REPOS = ("rancher/", "ghcr.io/rancher-sandbox/rancher-desktop/")
# Images of Kubernetes (k3s) and of Rancher Desktop itself (its extension proxy), kept like extension
# images by the AI's prune.
PROTECTED_IMAGE_PREFIXES = ("rancher/mirrored-", "rancher/klipper-", "rancher/k3s", "rancher/local-path-provisioner", "registry.k8s.io/", "ghcr.io/rancher-sandbox/")


# Kubernetes' own containers: pods (Rancher's k3s, Docker Desktop's kubeadm mode) and the node
# containers of Docker Desktop's kind mode (label from kind; not verified on this machine).
KUBERNETES_LABELS = ("io.kubernetes.pod.name", "io.x-k8s.kind.cluster")


def own_name(c: dict) -> str:
    """The name of a container from Docker's list. When others `--link` to it, `Names` also has their names for
    it ("/web/db"), in any order: taken for its own, rules about names would be about somebody else's."""
    names = [n.lstrip("/") for n in c.get("Names") or []]
    return next((n for n in names if "/" not in n), names[0] if names else "")


def is_kubernetes(labels: dict | None) -> bool:
    return any(k in (labels or {}) for k in KUBERNETES_LABELS)


def is_extension_project(project: str | None) -> bool:
    """A Compose project (or a pattern for one) of a Rancher Desktop or Docker Desktop extension."""
    project = project or ""
    return project.startswith(EXTENSION_PROJECT_PREFIX) or project.endswith(EXTENSION_PROJECT_SUFFIX)


def is_extension_name(name: str | None) -> bool:
    """A container, volume or network name (or a pattern starting like one) only an extension's project
    gives, the desktop app's container and data volume, or the scanner's database volume. The app looks
    for its container by that name, so nobody else may make one."""
    name = name or ""
    return name == APP_CONTAINER or name.startswith((EXTENSION_PROJECT_PREFIX, APP_VOLUME, SCAN_CACHE_VOLUME)) or _DD_EXTENSION_NAME.match(name) is not None


def is_protected(labels: dict | None, name: str = "") -> bool:
    """Pierside's own, an extension's or Kubernetes' container, volume or network (by its labels or
    name): never shared with the AI, never backed up, restored into or copied."""
    labels = labels or {}
    return (
        any(k.startswith("com.pierside.") for k in labels)
        or is_extension_project(labels.get("com.docker.compose.project"))
        or EXTENSION_LABEL in labels
        or is_kubernetes(labels)
        or is_extension_name(name)
    )
