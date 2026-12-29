"""Filesystem browsing through `docker exec` of busybox/coreutils tools (ls via find+stat, head, cat).

Used for volume helpers and running containers, and (with `run` = a command over SSH) for files on an
SSH engine's server. All paths are normalised and confined to `root` inside the target container.
Exit code 3 from the scripts means "permission denied" (raised as FsError 403), which only happens
when they don't run as root: the server-files feature then retries through a helper container.
"""

import asyncio
import hashlib
import posixpath
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable

import aiodocker

from app.services.docker_client import get_docker

PREVIEW_LIMIT = 1024 * 1024  # 1 MiB
SEP = "\x1f"


class FsError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def confine(root: str, path: str) -> str:
    """Map a user path ('/a/b') to an absolute path under root, rejecting traversal."""
    norm = posixpath.normpath("/" + (path or "/").lstrip("/"))
    full = posixpath.normpath(posixpath.join(root, norm.lstrip("/"))) if norm != "/" else root
    if full != root and not full.startswith(root.rstrip("/") + "/"):
        raise FsError("Path outside of the browsable root")
    return full


async def exit_code(exe, seconds: float) -> int | None:
    """An exec's exit code once it has ended. Docker records it a moment after the output closes (on a
    slow engine later still), so this waits for up to `seconds` in all; None if it isn't recorded."""
    deadline = time.monotonic() + seconds
    while True:
        info = await exe.inspect()
        if not info.get("Running") and info.get("ExitCode") is not None:
            return info["ExitCode"]
        if time.monotonic() + 0.05 > deadline:
            return None
        await asyncio.sleep(0.05)


EXIT_WAIT_S = 3.0


async def _exec(cid: str, cmd: list[str], user: str = "", stdin: bytes | AsyncIterator[bytes] | None = None) -> tuple[int | None, bytes, bytes]:
    """Run `cmd` in the container: (exit code or None if Docker didn't record one in time, stdout, stderr).
    Don't take None as success: scripts decide by their end marker (run_script).

    `user`: as whom ("" = the container's own user). `stdin`: fed to the command before its output is
    read. Docker's input can't be half-closed without closing the output too, so the command must read
    exactly as many bytes as it is given (`head -c N`). If `stdin` itself fails (an upload broke off),
    the connection is closed, which ends the command's input early so its script can clean up; that is
    waited for, then the error is raised.

    A container without a shell that the Files tab routed through the debug helper (debughelper.route)
    runs `cmd` there instead, inside its filesystem, always as root (`user` doesn't apply; owners of
    new entries are given by the scripts)."""
    from app.services import debughelper, snapshot

    if snapshot.routed(cid):  # stopped: its Files snapshot (services/snapshot.py), as root
        return await snapshot.run_files(cid, cmd, stdin)
    if debughelper.routed(cid):
        return await debughelper.run_files(cid, cmd, stdin)
    return await exec_with(get_docker(), cid, cmd, user=user, stdin=stdin)


MAX_OUTPUT = 32 * 1024 * 1024  # a listing, a preview, a search: far more than any of them needs


async def exec_with(docker: aiodocker.Docker, cid: str, cmd: list[str], user: str = "", stdin: bytes | AsyncIterator[bytes] | None = None, env: list[str] | None = None) -> tuple[int | None, bytes, bytes]:
    """`_exec` on a given engine, never routed (see _exec). `env`: added to the exec's environment."""
    c = docker.containers.container(cid)
    exe = await c.exec(cmd, stdout=True, stderr=True, stdin=stdin is not None, tty=False, user=user, environment=env)
    out, err = bytearray(), bytearray()  # grown in place: `bytes +=` copies everything per frame
    failed: Exception | None = None
    async with exe.start(detach=False) as stream:
        if stdin is not None:
            failed = await _feed(stream, stdin)
        while failed is None:
            msg = await stream.read_out()
            if msg is None:
                break
            if msg.stream == 2:
                err += msg.data
            else:
                out += msg.data
            if len(out) + len(err) > MAX_OUTPUT:  # the container's own sh or stat, printing without end
                failed = FsError(f"The command in the container sent more than {MAX_OUTPUT // (1024 * 1024)} MB, so Pierside stopped reading. Its shell may not be a real one.", 502)
    if failed is not None:
        if stdin is not None:
            await exit_code(exe, 10)
        raise failed
    return await exit_code(exe, EXIT_WAIT_S), bytes(out), bytes(err)


