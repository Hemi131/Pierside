"""`GET /downloads/<ticket>`: a one-time download link (services/downloads.py). The guard lets it through
without the session token; the ticket is the permission."""

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from app.routers import volumes
from app.services import downloads

router = APIRouter(prefix="/downloads", tags=["downloads"])


@router.get("/{ticket}")
async def download(ticket: str):
    found = downloads.redeem(ticket)
    if found is None:
        return PlainTextResponse("This download link was used already or has expired. Start the download again in Pierside.", 404)
    kind, params = found
    if kind == "volume-backup":
        return await volumes.backup_volume(**params)
    return PlainTextResponse("Unknown download", 404)
