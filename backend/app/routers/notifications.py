"""The notification center (services/notifications.py): the list, read / unread, and the alert mutes."""

from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.notifications import TOAST_FOLD_S, notifications

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("")
async def list_notifications():
    return notifications.public()


class Link(BaseModel):
    route: list[str] = Field(max_length=8)
    engineId: str | None = None
    name: str | None = None


class NewEntry(BaseModel):
    """One the UI made: a toast, or the end of a run it did itself (local Compose)."""

    source: Literal["toast", "job"]
    severity: Literal["error", "warning", "info", "success"]
    title: str = Field("", max_length=1000)
    text: str = Field("", max_length=20000)  # cut to TEXT_MAX when stored
    engineId: str | None = Field(None, max_length=200)
    link: Link | None = None
    read: bool = False


class NewEntries(BaseModel):
    items: list[NewEntry] = Field(max_length=50)


@router.post("")
async def add_notifications(body: NewEntries):
    out = []
    for e in body.items:
        link = e.link.model_dump(exclude_none=True) if e.link else None
        if link and e.engineId and not link.get("engineId"):
            link["engineId"] = e.engineId  # opened later on another engine, it switches back first
        if link and any(len(p) > 300 for p in link["route"]):
            raise HTTPException(400, "Link too long")
        # The same toast again soon after folds into the one before.
        key = f"toast:{e.severity}:{e.text}"[:600] if e.source == "toast" else None
        title = e.title or {"error": "Error", "warning": "Warning", "info": "Note", "success": "Done"}[e.severity]
        entry = notifications.add(e.source, e.severity, title, e.text, engine_id=e.engineId, link=link, key=key, fold_within=TOAST_FOLD_S, read=e.read)
        out.append(entry["id"])
    return {"ids": out}


class Mark(BaseModel):
    ids: list[str] | None = None
    refs: list[str] | None = None  # e.g. "imagecopy:<job id>": the dialog showed that job's end
    all: bool = False
    read: bool = True


@router.post("/read")
async def mark(body: Mark):
    n = notifications.mark(body.ids, all_=body.all, read=body.read, refs=body.refs)
    return {"changed": n, "unread": notifications.unread()}


@router.delete("/{nid}")
async def remove(nid: str):
    if not notifications.remove(nid):
        raise HTTPException(404, "No such notification")
    return {"ok": True}


@router.delete("")
async def clear(read: bool = False):
    """Clear all, or (read=true) only the ones already read."""
    return {"removed": notifications.clear(read_only=read)}


@router.get("/settings")
async def get_settings():
    return notifications.settings()


class Settings(BaseModel):
    mutes: dict[str, float] | None = None  # replaces the list (seconds since the epoch)
    addMutes: dict[str, float] | None = None  # added to it
    removeMutes: list[str] | None = None  # taken out of it: another window's mutes stay
    pausedUntil: float | None = None  # 0 resumes


@router.put("/settings")
async def put_settings(body: Settings):
    for d in (body.mutes, body.addMutes):
        if d is not None and (len(d) > 500 or any(len(k) > 500 for k in d)):
            raise HTTPException(400, "Too many or too long mutes")
    return notifications.set_settings(body.mutes, body.pausedUntil, body.addMutes, body.removeMutes)
