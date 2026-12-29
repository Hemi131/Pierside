"""Pierside's small JSON files in /data (engines, port forwards, Compose locations, …)."""

import json
import logging
import os
import shutil
import time

log = logging.getLogger("pierside.store")


def write_json(path: str, data, mode: int | None = None, indent: int | None = 2) -> None:
    """Write atomically and durably: a temporary file, flushed to disk, then renamed over the old one."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _check_kept(path)
    tmp = path + ".tmp"
    # Created with `mode` from the start (secrets never sit in a readable file, even briefly).
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode if mode is not None else 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        if isinstance(data, str):
            f.write(data)
        else:
            json.dump(data, f, indent=indent)
        f.flush()
        os.fsync(f.fileno())
    if mode is not None:
        os.chmod(tmp, mode)  # a leftover .tmp from before keeps its old mode otherwise
    os.replace(tmp, path)


def write_bytes(path: str, data: bytes) -> None:
    """write_json for bytes (e.g. a gzip file): temporary file, flushed, renamed over the old one."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _check_kept(path)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


_kept: dict[str, tuple[int, int]] = {}  # path -> (changed at, size) of the version a copy was made of
_unkept: dict[str, Exception] = {}  # path -> why it couldn't be read, when no copy of it could be made either


def _check_kept(path: str) -> None:
    """Before a file is overwritten: one that couldn't be read, nor copied (too many open files, a full disk), may
    hold everything the user saved. The copy is tried again; without one the file stays (OSError)."""
    error = _unkept.get(path)
    if error is None:
        return
    keep_unreadable(path, error)
    if path in _unkept:
        raise OSError(f"{path} couldn't be read ({error}) and no copy of it can be made, so it isn't overwritten. Nothing was saved.")


def read_json(path: str, kind: type, default):
    """A settings file's data, or `default` when there is none. One that can't be read, or holds something
    else than a `kind`, counts as empty too, but is kept as a copy first (keep_unreadable)."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, kind):
            raise ValueError(f"not a {kind.__name__}")
        return data
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        keep_unreadable(path, e)
        return default


def keep_unreadable(path: str, error: Exception) -> str | None:
    """A file that can't be read would be overwritten by the next save (with what's in memory: nothing).
    Keep a copy next to it first, so its contents can still be recovered. Once per version of the file.
    Returns the copy just made."""
    try:
        st = os.stat(path)
        version = (st.st_mtime_ns, st.st_size)
        if _kept.get(path) == version:
            return None
    except FileNotFoundError:
        _unkept.pop(path, None)  # nothing there to lose
        return None
    except OSError:
        version = None
    copy = f"{path}.unreadable-{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        shutil.copy2(path, copy)
        _unkept.pop(path, None)
        if version:
            _kept[path] = version
        log.error("cannot read %s (%s); kept a copy as %s", path, error, copy)
        return copy
    except OSError as e:
        _unkept[path] = error
        log.error("cannot read %s (%s), nor keep a copy: %s", path, error, e)
        try:
            os.unlink(copy)  # half of one
        except OSError:
            pass
    return None


def unreadable_copies(path: str) -> list[str]:
    folder, name = os.path.split(path)
    try:
        return [os.path.join(folder, n) for n in os.listdir(folder) if n.startswith(f"{name}.unreadable-")]
    except OSError:
        return []


def drop_unreadable(path: str, older_than_days: float = 0) -> None:
    """Delete the copies kept of `path` (a file with secrets: they would stay for good). A copy has the time of
    the file it was made of, so its age is read from its name."""
    for copy in unreadable_copies(path):
        try:
            made = time.mktime(time.strptime(copy.split(".unreadable-", 1)[1], "%Y%m%d-%H%M%S"))
        except (ValueError, IndexError):
            made = 0.0
        if time.time() - made >= older_than_days * 86400:
            try:
                os.unlink(copy)
            except OSError as e:
                log.warning("can't delete %s: %s", copy, e)
