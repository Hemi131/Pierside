"""Image update checks (services/imageupdates.py): the active engine's result and the switch."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services import imageupdates
from app.services.docker_client import get_docker
from app.services.engines import engines

router = APIRouter(prefix="/image-updates", tags=["image-updates"])

CHECK_NOW_LOGIN_WAIT_S = 5  # a private image's registry: how long Check now waits for the engine's login


class Settings(BaseModel):
    enabled: bool


def _answer(engine_id: str) -> dict:
    return {"enabled": imageupdates.enabled(), "engineId": engine_id, **imageupdates.result(engine_id)}


@router.get("")
async def image_updates(engine: str | None = None):
    """Each running container's status (state update | pulled | current | pinned | local | unknown)."""
    engine_id = engines.active_id
    if engine and engine != engine_id:
        raise HTTPException(409, "Another engine is active now")
    return _answer(engine_id)


@router.post("/check")
async def check_now():
    """Look again now, asking the registries again (at most once a minute per image)."""
    engine_id = engines.active_id
    if not imageupdates.enabled():
        raise HTTPException(409, "Image update checks are switched off")
    await imageupdates.check_engine(engine_id, get_docker(), force=True, wait=CHECK_NOW_LOGIN_WAIT_S)
    return _answer(engine_id)


@router.get("/settings")
async def get_settings():
    return {"enabled": imageupdates.enabled()}


@router.put("/settings")
async def put_settings(body: Settings):
    imageupdates.set_enabled(body.enabled)
    return {"enabled": imageupdates.enabled()}
