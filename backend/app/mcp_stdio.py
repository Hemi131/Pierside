"""stdio transport for the MCP server: `docker exec -i <pierside backend> python -m app.mcp_stdio`.

MCP clients such as Claude Code start this process and exchange newline-delimited JSON-RPC messages
with it. Each message is forwarded to the backend's own /mcp endpoint inside this container.
Running here instead of talking to the backend's host port keeps a client's configuration valid when
that port changes, and lets the backend recognise the caller as local.

The bridge also announces `notifications/tools/list_changed` to the client when the tools this
connection may use change (the user edited its permissions, or Pierside was updated): every answer
from the backend carries a fingerprint of the tool list, and a quiet ping every 30 seconds keeps it
current between calls.

Two ways to say which connection this is:
  * `--profile <id>`: no secret; the user allows the session in Pierside's UI;
  * PIERSIDE_MCP_TOKEN: a token-mode connection, for unattended use.

`--structured` asks for structured results: each tool's outputSchema in the tool list and its data as
`structuredContent` in its results. Off by default, because Claude Code then shows the model the
structured data instead of the text, which reads worse.

When the client cancels a call (`notifications/cancelled`), or goes away (its end of stdin closes), the
bridge closes its connection to the backend, which then ends a script and an open question
(routers/mcp.py, `_Client`).
"""

import http.client
import json
import os
import queue
import secrets
import socket
import sys
import threading
import time

from app.config import TCP_PORT

POLL_S = 30
# How long the bridge waits for the backend's answer to one message. A call answers within
# mcp_invoke.CALL_S (waiting for the user's approval included), a script within mcp_scripts.WALL_S;
# both must stay below this.
HTTP_TIMEOUT_S = 300
END_S = 3  # after the end of stdin, for what was sent before it: a short call piped in gets its answer
_lock = threading.Lock()  # one writer to stdout at a time
_busy = threading.Lock()  # held while the client's own message is at the backend
_state = {"tools": None}  # fingerprint of the tool list as of the last answer


class Cancelled(Exception):
    pass


class Message:
    """One message of the client's, waiting or at the backend."""

    def __init__(self, line: bytes) -> None:
        self.line = line
        self.broken = False  # not JSON, not UTF-8, or nested deeper than Python reads
        try:
            self.msg = json.loads(line)
        except (ValueError, RecursionError):
            self.msg, self.broken = None, True
        self.cancelled = False
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
            if self._sock is not None:
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)  # wakes the thread that waits for the answer
                except OSError:
                    pass  # answered at this moment

    def sent_through(self, sock: socket.socket | None) -> None:
        with self._lock:
            if self.cancelled and sock is not None:
                raise Cancelled
            self._sock = sock


def _post(auth: dict, line: bytes, message: Message | None = None) -> tuple[int, bytes]:
    """OSError when the backend can't be reached or drops the connection, Cancelled when `message` was."""
    conn = http.client.HTTPConnection("127.0.0.1", TCP_PORT, timeout=HTTP_TIMEOUT_S)
    try:
        conn.connect()
        if message is not None:
            message.sent_through(conn.sock)
        conn.request("POST", "/mcp", line, {"Content-Type": "application/json", "Accept": "application/json", "Connection": "close", **auth})
        resp = conn.getresponse()
        status, body, tools = resp.status, resp.read(), resp.headers.get("X-Pierside-Tools")
    except (OSError, http.client.HTTPException) as e:
        if message is not None and message.cancelled:
            raise Cancelled from None
        raise e if isinstance(e, OSError) else OSError(f"{type(e).__name__}: {e}") from None
    finally:
        if message is not None:
            message.sent_through(None)
        conn.close()
    if message is not None and message.cancelled:
        raise Cancelled
    _note_tools(tools)
    return status, body


def _write(data: bytes) -> None:
    with _lock:
        sys.stdout.buffer.write(data + b"\n")
        sys.stdout.buffer.flush()


def _note_tools(fingerprint: str | None) -> None:
    if not fingerprint:
        return
    known = _state["tools"]
    _state["tools"] = fingerprint
    if known is not None and known != fingerprint:
        _announce()


def _announce() -> None:
    _write(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}).encode())


