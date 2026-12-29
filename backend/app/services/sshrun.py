"""One command on a server over SSH, with limits.

asyncssh's own `conn.run` leaves its channel, and what runs in it, open when it is cancelled (a time
limit) and keeps any amount of output. A server allows about ten sessions per connection (OpenSSH's
MaxSessions), so a few of those block everything else on it. Here the channel is always closed.
"""

import asyncio

from app.lazy import asyncssh

MAX_BYTES = 32 * 1024 * 1024


class TooMuch(Exception):
    """The command wrote more than `limit` bytes."""


async def run(conn, command: str, data: bytes | None = None, seconds: float | None = 60, limit: int = MAX_BYTES, kill: bool = True) -> tuple[int | None, bytes, bytes]:
    """(exit code or None, stdout, stderr). Raises TimeoutError and TooMuch.
    `seconds` None: no time limit (the connection's keepalive ends it when the server is gone).
    Cut off, the command is killed: closing its channel alone leaves one that writes nothing running, and OpenSSH
    counts its session until it ends. `kill=False` for one that changes something and must tidy up after itself."""
    left = [limit]

    async def read(stream) -> bytes:
        out = bytearray()
        while chunk := await stream.read(65536):
            left[0] -= len(chunk)
            if left[0] < 0:
                raise TooMuch(f"more than {limit // (1024 * 1024)} MB of output")
            out += chunk
        return bytes(out)

    proc = None
    readers: list[asyncio.Task] = []
    try:
        async with asyncio.timeout(seconds):
            proc = await conn.create_process(command, encoding=None)
            try:
                if data:
                    proc.stdin.write(data)
                proc.stdin.write_eof()
            except OSError:
                pass  # it ended without reading; its code and stderr say why
            readers = [asyncio.ensure_future(read(proc.stdout)), asyncio.ensure_future(read(proc.stderr))]
            out, err = await asyncio.gather(*readers)
            await proc.wait_closed()
        return proc.exit_status, out, err
    finally:
        for r in readers:
            r.cancel()
        if proc is not None:
            if kill and proc.exit_status is None:
                stop(proc)
            proc.close()


def stop(proc) -> None:
    try:
        proc.kill()
    except (OSError, asyncssh.Error):
        pass  # it, or the connection, has ended
