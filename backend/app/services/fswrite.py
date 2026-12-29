"""Changing files in a running container (the Files tab) or a volume (through a writable helper
container; the helper used for browsing mounts volumes read-only, see helper.py). Paths are confined
to `root`.

Everything goes through `docker exec`, so it changes what the container itself sees, the same view
the listing, preview and download use. Docker's archive API (what `docker cp` uses) doesn't see a tmpfs
or anything the container mounted itself (the /tmp of a Docker-in-Docker image): there it writes into
the folder hidden underneath, and the file never shows up.

Uploads are the exception, for speed (exec input runs at about 65 MB/s, the archive API at about 450):
`upload` first creates an empty probe file through exec and asks the archive API whether it sees it.
Only if it does is the upload sent through the archive API; otherwise it is fed through exec. Either
way it goes under a random part name next to the target and is moved into place only once it is all
there, so an upload that breaks off never replaces a file with part of another.

Writes run as root, as through the archive API. Root denied (a container started with --cap-drop ALL
has no DAC_OVERRIDE) → the same again as the container's own user. New files and folders get `owner`
(volumes: the owner of the folder they're created in), otherwise the container's own user, as the
archive API's copyUIDGID does; an edited or replaced file keeps its owner and mode.

The scripts give owner and mode through an open file (/proc/self/fd/N), never by the part's name:
whoever may write in the folder could swap that name for a link, and root's chown or chmod would follow
it. A new folder, which can't be held open like that, is given with `chown -h`.
"""

import logging
import posixpath
import secrets
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import aiodocker

from app.services.docker_client import STREAM_TIMEOUT, get_docker
from app.services.engines import engines
from app.services.fsbrowse import _MISSING_OR_DENIED, PREVIEW_LIMIT, FsError, confine, exec_with, read_preview, run_in, run_script, version_of

log = logging.getLogger("pierside.fswrite")

MAX_UPLOAD = 4 * 1024**3
MAX_EDIT = PREVIEW_LIMIT  # what the preview shows is what can be edited

Owner = tuple[int, int] | None
ROOT = "0"
AS_CONTAINER_USER = ""  # exec's default: the container's own user


def _check_name(name: str) -> str:
    name = name.strip()
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise FsError(f"Invalid file name: {name!r}")
    return name


def _temp_name(kind: str) -> str:
    """A name for a file that exists only during one change, next to its target: random (nothing can be
    planted under it beforehand, two uploads of one name don't share it) and short (a target name up to
    the length limit still works). The scripts create it with `set -C`, so it is never an existing file."""
    return f".pierside-{secrets.token_hex(6)}.{kind}"


def _runner(cid: str, user: str, stdin: bytes | AsyncIterator[bytes] | None = None):
    return lambda cmd: run_in(cid, cmd, user=user, stdin=stdin)


async def default_owner(cid: str) -> Owner:
    """uid and gid of the container's own user, whom the archive API's copyUIDGID gives new files to.
    Decided by the output (exactly two numbers); None if they can't be found out. A container reached
    through the debug helper (no shell, no `id`): its main process's user."""
    from app.services import debughelper, snapshot

    if snapshot.routed(cid):  # stopped: its Config.User, through the snapshot's /etc/passwd
        try:
            return await snapshot.files_owner(cid)
        except aiodocker.DockerError:
            return None
    if debughelper.routed(cid):
        try:
            return await debughelper.files_owner(cid)
        except (aiodocker.DockerError, debughelper.Unavailable):
            return None
    try:
        _code, out, _err = await run_in(cid, ["sh", "-c", "id -u && id -g"])
        uid, gid = (int(x) for x in out.split())
    except (ValueError, aiodocker.DockerError):
        return None
    return uid, gid


def _chown_arg(user: str, owner: Owner) -> str:
    """What the scripts give new entries to: only as root (the container's user owns what it creates),
    and only when it isn't root itself."""
    return f"{owner[0]}:{owner[1]}" if user == ROOT and owner and owner != (0, 0) else ""


def _denied(e: FsError) -> bool:
    text = str(e)
    return e.status == 403 or "Permission denied" in text or "Operation not permitted" in text


async def _as_root_then_user(change: Callable[[str], Awaitable], owner: Owner):
    """`change(ROOT)`; if root is denied and the container has a user of its own, `change` as that user."""
    try:
        return await change(ROOT)
    except FsError as e:
        if not _denied(e) or owner is None or owner[0] == 0:
            raise
    return await change(AS_CONTAINER_USER)


# ---- uploads ----------------------------------------------------------------------------------------

