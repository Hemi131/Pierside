"""`GET /downloads/<ticket>`: a one-time download link (services/downloads.py). The guard lets it through
without the session token; the ticket is the permission."""

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from app.routers import volumes
from app.services import downloads

router = APIRouter(prefix="/downloads", tags=["downloads"])
states = APIRouter(prefix="/download-state", tags=["downloads"])  # these need the session token


@router.get("/{ticket}")
async def download(ticket: str):
    found = downloads.redeem(ticket)
    if found is None:
        return PlainTextResponse("This download link was used already or has expired. Start the download again in Pierside.", 404)
    kind, params, state = found
    if kind == "volume-backup":
        return await volumes.linked_backup(state, **params)
    return PlainTextResponse("Unknown download", 404)


@states.get("/{download_id}")
async def download_state(download_id: str):
    """What became of a download: {state: waiting | preparing | started | done | failed, error}."""
    found = downloads.state(download_id)
    if found is None:
        raise HTTPException(404, "Pierside doesn't know this download any more")
    return found
