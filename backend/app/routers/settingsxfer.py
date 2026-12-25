"""Export and import of Pierside's settings (services/settingsxfer.py). The file is small JSON, so it
travels as an ordinary request body both ways; the UI saves and reads it."""

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import settingsxfer
from app.services.hub import hub

router = APIRouter(prefix="/settings-transfer", tags=["settings"])


def _err(e: settingsxfer.TransferError) -> HTTPException:
    if isinstance(e, settingsxfer.BadPassword):
        return HTTPException(403, {"message": str(e), "badPassword": True})
    return HTTPException(400, str(e))


@router.get("/sections")
async def sections():
    return {"sections": settingsxfer.counts(), "fresh": settingsxfer.fresh()}


class ExportBody(BaseModel):
    sections: list[str] = Field(max_length=20)
    password: str | None = Field(None, max_length=1000)  # given: SSH keys and passwords go in, encrypted
    viewPrefs: dict[str, Any] | None = None


@router.post("/export")
async def export(body: ExportBody):
    try:
        return settingsxfer.export(body.sections, body.password, body.viewPrefs)
    except settingsxfer.TransferError as e:
        raise _err(e)


class PreviewBody(BaseModel):
    file: Any
    password: str | None = Field(None, max_length=1000)
    sections: list[str] | None = Field(None, max_length=20)


@router.post("/preview")
async def preview(body: PreviewBody):
    try:
        return settingsxfer.preview(body.file, body.password, body.sections)
    except settingsxfer.TransferError as e:
        raise _err(e)


class ImportBody(PreviewBody):
    sections: list[str] = Field(max_length=20)
    replace: list[str] = Field(default_factory=list, max_length=5000)  # conflict keys the user chose to replace
    addressesChecked: bool = False  # the user compared the SSH engines' addresses (preview: checkAddresses)


@router.post("/import")
async def run_import(body: ImportBody):
    try:
        result = await settingsxfer.run_import(body.file, body.password, body.sections, body.replace, body.addressesChecked)
    except settingsxfer.TransferError as e:
        raise _err(e)
    hub.refresh_engine_meta()  # the local engine's colour may have come with it
    return result
