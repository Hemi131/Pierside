"""One-time download links: `GET /downloads/<ticket>` without the session token.

A download the browser saves while it streams (a volume backup of many GB) can't be a fetch into
memory: the UI loads the address in a hidden frame instead, and the host keeps that address in its
download list. So the address carries a ticket, not the session token: issued by a request that had
the token, good for one use within TICKET_S, for the engine that was active when it was issued.

The frame can't tell the page what became of it, so each download has a state the page asks for by an id
of its own (never the ticket, which is written down in the host's list): `GET /download-state/<id>`.
"""

import secrets
import time

TICKET_S = 60

ASKED_S = 15  # the host asks for the address at once, or it doesn't save downloads from a frame
STATE_KEEP_S = 24 * 3600  # a big volume's download can take hours


class Download:
    """What became of one: `waiting` for the host to ask for it, `preparing`, `started` (data is on its
    way), then `done` or `failed` (`error` says why)."""

    def __init__(self) -> None:
        self.id = secrets.token_hex(8)
        self.made = time.monotonic()
        self.state = "waiting"
        self.error: str | None = None

    def to(self, state: str, error: str | None = None) -> None:
        if self.state not in ("done", "failed"):
            self.state, self.error = state, error


_tickets: dict[str, tuple[float, str, dict, Download]] = {}  # ticket -> (expires, kind, params, state)
_downloads: dict[str, Download] = {}  # by id


def issue(kind: str, **params) -> tuple[str, str]:
    """(ticket, id of its state)"""
    now = time.monotonic()
    for t, (expires, _k, _p, _d) in list(_tickets.items()):
        if expires < now:
            _tickets.pop(t, None)
    for d in list(_downloads.values()):
        if now - d.made > STATE_KEEP_S:
            _downloads.pop(d.id, None)
    ticket, download = secrets.token_urlsafe(24), Download()
    _tickets[ticket] = (now + TICKET_S, kind, params, download)
    _downloads[download.id] = download
    return ticket, download.id


def redeem(ticket: str) -> tuple[str, dict, Download] | None:
    """(kind, params, state), once; None for an unknown, used or expired ticket."""
    entry = _tickets.pop(ticket, None)
    if entry is None or entry[0] < time.monotonic():
        return None
    entry[3].to("preparing")
    return entry[1], entry[2], entry[3]


def state(download_id: str) -> dict | None:
    d = _downloads.get(download_id)
    if d is None:
        return None
    if d.state == "waiting" and time.monotonic() - d.made > ASKED_S:
        return {"state": "failed", "error": "The download didn't begin."}
    return {"state": d.state, "error": d.error}