async def _feed(stream, data: bytes | AsyncIterator[bytes]) -> Exception | None:
    """Write `data` to a command's input. Returns the error `data` itself raised, else None. A command
    that stops reading early (it failed) isn't an error here: its output says why."""

    async def chunks():
        if isinstance(data, bytes):
            yield data
        else:
            async for chunk in data:
                yield chunk

    try:
        async for chunk in chunks():
            if not chunk:
                continue
            try:
                await stream.write_in(chunk)
            except (ConnectionError, RuntimeError, OSError):
                return None
    except Exception as e:
        return e
    return None


run_in = _exec  # used by fswrite (stat) and hostdisk

Runner = Callable[[list[str]], Awaitable[tuple[int | None, bytes, bytes]]]
DENIED = 3  # the scripts' exit code for "no permission"
NO_TOOLS = 4  # the scripts' exit code for "find / stat missing"
_NO_TOOLS_TEXT = "no find or stat here"
NO_SHELL = "This container has no shell tools (sh/find/stat), so its files can't be browsed."
# The runtime's words when a container has no `sh` (also MCP's): exec's error, or the stream's text.
NO_SH = re.compile(r'"sh": executable file not found|exec: "sh": stat [^:]*: no such file or directory|exec: "sh": no such file or directory|executable file `sh` not found')


def lacks_shell(text: str) -> bool:
    """Whether an exec failure says the container has no `sh` (see NO_SH)."""
    return bool(NO_SH.search(text or ""))
# Run first by scripts that list with find + stat: without them a listing would just come out empty.
_NEED_FIND_STAT = (
    'command -v find >/dev/null 2>&1 && command -v stat >/dev/null 2>&1 || { echo "' + _NO_TOOLS_TEXT + '" >&2; exit 4; }; '
)


def _brief(text: str, keep: int = 3, line_chars: int = 300) -> str:
    """A script's messages short enough for a toast: `rm -rf` or `chmod -R` on a big tree prints one
    line per entry it couldn't change (thousands under /proc), so the first few, then how many more."""
    lines = [ln if len(ln) <= line_chars else ln[:line_chars] + "…" for ln in text.splitlines() if ln.strip()]
    if len(lines) <= keep:
        return "\n".join(lines)
    more = len(lines) - keep
    return "\n".join(lines[:keep]) + f"\n… and {more} more message{'s' if more != 1 else ''} like these"


def _failed(code: int | None, err: bytes, path: str, missing: str, what: str) -> "FsError":
    """Why a script didn't print its end marker. The exit code says it when Docker recorded one; else
    the script's own words on stderr do."""
    text = err.decode("utf-8", "replace").strip()
    if code == DENIED or (code is None and text == "permission denied"):
        return denied(path)
    if code == 2 or (code is None and missing and text == missing):
        return FsError(text or missing or "Not found", 404)
    # A missing sh is the runtime's words in the stream (no DockerError); a missing tool inside the
    # script is sh's own "…: not found", shown as it is below.
    # (current engines report it as 126 / 127 without a word).
    if code == NO_TOOLS or text == _NO_TOOLS_TEXT or "executable file not found" in text or (code in (126, 127) and not text):
        return FsError(NO_SHELL, 501)
    if text:
        return FsError(_brief(text), 409)
    if code is None:
        return FsError(f"{what} didn't finish (Docker reported no result)", 502)
    if code == 0:
        return FsError(f"{what} ended before finishing its output", 502)
    return FsError(f"{what} failed (exit code {code})", 409)