# Existing file "$F" gets the contents of "$P" in place (owner, mode, hard links and a link to it kept).
# A disk that fills up meanwhile would leave it cut short, so its old contents are kept as "$B" (a new file)
# first and put back when that happens; without room for them nothing is changed. If even that fails, "$B"
# stays and the message names it. Signals wait until the file is whole again. Also hostfs's.
# `set -C` refuses a regular file that is there, but opens a FIFO or a link to one, whose maker would then read
# the old contents: before anything is written, the open "$B" must be a regular, empty file of ours (as root on
# a share that maps root to nobody: of the owner "$P" got).
OVERWRITE = (
    '( : >> "$F" ) || exit 1; trap "" HUP INT TERM; umask 077; set -C; { set +C; '
    'if ! { [ -f /proc/self/fd/8 ] && [ ! -s /proc/self/fd/8 ] && { [ -O /proc/self/fd/8 ] || [ "$(stat -L -c %u /proc/self/fd/8)" = "$(stat -L -c %u -- "$P")" ]; }; }; then '
    'echo "Something else is at $B, so $F wasn\'t changed" >&2; exit 1; fi; '
    'cat -- "$F" >&8 || { rm -f -- "$B"; echo "Its old contents couldn\'t be kept meanwhile, so $F wasn\'t changed" >&2; exit 1; }; '
    'if ! cat -- "$P" > "$F"; then '
    'if cat /proc/self/fd/8 > "$F"; then rm -f -- "$B"; echo "$F has its old contents again" >&2; '
    'else echo "The old contents of $F couldn\'t be put back; they are in $B" >&2; fi; exit 1; fi; '
    'rm -f -- "$B"; } 8> "$B" || exit 1; set +C; '
)

# Whether the open part "$P" could be given owner and mode of the existing file "$F". Also hostfs's.
LIKE_OLD = (
    'O=$(stat -c %u:%g -- "$F") && M=$(stat -c %a -- "$F") && '
    '{ [ "$O" = "$(stat -L -c %u:%g -- "$P")" ] || chown -- "$O" "$P" 2>/dev/null; } && chmod -- "$M" "$P" 2>/dev/null'
)

# Only a regular file is replaced. A link would become a file, or be followed to somewhere else (in a
# volume's helper an absolute link leads out of the volume).
_REPLACEABLE = (
    'if [ -L "$F" ]; then echo "$F is a link to $(readlink -- "$F"): upload to that path, or delete the link first" >&2; exit 1; '
    'elif [ -d "$F" ]; then echo "$F is a folder" >&2; exit 1; '
    'elif [ -e "$F" ] && [ ! -f "$F" ]; then echo "$F is not a regular file" >&2; exit 1; fi; '
)

# In folder "$1", create the empty file "$2" (never an existing one), if an upload to "$3" can go there.
# Prints "old" when "$3" exists.
_PROBE = 'cd -- "$1" || exit 1; F="$3"; ' + _REPLACEABLE + '( set -C; : > "$2" ) || exit 1; if [ -e "$F" ]; then echo old; fi'

# Part "$2" (open as fd 9) must have "$3" bytes, then becomes "$4": a new file gets owner "$5" (if any;
# best effort, as root without CAP_CHOWN can't), an existing one's owner and mode are taken over; where
# they can't be, it is written in place. The part is always gone afterwards.
_PUT = (
    'P=/proc/self/fd/9; F="$4"; '
    'if [ "$(wc -c < "$P")" -ne "$3" ]; then echo "The upload didn\'t arrive whole" >&2; exit 1; fi; '
    + _REPLACEABLE
    + 'if [ ! -e "$F" ]; then if [ -n "$5" ]; then chown -- "$5" "$P" 2>/dev/null; fi; mv -f -- "$2" "$F" || exit 1; '
    'elif ' + LIKE_OLD + '; then mv -f -- "$2" "$F" || exit 1; '
    'else B="${2%.part}.old"; ' + OVERWRITE + 'fi; '
)
_PART = 'cd -- "$1" || exit 1; trap \'rm -f -- "$2"\' EXIT; '

# The part came through the archive API: opened by name, so it must still be that file, not a link.
_PLACE = (
    _PART + '{ D=$(pwd -P); if [ "$(readlink /proc/self/fd/9)" != "${D%/}/$2" ]; then echo "The upload was replaced meanwhile" >&2; exit 1; fi; '
    + _PUT + '} 9< "$2" || exit 1'
)

