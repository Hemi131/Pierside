"""Container log streaming with multiplex demuxing, line assembly and restart-following."""

import asyncio
import calendar
import logging
import re
import struct
import time
from collections.abc import AsyncIterator
from typing import NotRequired, TypedDict

import aiodocker
import aiohttp

from app.services.docker_client import get_docker, query_json, STREAM_TIMEOUT

def transient(e: BaseException) -> bool:
    """A failure that passes: the stream is reopened from where it was (an SSH channel drop, a reset,
    an engine briefly unreachable, which aiodocker reports as status 900, or a gateway error)."""
    if isinstance(e, aiodocker.DockerError):
        # Not every 5xx: 501 "logging driver does not support reading" (--log-driver none, remote
        # drivers) is permanent and must show as an error, not reopen every second.
        return e.status in (900, 502, 503, 504)
    return isinstance(e, (aiohttp.ClientError, asyncio.TimeoutError, OSError))

log = logging.getLogger("pierside.logs")

STREAMS = {0: "stdin", 1: "stdout", 2: "stderr"}
MAX_LINE = 64 * 1024  # force-split pathological lines without newlines
PIECE = 16 * 1024  # Docker keeps a longer line in pieces of this size, each with the line's timestamp


class LogLine(TypedDict):
    t: str  # RFC3339Nano timestamp from the engine
    k: int  # sort key: ns since epoch
    s: str  # stdout | stderr
    m: str  # message (may contain ANSI escapes)
    size: NotRequired[int]  # bytes of the whole line, from an assembler with `most`


def ts_key(ts: str) -> int:
    """RFC3339Nano ('2026-09-24T18:32:19.843247697Z') -> ns since epoch. Tolerates missing fraction."""
    try:
        main, _, frac = ts.rstrip("Z").partition(".")
        # Docker always reports UTC ('Z'); strip any offset defensively.
        main = main[:19]
        secs = calendar.timegm(time.strptime(main, "%Y-%m-%dT%H:%M:%S"))
        ns = int((frac.rstrip("Z")[:9]).ljust(9, "0")) if frac else 0
        return secs * 1_000_000_000 + ns
    except Exception:
        return 0


# How a log message starts with timestamps=1, and with details=1 (Swarm services) after it.
_STAMP = re.compile(rb"(\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)) (com\.docker\.swarm\.[^ ]* )?")
_DETAILS = b"com.docker.swarm."
_STAMP_ROOM = 4096  # more than a stamp with its details needs


class _Open:
    """The line a stream is in the middle of."""

    __slots__ = ("stamp", "t", "k", "details", "body", "size", "rest")

    def __init__(self) -> None:
        self.rest = b""  # received, not taken apart yet
        self.close()

    def close(self) -> None:
        self.stamp: bytes | None = None  # None: the line hasn't started
        self.t, self.k, self.details = "", 0, ""
        self.body = bytearray()
        self.size = 0  # of the message so far, with what was sent on already


class _LineAssembler:
    """Bytes of a log -> lines.

    Docker keeps a message as pieces of 16 KB and puts the same timestamp (with the same details) before
    each: those in the middle of a line are taken out, only at that place and only when they are exactly
    the line's own, so that nothing a container prints is lost. A line over MAX_LINE is cut; its rest
    keeps the time of its start, by which merged logs sort. With `most`, a line over that many bytes
    ends there instead, and each line has its whole `size`."""

    def __init__(self, most: int | None = None) -> None:
        self.open: dict[str, _Open] = {}
        self.most = most

    def whole(self, stream: str, data: bytes) -> LogLine | None:
        """The quick way for a frame that is one short line, as nearly all are; None: `feed` has to take it."""
        o = self.open.get(stream)
        if self.most is None or len(data) > PIECE or (o and (o.stamp is not None or o.rest)) or data.find(b"\n") != len(data) - 1:
            return None
        m = _STAMP.match(data)
        if not m:
            return None
        t = m[1].decode()
        # `k` (for sorting) is left out: the assistant's tools sort by the time itself.
        return {"t": t, "k": 0, "s": stream, "m": data[m.start(2) if m[2] else m.end() : -1].decode("utf-8", "replace").rstrip("\r"), "size": len(data) - m.end() - 1}

    def feed(self, stream: str, data: bytes, framed: bool = False) -> list[LogLine]:
        """`framed`: `data` is one whole message (or piece), as without a TTY."""
        o = self.open.setdefault(stream, _Open())
        out: list[LogLine] = []
        if framed and o.stamp is not None and not (o.size % PIECE == 0 and data.startswith(o.stamp)) and _STAMP.match(data):
            self._end(stream, o, out)  # the line before ended without \n (the container did)
        buf, at = o.rest + data, 0
        while at < len(buf):
            if o.stamp is None:
                m = _STAMP.match(buf, at)
                if not framed and buf.find(b"\n", at) < 0 and len(buf) - at < _STAMP_ROOM and self._cut_off(m, buf, at):
                    break
                if m:
                    o.stamp, o.t, o.details = m[0], m[1].decode(), (m[2] or b"").decode("utf-8", "replace")
                    o.k = ts_key(o.t)
                    at = m.end()
                else:
                    o.stamp = b""
            elif o.stamp and o.size and o.size % PIECE == 0:
                here = buf[at : at + len(o.stamp)]
                if here == o.stamp:
                    at += len(o.stamp)
                elif o.stamp.startswith(here):  # it may come with the next chunk
                    break
            # Up to the end of the line, or to the next place where Docker splits.
            upto = at + PIECE - o.size % PIECE
            nl = buf.find(b"\n", at, upto)
            part = buf[at : nl if nl >= 0 else upto]
            if self.most is None and len(o.body) + len(part) > MAX_LINE:
                out.append(self._line(stream, o))
                o.body.clear()
            o.body += part if self.most is None else part[: max(0, self.most - len(o.body))]
            o.size += len(part)
            at += len(part)
            if nl >= 0:
                at += 1
                self._end(stream, o, out)
        o.rest = buf[at:]
        return out

    @staticmethod
    def _cut_off(m: re.Match | None, buf: bytes, at: int) -> bool:
        """The line's start isn't all there yet."""
        if not m:
            return len(buf) - at < 40
        after = buf[m.end() : m.end() + len(_DETAILS)]
        return m[2] is None and _DETAILS.startswith(after)

    def _line(self, stream: str, o: _Open) -> LogLine:
        line: LogLine = {"t": o.t, "k": o.k, "s": stream, "m": o.details + o.body.decode("utf-8", "replace").rstrip("\r")}
        if self.most is not None:
            line["size"] = o.size
        return line

    def _end(self, stream: str, o: _Open, out: list[LogLine]) -> None:
        out.append(self._line(stream, o))
        o.close()

    def flush(self) -> list[LogLine]:
        out: list[LogLine] = []
        for stream, o in self.open.items():
            if o.stamp is None and o.rest:
                m = _STAMP.match(o.rest)
                o.stamp, o.t = b"", m[1].decode() if m else ""
                o.k = ts_key(o.t) if m else 0
                o.body += o.rest[m.end() :] if m else o.rest
                o.size = len(o.body)
            if o.stamp is not None:
                self._end(stream, o, out)
        self.open.clear()
        return out