async def run_script(run: Runner, script: str, *args: str, path: str = "", missing: str = "", what: str = "The command") -> bytes:
    """Run a shell script; its stdout if it ran to its end, else FsError.

    Success doesn't depend on the exit code (Docker may record it late): the script's last act is to
    print a marker that is new for every call, and only output that ends with it counts. The marker
    is cut off exactly, so binary output (a preview) stays as it was. The script sees its own
    arguments as $1…; an `exit`, or a failing last command, skips the marker."""
    marker = "@@END" + secrets.token_hex(8)
    wrapped = 'E="$1"; shift; {\n' + script + '\n} && printf "\\n%s\\n" "$E"'
    code, out, err = await run(["sh", "-c", wrapped, "sh", marker, *args])
    end = b"\n" + marker.encode() + b"\n"
    if out.endswith(end):
        return out[: -len(end)]
    raise _failed(code, err, path, missing, what)
# Tells "doesn't exist" from "can't get there": climbs to the nearest folder above that exists; if
# that one can be entered, the path really is missing, otherwise it is out of reach.
_MISSING_OR_DENIED = (
    '{ D="$P"; while [ "$D" != / ]; do D=$(dirname "$D"); [ -e "$D" ] && break; done; '
    'if [ -x "$D" ] || [ ! -d "$D" ]; then echo "$3" >&2; exit 2; fi; echo "permission denied" >&2; exit 3; }'
)


def denied(path: str) -> "FsError":
    return FsError(f"Permission denied: {path}", 403)


_TYPES = {
    "directory": "dir",
    "regular file": "file",
    "regular empty file": "file",
    "symbolic link": "link",
    "fifo": "other",
    "socket": "other",
    "character special file": "other",
    "block special file": "other",
}


# %F type | %s size | %Y mtime | %A mode | %U user | %G group | %u, %g their numbers | %n name (last, so it may contain SEP)
_FORMAT = SEP.join(["%F", "%s", "%Y", "%A", "%U", "%G", "%u", "%g", "%n"])
_FIELDS = 8  # before the name
# Names for users and groups by number: (users, groups) -> what each is called. For a listing made in a helper container,
# whose own user list has nothing to do with the files.
Names = Callable[[set[str], set[str]], Awaitable[tuple[dict[str, str], dict[str, str]]]]
_SEP = SEP.encode()


def _record_end() -> str:
    """What ends each record of one listing, before its line break: a name may hold line breaks itself, and
    whoever can write in the folder could make one that reads as another file's record. New per call."""
    return "@@" + secrets.token_hex(8)


def _name(raw: bytes) -> tuple[str, bool]:
    """A path as text, and whether that text can name the file in a request. Docker's API and JSON carry only
    UTF-8, so a name in another encoding (Latin-1 from an old server or zip) is shown with its bytes escaped
    (`caf\\xe9.txt`) and can't be opened or changed."""
    try:
        return raw.decode("utf-8"), True
    except UnicodeDecodeError:
        return raw.decode("utf-8", "backslashreplace"), False


