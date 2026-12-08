"""One-time download links: `GET /downloads/<ticket>` without the session token.

A download the browser saves while it streams (a volume backup of many GB) can't be a fetch into
memory: the UI loads the address in a hidden frame instead, and the host keeps that address in its
download list. So the address carries a ticket, not the session token: issued by a request that had
the token, good for one use within TICKET_S, for the engine that was active when it was issued.
"""

import secrets
import time

TICKET_S = 60

_tickets: dict[str, tuple[float, str, dict]] = {}  # ticket -> (expires, kind, params)


def issue(kind: str, **params) -> str:
    now = time.monotonic()
    for t, (expires, _k, _p) in list(_tickets.items()):
        if expires < now:
            _tickets.pop(t, None)
    ticket = secrets.token_urlsafe(24)
    _tickets[ticket] = (now + TICKET_S, kind, params)
    return ticket


def redeem(ticket: str) -> tuple[str, dict] | None:
    """(kind, params), once; None for an unknown, used or expired ticket."""
    entry = _tickets.pop(ticket, None)
    if entry is None or entry[0] < time.monotonic():
        return None
    return entry[1], entry[2]