async def raw_log_lines(cid: str, tty: bool, params: dict, path: str | None = None) -> AsyncIterator[list[LogLine]]:
    """Stream + demux + assemble lines from a logs endpoint (containers/{id}/logs by default)."""
    asm = _LineAssembler()
    async with get_docker()._query(path or f"containers/{cid}/logs", params=params, timeout=STREAM_TIMEOUT) as resp:
        if tty:
            async for chunk in resp.content.iter_any():
                lines = asm.feed("stdout", chunk)
                if lines:
                    yield lines
        else:
            # Multiplexed: [stream(1) 0 0 0 size(4, BE)] + payload, frames can span chunks.
            pending = b""
            async for chunk in resp.content.iter_any():
                pending += chunk
                lines: list[LogLine] = []
                while len(pending) >= 8:
                    stype, size = pending[0], struct.unpack(">I", pending[4:8])[0]
                    if len(pending) < 8 + size:
                        break
                    payload, pending = pending[8 : 8 + size], pending[8 + size :]
                    lines.extend(asm.feed(STREAMS.get(stype, "stdout"), payload, framed=True))
                if lines:
                    yield lines
    tail = asm.flush()
    if tail:
        yield tail


async def follow_container_logs(
    cid: str, *, tail: str = "1000", on_status=None, follow_restarts: bool = True
) -> AsyncIterator[list[LogLine]]:
    """Yield batches of log lines. When the container stops, wait for it to start again and
    resume from the last seen timestamp (deduplicated), so restarts don't break the view."""
    last_key = 0
    first = True
    # After a reopen, lines up to `seen` came with the previous stream already. Within one stream nothing
    # is dropped: stdout and stderr are timestamped separately, so their lines can arrive slightly out of
    # timestamp order, and a "newer than the last line" filter would lose some of them.
    seen = 0
    while True:
        try:
            info = await query_json(f"containers/{cid}/json")
        except Exception as e:
            if isinstance(e, aiodocker.DockerError) and e.status == 404:
                if on_status:
                    await on_status("removed")
                return
            if not transient(e):
                raise
            await asyncio.sleep(2.0)  # the engine is briefly unreachable: ask again
            continue
        tty = bool((info.get("Config") or {}).get("Tty"))
        running = (info.get("State") or {}).get("Running", False)
        params = {"follow": "1", "stdout": "1", "stderr": "1", "timestamps": "1"}
        if first:
            params["tail"] = tail
        else:
            # `since` is inclusive at 1 s granularity in practice; filter duplicates by key below.
            params["since"] = f"{last_key // 1_000_000_000}.{last_key % 1_000_000_000:09d}"
            seen = last_key
        if on_status:
            await on_status("streaming" if running else "stopped")
        try:
            async for batch in raw_log_lines(cid, tty, params):
                if seen:
                    batch = [l for l in batch if l["k"] > seen or l["k"] == 0]
                if batch:
                    last_key = max(last_key, max(l["k"] for l in batch))
                    yield batch
        except Exception as e:
            if not transient(e):
                raise
            # The stream broke, not the container: reopen from the last line (not the whole tail again).
            log.info("log stream of %s broke (%s); reopening", cid[:12], e)
            first = first and last_key == 0
            await asyncio.sleep(1.0)
            continue
        first = False
        if not follow_restarts:
            return
        # Stream ended: container stopped (or removed). Wait for a restart.
        if on_status:
            await on_status("stopped")
        while True:
            await asyncio.sleep(1.0)
            try:
                info = await query_json(f"containers/{cid}/json")
            except Exception as e:
                if isinstance(e, aiodocker.DockerError) and e.status == 404:
                    if on_status:
                        await on_status("removed")
                    return
                if not transient(e):
                    raise
                continue  # one failed look isn't a removed container
            if (info.get("State") or {}).get("Running"):
                break