async def numbers_only(_users: set[str], _groups: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Names for a volume: it has no user list, and each container that uses it may call 1000 something else."""
    return {}, {}


async def _name_owners(entries: list[dict], names: Names | None) -> None:
    """Each entry's "owner" as names; `names` None: the ones `stat` found are the right ones."""
    users: dict[str, str] = {}
    groups: dict[str, str] = {}
    ids = [e.pop("_ids", None) for e in entries]
    if names:
        users, groups = await names({i[0] for i in ids if i}, {i[1] for i in ids if i})
        users, groups = {"0": "root", **users}, {"0": "root", **groups}
    for e, i in zip(entries, ids):
        if i and names:
            e["owner"] = f"{users.get(i[0], i[0])}:{groups.get(i[1], i[1])}"


# Of a listing: what comes after it isn't shown, instead of the whole folder being refused (Y4-2). Together below
# MAX_OUTPUT and sshrun's limit. About 200,000 entries with names of 40 characters.
LIST_BYTES = 24 * 1024 * 1024
LINKS_BYTES = 6 * 1024 * 1024


async def list_dir(cid: str | None, root: str, path: str, run: Runner | None = None, names: Names | None = None) -> dict:
    """The folder's entries, folders first. `truncated`: there are more, which nobody has seen."""
    full = confine(root, path)
    end = _record_end()
    # "$P/" (trailing slash) makes find follow the start path when it is a symlink to a directory.
    script = (
        'P="$1"; [ -d "$P" ] || ' + _MISSING_OR_DENIED + '; [ -r "$P" ] && [ -x "$P" ] || { echo "permission denied" >&2; exit 3; }; '
        + _NEED_FIND_STAT
        + 'find "$P/" -mindepth 1 -maxdepth 1 -exec stat -c "$2" {} + 2>/dev/null | head -c "$5"; printf "@@NEXT@@%s\\n" "$4"; '
        # For symlinks, report whether the target is a directory (so the UI can navigate into it).
        'find "$P/" -mindepth 1 -maxdepth 1 -type l -exec sh -c \'for l; do [ -d "$l" ] && printf "@@LINKDIR@@%s%s\\n" "$l" "$0"; done\' "$4" {} + 2>/dev/null | head -c "$6"; true'
    )
    runner = run or (lambda cmd: _exec(cid, cmd))
    out = await run_script(runner, script, full, _FORMAT + end, "not a directory", end, str(LIST_BYTES), str(LINKS_BYTES), path=path, missing="not a directory", what="Listing the folder")
    found = []  # (its path as printed, the entry)
    link_dirs = set()
    sep = end.encode() + b"\n"
    listed, _, links = out.partition(b"@@NEXT@@" + sep)
    truncated = len(listed) >= LIST_BYTES
    if truncated:  # the last record is cut somewhere
        listed = listed[: listed.rfind(sep) + len(sep)] if sep in listed else b""
    for record in [*listed.split(sep), *links.split(sep)]:
        if record.startswith(b"@@LINKDIR@@"):
            link_dirs.add(posixpath.normpath(record[len(b"@@LINKDIR@@") :]))
        elif e := _entry(record, root):
            found.append((posixpath.normpath(record.split(_SEP, _FIELDS)[_FIELDS]), e))
    for name, e in found:
        e["linkToDir"] = e["type"] == "link" and name in link_dirs
    entries = [e for _, e in found]
    if cid is not None and full == "/" and _snapshot_routed(cid):  # Pierside's tools in the snapshot
        entries = [e for e in entries if e["name"] != ".pierside"]
    await _name_owners(entries, names)
    entries.sort(key=lambda e: (not (e["type"] == "dir" or e["linkToDir"]), e["name"].lower()))
    rel = "/" + posixpath.relpath(full, root) if full != root else "/"
    return {"path": rel, "entries": entries, **({"truncated": True} if truncated else {})}


def _snapshot_routed(cid: str) -> bool:
    from app.services import snapshot

    return snapshot.routed(cid)


def with_timeout(seconds: str) -> str:
    """Shell: sets $T to what stops a program after `seconds`, as this `timeout` takes it ("8 PROG" in GNU's and newer
    BusyBox, "-t 8 PROG" before BusyBox 1.30), or to nothing. Finding the program isn't enough: the wrong form
    runs nothing."""
    return f'T=""; if timeout 8 true 2>/dev/null; then T="timeout {seconds}"; elif timeout -t 8 true 2>/dev/null; then T="timeout -t {seconds}"; fi; '


SEARCH_LIMIT = 500  # most matches returned
SEARCH_SECONDS = 20  # where the system has `timeout`; the search is stopped there after this long
_GLOB = str.maketrans({"\\": "\\\\", "*": "\\*", "?": "\\?", "[": "\\["})


def _entry(record: bytes, root: str) -> dict | None:
    """One record of `stat -c` output (_FORMAT) as an entry (path relative to root). `unusable`: see _name."""
    parts = record.split(_SEP, _FIELDS)
    if len(parts) != _FIELDS + 1:
        return None
    ftype, size, mtime, mode, user, group, uid, gid = (p.decode("utf-8", "backslashreplace") for p in parts[:_FIELDS])
    name, usable = _name(posixpath.normpath(parts[_FIELDS]))
    user, group = uid if user == "UNKNOWN" and uid else user, gid if group == "UNKNOWN" and gid else group  # `stat`'s word for no name
    return {
        **({} if usable else {"unusable": True}),
        "name": posixpath.basename(name),
        "path": "/" + posixpath.relpath(name, root) if name != root else "/",
        "type": _TYPES.get(ftype, "other"),
        "size": int(size) if size.isdigit() else None,
        "mtime": int(mtime) if mtime.isdigit() else None,
        "mode": mode,
        "owner": f"{user}:{group}",
        "_ids": (uid, gid),  # for _name_owners, which takes it out
        "linkToDir": False,
    }


async def search_names(cid: str | None, root: str, path: str, query: str, run: Runner | None = None, names: Names | None = None) -> dict:
    """Files and folders below `path` whose name contains `query` (any case), at most SEARCH_LIMIT.
    Never looks into /proc, /sys or /dev, doesn't follow symbolic links, and leaves out what the
    user running it may not read ("skipped" says that happened)."""
    full = confine(root, path)
    if "\n" in full:  # find's output is read by lines
        raise FsError("Folders with a line break in their name can't be searched")
    query = query.strip()
    if len(query) < 2 or len(query) > 100 or "/" in query or "\0" in query:
        raise FsError("Type at least two characters of the name (without /)")
    runner = run or (lambda cmd: _exec(cid, cmd))
    # find itself prints (so it stops when `head` has enough); its exit code goes to the last line.
    # 124 (GNU) and 143 (BusyBox) are `timeout`'s "took too long".
    script = (
        'P="$1"; [ -d "$P" ] || ' + _MISSING_OR_DENIED + '; [ -r "$P" ] && [ -x "$P" ] || { echo "permission denied" >&2; exit 3; }; '
        + _NEED_FIND_STAT
        + with_timeout("$4") +
        # From "/" find prints "//proc", hence both spellings. Its complaints come along on the same
        # stream (they start with "find:", paths with "/"), which tells us when folders were skipped.
        # Names with a line break are left out: their second line would read as another path.
        '{ $T find "$P/" -mindepth 1 \\( -path /proc -o -path /sys -o -path /dev -o -path //proc -o -path //sys -o -path //dev -o -name "$6" \\) -prune -o -iname "$2" -print 2>&1; '
        'echo "@@EXIT@@$?"; } | head -n "$5"; true'
    )
    pattern = "*" + query.translate(_GLOB) + "*"
    out = await run_script(
        runner, script, full, pattern, "not a directory", str(SEARCH_SECONDS), str(SEARCH_LIMIT + 3), "*\n*", path=path, missing="not a directory", what="Searching"
    )
    found, timed_out, skipped, finished = [], False, False, False
    for line in out.split(b"\n"):
        if line.startswith(b"@@EXIT@@"):
            finished = True
            timed_out = line[len(b"@@EXIT@@") :].strip() in (b"124", b"143", b"137")
        elif not line.startswith(b"/"):
            skipped = skipped or b"Permission denied" in line
        else:
            found.append(posixpath.normpath(b"/" + line.lstrip(b"/")))
    truncated = len(found) > SEARCH_LIMIT or not finished
    found = found[:SEARCH_LIMIT]
    entries: list[dict] = []
    usable: list[str] = []
    for raw in found:
        name, ok = _name(raw)
        if ok:
            usable.append(name)
        elif e := _entry(_SEP * _FIELDS + raw, root):  # `stat` can't be given this name: listed without its details
            e.pop("_ids")
            entries.append({**e, "owner": ""})
    end = _record_end()
    for i in range(0, len(usable), 100):
        _code, stat_out, _err = await runner(["stat", "-c", _FORMAT + end, "--", *usable[i : i + 100]])
        entries += [e for e in (_entry(record, root) for record in stat_out.split(end.encode() + b"\n")) if e]
    await _name_owners(entries, names)
    rel = "/" + posixpath.relpath(full, root) if full != root else "/"
    entries.sort(key=lambda e: (e["path"].count("/"), e["path"].lower()))
    return {"path": rel, "query": query, "entries": entries, "truncated": truncated, "timedOut": timed_out, "skipped": skipped}


def version_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def read_preview(cid: str | None, root: str, path: str, run: Runner | None = None) -> dict:
    full = confine(root, path)
    # head stops early by design (more than the preview shows), so its own exit code is what counts.
    script = 'P="$1"; [ -f "$P" ] || ' + _MISSING_OR_DENIED + '; [ -r "$P" ] || { echo "permission denied" >&2; exit 3; }; stat -c %s "$P" && head -c "$2" "$P"'
    runner = run or (lambda cmd: _exec(cid, cmd))
    out = await run_script(runner, script, full, str(PREVIEW_LIMIT + 1), "not a regular file", path=path, missing="not a regular file", what="Reading the file")
    size_line, _, data = out.partition(b"\n")
    size = int(size_line) if size_line.strip().isdigit() else None
    truncated = len(data) > PREVIEW_LIMIT
    data = data[:PREVIEW_LIMIT]
    binary = b"\x00" in data[:8192]
    text = None
    if not binary:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as e:
            # A multibyte char cut at the preview limit is fine; anything else is binary.
            if truncated and e.start >= len(data) - 4:
                text = data[: e.start].decode("utf-8")
            else:
                binary = True
    # What a save must still find there (fswrite.check_version); none for what the editor can't take whole.
    version = version_of(data) if text is not None and not truncated else None
    return {"path": path, "size": size, "truncated": truncated, "binary": binary, "content": text, "version": version}


async def file_size(cid: str, root: str, path: str, run: Runner | None = None) -> int:
    """Size of a regular file (for Content-Length, so a download that stops short shows as failed)."""
    full = confine(root, path)
    script = 'P="$1"; [ -f "$P" ] || ' + _MISSING_OR_DENIED + '; [ -r "$P" ] || { echo "permission denied" >&2; exit 3; }; stat -c %s "$P"'
    runner = run or (lambda cmd: _exec(cid, cmd))
    out = await run_script(runner, script, full, "", "not a regular file", path=path, missing="not a regular file", what="Reading the file's size")
    if not out.strip().isdigit():
        raise FsError("Couldn't read the file's size", 502)
    return int(out.strip())


async def stream_file(cid: str, root: str, path: str) -> AsyncIterator[bytes]:
    from app.services import debughelper, snapshot
    from app.services.helper import lease

    full = confine(root, path)
    if snapshot.routed(cid):  # see _exec; the snapshot is kept while the download runs
        sid = snapshot.files_sid(cid)
        if sid is None:
            raise FsError("Pierside's snapshot of this container has gone; try again", 409)
        async with lease(sid, "download"):
            async for chunk in _cat(sid, [snapshot.BUSYBOX, "cat", full], "0", [snapshot.NO_PATH]):
                yield chunk
        return
    if debughelper.routed(cid):  # see _exec; the helper is kept while the download runs
        hid = debughelper.helper_of(cid)
        if hid is None:
            raise FsError("Pierside's helper for this container has gone; try again", 409)
        async with lease(hid, "download"):
            async for chunk in _cat(hid, debughelper.chrooted(["cat", full]), "0", [debughelper.NO_PATH]):
                yield chunk
        return
    async for chunk in _cat(cid, ["cat", full], "", None):
        yield chunk


async def _cat(cid: str, cmd: list[str], user: str, env: list[str] | None) -> AsyncIterator[bytes]:
    c = get_docker().containers.container(cid)
    exe = await c.exec(cmd, stdout=True, stderr=False, stdin=False, tty=False, user=user, environment=env)
    async with exe.start(detach=False) as stream:
        while True:
            msg = await stream.read_out()
            if msg is None:
                break
            yield msg.data


async def at_most(chunks: AsyncIterator[bytes], size: int) -> AsyncIterator[bytes]:
    """The first `size` bytes of a stream. A download announces the file's size (Content-Length) before
    reading it; a file that grows meanwhile (a log being written) would otherwise send more than
    announced, which fails the whole download. A file that turns out shorter still fails, as it should."""
    left = size
    async for chunk in chunks:
        if left <= 0:
            break
        yield chunk[:left]
        left -= len(chunk)


__all__ = ["FsError", "list_dir", "read_preview", "stream_file", "file_size", "at_most", "confine", "aiodocker"]