# The part's "$3" bytes come from the input. umask: an exec starts with 0, the archive API gives new files
# 644 and folders 755 (also in _SAVE, _MKDIR); what replaces a file may be private until it has its mode.
_RECEIVE = _PART + 'if [ -e "$4" ]; then umask 077; else umask 022; fi; set -C; { set +C; head -c "$3" >&9 || exit 1; ' + _PUT + '} 9> "$2" || exit 1'


async def upload(cid: str, directory: str, name: str, size: int, body: AsyncIterator[bytes], root: str = "/", owner: Owner = None, archive: bool = True) -> str:
    """`archive=False`: never through the archive API, which mounts a host folder again by its path for every
    call, so whoever can put a link there meanwhile chooses where it writes (hostfs)."""
    directory = confine(root, directory)
    engine = engines.active_id
    if size > MAX_UPLOAD:
        raise FsError("Files larger than 4 GB can't be uploaded here", 413)
    name = _check_name(name)
    target = posixpath.join(directory, name)
    owner = owner or await default_owner(cid)
    user, fast, old = await _as_root_then_user(lambda user: _probe(cid, directory, name, user), owner)
    part = _temp_name("part")
    chunks = _Body(body, size)
    if fast and archive:
        info = _new_entry(part, owner)
        info.size = size
        if old:
            info.mode = 0o600  # until it has the old file's
        try:
            await _put_archive(cid, directory, _tar(info, chunks), keep_owner=owner is not None)
        except Exception as e:
            await _remove(cid, posixpath.join(directory, part), user, engine)
            raise chunks.error or _put_failed(e)
        try:
            await run_script(_runner(cid, user), _PLACE, directory, part, str(size), name, "", path=target, what="Putting the upload in place")
        except Exception:
            await _remove(cid, posixpath.join(directory, part), user, engine)  # refused before its script ran (an engine switch)
            raise
    else:
        try:
            await run_script(_runner(cid, user, chunks), _RECEIVE, directory, part, str(size), name, _chown_arg(user, owner), path=target, what="The upload")
        except FsError as e:
            raise chunks.error or e
    return target


async def _probe(cid: str, directory: str, name: str, user: str) -> tuple[str, bool, bool]:
    """(user, whether the archive API sees `directory` as the container does, whether `name` exists there).
    Refused here, before the body is read, when `name` is no file to replace. Asked with a new empty file
    created there through exec, as `user`; if the archive API finds that same file, it writes where the
    container looks. The probe is always removed."""
    probe = _temp_name("probe")
    engine = engines.active_id
    out = await run_script(_runner(cid, user), _PROBE, directory, probe, name, path=directory, what="Preparing the upload")
    try:
        return user, await _archive_has(cid, posixpath.join(directory, probe)), out.strip() == b"old"
    finally:
        await _remove(cid, posixpath.join(directory, probe), user, engine)


async def _archive_has(cid: str, path: str) -> bool:
    """Whether the archive API finds `path`. Anything unexpected counts as no: the slower exec path is
    right everywhere."""
    try:
        async with get_docker()._query(f"containers/{cid}/archive", method="HEAD", params={"path": path}) as resp:
            return resp.status == 200
    except Exception:  # 404; aiodocker also fails to parse a HEAD answer's missing error body (ValueError)
        return False


async def _remove(cid: str, path: str, user: str, engine: str) -> None:
    """Remove a temporary file with plain `rm` (no shell needed), on the engine it was made on: another one may be
    active by now, and then it goes through a connection of its own. Never raises: the change's own error is the
    one to report."""
    from app.services.engine_client import close_engine, open_engine

    rm = ["rm", "-f", "--", path]
    try:
        if engines.active_id == engine:
            await run_in(cid, rm, user=user)
            return
        docker = tunnel = None
        try:
            docker, tunnel = await open_engine(engine, f"tidy-{secrets.token_hex(4)}")
            await exec_with(docker, cid, rm, user=user)
        finally:
            await close_engine(docker, tunnel)
    except Exception as e:
        log.info("can't remove %s after an upload that broke off: %s", posixpath.basename(path), e)


def _new_entry(name: str, owner: Owner) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.mode = 0o644
    info.mtime = int(time.time())
    if owner:
        info.uid, info.gid = owner
    return info


async def _put_archive(cid: str, directory: str, data, keep_owner: bool) -> None:
    params = {"path": directory}
    if not keep_owner:
        params["copyUIDGID"] = "true"
    async with get_docker()._query(
        f"containers/{cid}/archive", method="PUT", params=params, data=data, headers={"Content-Type": "application/x-tar"}, timeout=STREAM_TIMEOUT
    ) as resp:
        await resp.read()


