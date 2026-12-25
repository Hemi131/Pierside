"""Where a Compose project's files are, read from its containers' labels, and whether to believe them.

A container inherits its image's labels, so an image can claim to belong to the project "shop" and name its own
Compose file for it. Compose writes its labels on the container itself, over the image's: a label with the same
value as on the container's image is therefore not known to be Compose's (`verified` False). The env file label is
judged apart, since Compose writes it only when `--env-file` was given.
"""

import re
from typing import Any, Awaitable, Callable

PROJECT_LABEL = "com.docker.compose.project"
WORKDIR_LABEL = "com.docker.compose.project.working_dir"
CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"
ENV_FILES_LABEL = "com.docker.compose.project.environment_file"

Query = Callable[[str], Awaitable[Any]]  # GET a path of the engine's API

MAX_IMAGES = 2000
_images: dict[str, dict] = {}  # image id -> its labels; an id's content never changes, on any engine

_REMOTE = re.compile(r"[a-z][a-z0-9+.-]+://|git@|github\.com/", re.I)
_SHARE = re.compile(r"[\\/]{2}(?!wsl(\$|\.localhost)[\\/])", re.I)
_ABSOLUTE = re.compile(r"/|[a-zA-Z]:[\\/]|\\\\")


def is_remote(path: str) -> bool:
    """A web, git or registry address, or another computer's share (WSL's own shares are this computer)."""
    return bool(_REMOTE.match(path.strip()) or _SHARE.match(path.strip()))


def needs_confirm(entry: dict) -> bool:
    """Whether the user has to see a remembered project's location before anything reads it. `source` is
    "compose" (Compose's own labels), "user" (opened or confirmed), or missing: remembered before this was
    recorded, imported, or only claimed by an image."""
    source = entry.get("source")
    if source == "user":
        return False
    return source != "compose" or any(is_remote(f) for f in [*(entry.get("configFiles") or []), entry.get("workingDir") or "", *(entry.get("envFiles") or [])])


async def _image_labels(query: Query, image_id: str) -> dict | None:
    if image_id in _images:
        return _images[image_id]
    try:
        info = await query(f"images/{image_id}/json")
    except Exception:  # deleted while its container lives on, or the engine didn't answer: not known, asked again
        return None
    labels = (info.get("Config") or {}).get("Labels") or {}
    while len(_images) >= MAX_IMAGES:
        del _images[next(iter(_images))]
    _images[image_id] = {k: labels[k] for k in (CONFIG_FILES_LABEL, ENV_FILES_LABEL) if k in labels}
    return _images[image_id]


async def location(query: Query, container: dict) -> dict | None:
    """{configFiles, workingDir, envFiles, verified} of a container as Docker lists it, or None."""
    labels = container.get("Labels") or {}
    files = labels.get(CONFIG_FILES_LABEL) or ""
    if not labels.get(PROJECT_LABEL) or files.strip() in ("", "-"):  # "-": the file came from a pipe
        return None
    image = await _image_labels(query, container.get("ImageID") or "") if container.get("ImageID") else None
    env = labels.get(ENV_FILES_LABEL) or ""
    if image is None or image.get(ENV_FILES_LABEL) == env:
        env = ""
    return {
        "configFiles": [f for f in files.split(",") if f],
        "workingDir": labels.get(WORKDIR_LABEL) or "",
        "envFiles": [f for f in env.split(",") if _ABSOLUTE.match(f)],
        "verified": image is not None and image.get(CONFIG_FILES_LABEL) != files,
    }


def best(found: list[tuple[float, dict]]) -> dict | None:
    """Of a project's locations, each with its container's creation time: the newest verified, else the newest."""
    return max(found, key=lambda x: (x[1]["verified"], x[0]))[1] if found else None


LOCATION = ("configFiles", "workingDir", "envFiles")


def same(a: dict, b: dict) -> bool:
    return all((a.get(k) or None) == (b.get(k) or None) for k in LOCATION)
