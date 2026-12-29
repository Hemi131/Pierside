"""The host folders an AI connection could write to, per engine, also after the container is gone.

Docker looks a mounted folder's path up again at every start and at every call of its archive API, and follows
a symbolic link there. A container that writes to the folder above can put such a link in place, and be deleted
(by the assistant, by --rm, by the user) before anybody looks. So its folder is remembered as soon as a
connection reaches the container (mcp_tools._remember), and a link found below it counts as one the assistant
could have made (mcp_tools._swappable).

Never dropped by age or number: an assistant could wait, or fill the list. One list per engine for all
connections, in /data/mcp-folders.json; paths only.
"""

import logging
import os
import posixpath
import re
from collections import Counter

from app.services import store
from app.services.engines import DATA_DIR

log = logging.getLogger("pierside.mcp.folders")

STORE = os.path.join(DATA_DIR, "mcp-folders.json")


# A Windows drive on an engine that runs in WSL: upper and lower case are the same there. Docker Desktop
# has it under more than one path.
_DRIVE = re.compile(r"/(?:mnt|host_mnt|mnt/host|run/desktop/mnt/host)/([a-zA-Z])(?=/|$)")
_SHORT_NAME = re.compile(r"~\d+(\.[^/]*)?(/|$)")


def spelled(path: str) -> str:
    """One spelling for comparing folders: on a Windows drive /mnt/c/Proj and /mnt/c/proj are the same."""
    drive = _DRIVE.match(path)
    return f"/MNT/{drive[1]}{path[drive.end():]}".upper() if drive else path


def short_name(path: str) -> bool:
    """Whether a folder on a Windows drive is given by a short name (PROGRA~1), a second name of the same
    folder that can't be compared."""
    return bool(_DRIVE.match(path) and _SHORT_NAME.search(path))


def below(path: str, folder: str) -> bool:
    """Strictly inside `folder`. The folder itself is safe to mount again: a container that mounts it
    can't turn its own mount point into a link, only what is inside."""
    path, folder = spelled(path), spelled(folder)
    return path != folder and (folder == "/" or path.startswith(folder.rstrip("/") + "/"))


def _above(path: str) -> list[str]:
    """The folders `path` is in, the innermost first."""
    out = []
    while path != "/":
        path = posixpath.dirname(path)
        out.append(path)
    return out


def _outermost(folders: set[str]) -> set[str]:
    """Without those inside another one, which covers all they do."""
    return {f for f in folders if not any(a in folders for a in _above(f))}


class Folders:
    MAX = 1000  # per engine; above it the closest neighbours become the folder they share, which covers more, never less

    def __init__(self, path: str = STORE) -> None:
        self._path = path
        self._folders: dict[str, set[str]] | None = None

    def _load(self) -> dict[str, set[str]]:
        if self._folders is None:
            self._folders = {
                engine: _outermost({f for f in found if isinstance(f, str) and f.startswith("/") and posixpath.normpath("/" + f.lstrip("/")) == f})
                for engine, found in store.read_json(self._path, dict, {}).items()
                if isinstance(found, list)
            }
        return self._folders

    def _save(self) -> None:
        try:
            store.write_json(self._path, {engine: sorted(found) for engine, found in self._load().items()})
        except OSError as e:
            log.warning("can't save the folders AI connections could write to; they are known until Pierside restarts: %s", e)

    def of(self, engine: str) -> set[str]:
        return set(self._load().get(engine, ()))

    def add(self, engine: str, folders: set[str]) -> None:
        had = self._load().get(engine, set())
        now = _outermost(had | folders)
        while len(now) > self.MAX:
            shared = Counter(a for f in now for a in _above(f))
            now = _outermost(now | {max((a for a, n in shared.items() if n > 1), key=lambda a: (len(_above(a)), shared[a], a))})
        if now != had:
            self._load()[engine] = now
            self._save()

    def forget_engine(self, engine: str) -> None:
        if self._load().pop(engine, None) is not None:
            self._save()


folders = Folders()