async def _tar(info: tarfile.TarInfo, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """A one-entry tar of `info.size` bytes from `chunks`, built on the fly (large files never sit in memory)."""
    yield info.tobuf(format=tarfile.PAX_FORMAT)  # PAX: long names and big sizes
    async for chunk in chunks:
        yield chunk
    yield b"\0" * ((512 - info.size % 512) % 512) + b"\0" * 1024  # padding + end-of-archive


def _put_failed(e: Exception) -> FsError:
    if isinstance(e, FsError):
        return e
    message = e.message if isinstance(getattr(e, "message", None), str) else str(e)
    status = getattr(e, "status", None)
    return FsError(f"The upload failed: {message}", status if isinstance(status, int) and 400 <= status < 500 else 502)


class _Body:
    """The upload's chunks (see _checked), remembering why they stopped: aiohttp reports a failing
    request body only as a connection error, which would hide "the upload was interrupted"."""

    def __init__(self, body: AsyncIterator[bytes], size: int) -> None:
        self._chunks = _checked(body, size)
        self.error: FsError | None = None

    def __aiter__(self):
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._chunks.__anext__()
        except StopAsyncIteration:
            raise
        except Exception as e:  # FsError from _checked, or the client went away (ClientDisconnect)
            self.error = e if isinstance(e, FsError) else FsError("The upload was interrupted")
            raise self.error


async def _checked(body: AsyncIterator[bytes], size: int) -> AsyncIterator[bytes]:
    """The upload's chunks, failing if it brings more or fewer bytes than announced. Each chunk is passed
    on only once the next one (or the end) has arrived, so the receiver never has all `size` bytes of an
    upload that turns out larger than announced."""
    received = 0
    held = None
    async for chunk in body:
        received += len(chunk)
        if received > size:
            raise FsError("The upload is larger than announced")
        if held is not None:
            yield held
        held = chunk
    if received != size:
        raise FsError("The upload was interrupted")
    if held is not None:
        yield held


# ---- edits and new folders --------------------------------------------------------------------------

# What "$2" in folder "$1" is, without following a link: "link" + its target, "new", "file" + size, "other".
_KIND = (
    'cd -- "$1" || exit 1; F="$2"; '
    'if [ -L "$F" ]; then echo link; readlink -- "$F"; elif [ ! -e "$F" ]; then echo new; '
    'elif [ -f "$F" ]; then echo file; wc -c < "$F"; else echo other; fi'
)

# In folder "$1": the "$4" bytes of the input into part "$3" first (fd 9), so file "$2" is changed only once
# all of it is there. An existing file is written in place (OVERWRITE); a new one is the part moved into
# place, given owner "$5" (if any; best effort). Prints "created" or "changed".
_SAVE = (
    'cd -- "$1" || exit 1; F="$2"; T="$3"; P=/proc/self/fd/9; trap \'rm -f -- "$T"\' EXIT; '
    'if [ -e "$F" ]; then umask 077; else umask 022; fi; set -C; { set +C; head -c "$4" >&9 || exit 1; '
    'if [ "$(wc -c < "$P")" -ne "$4" ]; then echo "The edit didn\'t arrive whole" >&2; exit 1; fi; '
    'if [ -L "$F" ]; then echo "$F was replaced by a link meanwhile" >&2; exit 1; fi; '
    'if [ -e "$F" ]; then B="${T%.part}.old"; ' + OVERWRITE + 'echo changed; '
    'else if [ -n "$5" ]; then chown -- "$5" "$P" 2>/dev/null; fi; mv -f -- "$T" "$F" || exit 1; echo created; fi; } 9> "$T" || exit 1'
)


NEW = "new"  # as a version: the file isn't there yet


class Changed(FsError):
    """The file isn't as it was when it was opened."""

    def __init__(self, message: str) -> None:
        super().__init__(message, 409)
        self.detail = {"message": message, "changed": True}


async def check_version(version: str | None, read) -> None:
    """Refuse a save (Changed) when the file isn't what the editor opened: `version` as read_preview gave
    it, or NEW. None: not checked (the user said to overwrite it)."""
    if version is None:
        return
    try:
        now = (await read())["version"]
    except FsError as e:
        if e.status != 404:
            raise
        now = NEW
    if now == version:
        return
    if version == NEW:
        raise Changed("A file with this name is there by now.")
    raise Changed("The file was deleted after you opened it." if now == NEW else "The file was changed after you opened it.")


async def save_text(cid: str, path: str, content: str, root: str = "/", owner: Owner = None, version: str | None = None) -> dict:
    """Overwrite (or create) a text file, keeping owner and mode of an existing one. `version`: check_version."""
    full = confine(root, path)
    if full == root:
        raise FsError("Choose a file")
    raw = content.encode("utf-8")
    if len(raw) > MAX_EDIT:
        raise FsError("Edited files are limited to 1 MB", 413)
    await check_version(version, lambda: read_preview(cid, root, path))
    folder, name = posixpath.split(full)
    owner = owner or await default_owner(cid)

    async def save(user: str) -> bool:
        out = await run_script(_runner(cid, user), _KIND, folder, name, path=full, what="Looking at the file")
        kind, _, rest = out.decode("utf-8", "surrogateescape").partition("\n")
        if kind == "link":
            raise FsError(f"This is a link to {rest.strip() or 'another path'}; open the target to edit it", 409)
        if kind == "other":
            raise FsError("Only regular files can be edited", 409)
        size = rest.split()
        if kind not in ("new", "file") or (kind == "file" and not (size and size[0].isdigit())):
            raise FsError(f"Can't look at {full}: {out.decode('utf-8', 'replace').strip() or 'no answer'}", 502)
        if kind == "file" and int(size[0]) > MAX_EDIT:
            raise FsError("Files larger than 1 MB can't be edited here; download, edit and upload it instead", 413)
        out = await run_script(_runner(cid, user, raw), _SAVE, folder, name, _temp_name("part"), str(len(raw)), _chown_arg(user, owner), path=full, what="Saving")
        return out.strip().endswith(b"created")

    created = await _as_root_then_user(save, owner)
    return {"path": full, "size": len(raw), "created": created, "version": version_of(raw)}


_MKDIR = 'umask 022; cd -- "$1" || exit 1; mkdir -- "$2" || exit 1; if [ -n "$3" ]; then chown -h -- "$3" "$2" 2>/dev/null; fi; true'


async def make_dir(cid: str, path: str, root: str = "/", owner: Owner = None) -> dict:
    full = confine(root, path)
    if full == root:
        raise FsError("Choose a name for the folder")
    folder, name = posixpath.split(full)
    name = _check_name(name)
    owner = owner or await default_owner(cid)

    async def make(user: str) -> None:
        await run_script(_runner(cid, user), _MKDIR, folder, name, _chown_arg(user, owner), path=full, what="Creating the folder")

    await _as_root_then_user(make, owner)
    return {"path": full}


# ---- delete, permissions --------------------------------------------------------------------------
# As the container's own user, as before: root may lack the rights it has (--cap-drop ALL).


# `rm -rf` says nothing about a path that isn't there; deleting it is an error (also hostfs's).
NOT_THERE = "No such file or folder"
DELETE = 'P="$1"; [ -e "$P" ] || [ -L "$P" ] || ' + _MISSING_OR_DENIED + '; rm -rf -- "$P"'


async def delete(cid: str, path: str, root: str = "/") -> dict:
    """Delete a file or a folder with everything in it (never the root itself)."""
    full = confine(root, path)
    if full == root:
        raise FsError("The top folder can't be deleted")
    await run_script(lambda cmd: run_in(cid, cmd), DELETE, full, "", NOT_THERE, path=path, missing=NOT_THERE, what="Deleting")
    return {"path": full}


async def chmod(cid: str, path: str, mode: str, recursive: bool = False, root: str = "/") -> dict:
    """Set permission bits (octal, e.g. "644" or "2755") on a file or folder; `recursive` includes its contents."""
    full = confine(root, path)
    mode = mode.strip()
    if not (3 <= len(mode) <= 4) or any(ch not in "01234567" for ch in mode):
        raise FsError("Permissions must be 3 or 4 octal digits, like 644 or 0755")
    script = 'chmod -R "$1" -- "$2"' if recursive else 'chmod "$1" -- "$2"'
    await run_script(lambda cmd: run_in(cid, cmd), script, mode, full, path=path, what="Changing permissions")
    return {"path": full, "mode": mode}


async def owner_of(cid: str, directory: str, root: str) -> Owner:
    """uid/gid of a folder, for new entries created in it."""
    full = confine(root, directory)
    # Decided by the output, which must be exactly "uid gid" (Docker may record the exit code late).
    code, out, _err = await run_in(cid, ["stat", "-c", "%u %g", full])
    if code not in (0, None):
        return None
    try:
        uid, gid = (int(x) for x in out.decode().split())
        return uid, gid
    except ValueError:
        return None