def _poll(auth: dict) -> None:
    """Between calls, notice a changed tool list too (a ping needs no approval)."""
    ping = json.dumps({"jsonrpc": "2.0", "id": "pierside-tools-check", "method": "ping"}).encode()
    while True:
        threading.Event().wait(POLL_S)
        # Not while a call of the client's is under way: its answer carries the fingerprint anyway,
        # and a check that started before it could report the older list after it.
        if not _busy.acquire(blocking=False):
            continue
        try:
            _post(auth, ping)
        except OSError:
            pass
        finally:
            _busy.release()


def _failure(line: bytes, message: str) -> bytes | None:
    """A JSON-RPC error for a request that couldn't be forwarded (notifications get no answer)."""
    try:
        msg = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(msg, dict) or "id" not in msg:
        return None
    return json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": message}}).encode()


class Inbox:
    """What the client sent, read by a thread of its own: a cancellation counts while a call is at the backend."""

    def __init__(self) -> None:
        self._queue: queue.Queue[Message | None] = queue.Queue()
        self._open: list[Message] = []  # waiting or at the backend
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in sys.stdin.buffer:
            if not (line := line.strip()):
                continue
            message = Message(line)
            if isinstance(message.msg, dict) and message.msg.get("method") == "notifications/cancelled":
                params = message.msg.get("params")
                self._cancel(json.dumps(params.get("requestId") if isinstance(params, dict) else None))
                continue
            with self._lock:
                self._open.append(message)
            self._queue.put(message)
        self._queue.put(None)
        time.sleep(END_S)
        self._cancel(None)

    def _cancel(self, request_id: str | None) -> None:
        """The request with this id (as JSON: 1 isn't "1"), or everything."""
        with self._lock:
            for m in self._open:
                if request_id is None or (isinstance(m.msg, dict) and "id" in m.msg and json.dumps(m.msg["id"]) == request_id):
                    m.cancel()

    def __iter__(self):
        while (message := self._queue.get()) is not None:
            try:
                if not message.cancelled:
                    yield message
            finally:
                with self._lock:
                    self._open.remove(message)


def main() -> None:
    token = os.environ.get("PIERSIDE_MCP_TOKEN", "")
    profile = sys.argv[sys.argv.index("--profile") + 1] if "--profile" in sys.argv[1:-1] else ""
    if token:
        auth = {"Authorization": f"Bearer {token}"}
    else:
        # One id per run of this process = one session the user approves.
        auth = {"X-Pierside-Profile": profile, "X-Pierside-Session": secrets.token_hex(16)}
    if "--structured" in sys.argv[1:]:
        auth["X-Pierside-Structured"] = "1"  # on every request, the pings too: the tool list's fingerprint depends on it
    threading.Thread(target=_poll, args=(auth,), daemon=True).start()
    for message in Inbox():
        line = message.line
        if message.broken:  # which request it was can't be told
            _write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: a message that isn't JSON in UTF-8, or is nested too deeply"}}).encode())
            continue
        try:
            with _busy:
                status, body = _post(auth, line, message)
        except Cancelled:
            continue  # the client wants no answer any more
        except TimeoutError:  # socket.timeout too; before OSError, of which it is one
            status, body = -1, b""
        except OSError as e:
            status, body = 0, str(e).encode()
        if b'"notifications/initialized"' in line:
            # A client that reconnects may go on with the tool list it had before (Claude Code does,
            # when the reconnect happens on a tool call), and that list was for another session.
            # Have it ask again; for a client that lists anyway this costs one more request.
            _announce()
        if status == 200:
            answer = body.replace(b"\n", b" ")
        elif status == 202:
            continue
        elif status == 401:
            answer = _failure(line, "Pierside refused this connection: it was removed or switched off, or its access token was replaced. Copy the connection command again from Pierside's AI access page.")
        elif status == -1:
            answer = _failure(
                line,
                f"Pierside didn't answer within {HTTP_TIMEOUT_S} seconds. What was asked may still be going on there: "
                "check its state (e.g. list_containers, list_images) before trying again.",
            )
        else:
            answer = _failure(line, f"Pierside's backend answered {status or 'nothing'}: {body[:200].decode('utf-8', 'replace')}")
        if answer:
            _write(answer)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:  # the client stopped reading
        pass
    os._exit(0)  # the threads may still wait for stdin or the backend; every answer was flushed
