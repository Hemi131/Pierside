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
_images: dict[tuple[str, str], dict] = {}  # (engine id, image id) -> its labels. Per engine: a server could name any id and labels

_REMOTE = re.compile(r"[a-z][a-z0-9+.-]+://|git@|github\.com/", re.I)
_SHARE = re.compile(r"[\\/]{2}(?!wsl(\$|\.localhost)[\\/])", re.I)
_ABSOLUTE = re.compile(r"/|[a-zA-Z]:[\\/]|\\\\")


def is_remote(path: str) -> bool:
    """A web, git or registry address, or another computer's share (WSL's own shares are this computer)."""
    return bool(_REMOTE.match(path.strip()) or _SHARE.match(path.strip()))


def up_options(options: Any) -> dict:
    """The remembered options that can change what an Up runs, without the empty ones. (Down's extra arguments
    are never used again, and the check boxes do nothing the user wouldn't see.)"""
    up = options.get("up") if isinstance(options, dict) else None
    return {k: up[k] for k in ("envFile", "profiles", "extra") if up.get(k)} if isinstance(up, dict) else {}


def options_need_confirm(entry: dict) -> bool:
    """Whether the user has to see the remembered options first. `optionsFrom` is "user" (saved or confirmed),
    "import" (a settings file), or missing: remembered before this was recorded, when only an env file on
    another computer is worth a question. The project's containers can't vouch for them: no label holds them."""
    options = up_options(entry.get("options"))
    if not options or entry.get("optionsFrom") == "user":
        return False
    return entry.get("optionsFrom") == "import" or remote_env(options)


def remote_env(options: dict) -> bool:
    return any(is_remote(f) for f in str(options.get("envFile") or "").splitlines() if f.strip())


def needs_confirm(entry: dict) -> bool:
    """Whether the user has to see a remembered project before Pierside's Compose dialog reads or runs it."""
    return place_needs_confirm(entry) or options_need_confirm(entry)


def place_needs_confirm(entry: dict) -> bool:
    """Whether the user has to see a remembered project's location before anything reads it. `source` is
    "compose" (Compose's own labels), "user" (opened or confirmed), or missing: remembered before this was
    recorded, imported, or only claimed by an image."""
    source = entry.get("source")
    if source == "user":
        return False
    return source != "compose" or any(is_remote(f) for f in [*(entry.get("configFiles") or []), entry.get("workingDir") or "", *(entry.get("envFiles") or [])])


async def _image_labels(query: Query, image_id: str, engine: str) -> dict | None:
    key = engine, image_id
    if key in _images:
        return _images[key]
    try:
        info = await query(f"images/{image_id}/json")
    except Exception:  # deleted while its container lives on, or the engine didn't answer: not known, asked again
        return None
    labels = (info.get("Config") or {}).get("Labels") or {}
    while len(_images) >= MAX_IMAGES:
        del _images[next(iter(_images))]
    _images[key] = {k: labels[k] for k in (CONFIG_FILES_LABEL, ENV_FILES_LABEL) if k in labels}
    return _images[key]


async def location(query: Query, container: dict, engine: str) -> dict | None:
    """{configFiles, workingDir, envFiles, verified} of a container as Docker lists it, or None. `query` asks `engine`."""
    labels = container.get("Labels") or {}
    files = labels.get(CONFIG_FILES_LABEL) or ""
    if not labels.get(PROJECT_LABEL) or files.strip() in ("", "-"):  # "-": the file came from a pipe
        return None
    image = await _image_labels(query, container.get("ImageID") or "", engine) if container.get("ImageID") else None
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


# Compose's messages about files it couldn't load, collected with 5.7.0 (test_compose_text.py). Nothing has run then,
# so nothing else is among them but its progress and warnings.
_LOADING = re.compile(r"(?m)^(?:failed to read |invalid interpolation format|error while interpolating|decoding failed|validating |go-yaml |yaml: |'services\[|(?:services?[ .\[].*)?\binvalid [\w -]+: )")
_READING = re.compile(r"((?:.*: )?failed to read .+?: (?:line \d+: )?)(.*)")
_INVALID = re.compile(r"(.*\binvalid [\w -]+: )\S.*")
_WHERE = re.compile(r"('(?:services|networks|volumes|configs|secrets)[\[.][^']*' )(.*)")
_QUOTED = re.compile(r"[\"'`].*")
_HIDDEN = "***"
# A `$` in a value of an .env file (`PASSWORD=pa$word`) makes Compose take the rest for a variable, and name it.
_NOT_SET = re.compile(r'(\bThe (?:\\?")?)[^\s"\\]+((?:\\?")? variable is not set)')


def without_values(text: str) -> str:
    """Compose's output without what it quotes from the project's files when it can't load them: a line of an .env file
    with a quote that isn't closed, a variable's value where a number belongs, the name in "variable is not set" (it can be
    a piece of a value). Which file, line and setting stays."""
    text = _NOT_SET.sub(rf"\1{_HIDDEN}\2", text)
    if not _LOADING.search(text):
        return text
    out, dropping = [], False
    for line in text.splitlines():
        if dropping:
            if line.startswith("You may need to escape") and out[-1].startswith("invalid interpolation format"):
                out.append(line)
            elif out[-1] != _HIDDEN:
                out.append(_HIDDEN)
            continue
        if line.startswith('time="'):  # a warning: which variables aren't set
            out.append(line)
            continue
        if line.startswith("invalid interpolation format"):
            out.append(line)
            dropping = True  # the value follows, on lines of its own
            continue
        head, rest = "", line
        for known in (_READING, _WHERE):
            if m := known.match(line):
                head, rest = m[1], m[2]
                dropping = known is _READING and bool(_QUOTED.search(rest))  # an open quote can go on
                break
        if head or not _INVALID.match(line):
            rest = _QUOTED.sub(_HIDDEN, rest)
        rest = _INVALID.sub(lambda m: m[1] + _HIDDEN, rest)
        out.append(head + rest)
    return "\n".join(out)
