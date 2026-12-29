"""Standalone window: the UI served by the backend itself (http://127.0.0.1:<published port>/app/).

Rancher Desktop embeds the extension next to its own navigation, which an extension can't hide.
"Open in separate window" opens the same UI in the user's browser instead. To avoid putting the
session token into a URL (browser history), the extension asks for a one-time ticket over the
token-authenticated vm.service path, the browser page redeems it once for the token, then drops it
from the URL.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import time

from fastapi import APIRouter, HTTPException, Query, Request

from app.config import WS_TOKEN, public_port
from app.services import hostenv, selfport
from app.services.engines import DATA_DIR
from app.services.store import read_json, write_json

router = APIRouter(prefix="/standalone", tags=["standalone"])

TICKET_TTL_S = 60
MAX_REDEEM_BYTES = 1024
_tickets: dict[str, float] = {}  # ticket -> expiry (monotonic)


def _prune() -> None:
    now = time.monotonic()
    for t, exp in list(_tickets.items()):
        if exp < now:
            _tickets.pop(t, None)


@router.post("/ticket")
async def create_ticket():
    """Requires the session token like every other endpoint (see security.py)."""
    _prune()
    ticket = secrets.token_urlsafe(24)
    _tickets[ticket] = time.monotonic() + TICKET_TTL_S
    # 127.0.0.1, not localhost: a browser tries [::1] first, where the port isn't published and any
    # other program (or a container with host networking) can listen.
    return {"url": f"http://127.0.0.1:{public_port()}/app/?ticket={ticket}", "expiresIn": TICKET_TTL_S}


@router.get("/proof")
async def proof(nonce: str = Query(pattern=r"^[0-9a-f]{32,128}$")):
    """That this is the backend that has the session token, asked by the app and the window before they send
    it (backend.rs `identify`, ui/src/host/proof.ts): another program can be on the port. No token needed
    (security.py). `portProof` names the port this backend is published on, by its own knowledge and never by
    the request: a program on an old port that passes the question on gets the answer for another port.
    `proof` is for the clients of 2.8.0, which know no other."""
    if not public_port():
        await selfport.discover_public_port()
    if not public_port():
        raise HTTPException(503, "Pierside doesn't know the port it is published on yet.")

    def tag(what: str) -> str:
        return hmac.new(WS_TOKEN.encode(), f"pierside-proof:{what}".encode(), hashlib.sha256).hexdigest()

    return {"proof": tag(nonce), "portProof": tag(f"{public_port()}:{nonce}")}


# ---- the separate window's view settings ------------------------------------------------------
# Rancher's view keeps its settings (sidebar, filters, column widths, ...) in its browser storage.
# The separate window can't: its address includes the backend's host port, which Docker picks anew
# when the backend container is recreated, and browser storage is per address. So its settings live
# here instead, in their own file: still separate from Rancher's view, but they survive that.

log = logging.getLogger("pierside.standalone")
PREFS_FILE = os.path.join(DATA_DIR, "window-prefs.json")
MAX_PREFS_BYTES = 256 * 1024


@router.get("/prefs")
async def get_prefs():
    return read_json(PREFS_FILE, dict, {})


@router.put("/prefs")
async def put_prefs(prefs: dict):
    """The settings a window changed; the others stay, since another window may have changed those."""
    data = json.dumps({**read_json(PREFS_FILE, dict, {}), **prefs})
    if len(data) > MAX_PREFS_BYTES:
        raise HTTPException(413, "Too many settings")
    write_json(PREFS_FILE, data)  # already serialised (its size was checked)
    return {"ok": True}


@router.post("/redeem")
async def redeem_ticket(request: Request):
    """Exchange a one-time ticket for the session token (allowed without a token on the tcp door, see
    security.py). Read by hand, as anyone who reaches that door can send a body of any size."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REDEEM_BYTES:
            raise HTTPException(413, "That isn't a ticket")
    try:
        ticket = json.loads(body)["ticket"]
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HTTPException(400, "That isn't a ticket") from None
    _prune()
    exp = _tickets.pop(ticket, None) if isinstance(ticket, str) else None
    if exp is None:
        raise HTTPException(403, f"This link has expired or was already used. Open the window again from {hostenv.phrase('openFrom')}.")
    return {"token": WS_TOKEN, "port": public_port()}
