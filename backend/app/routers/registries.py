"""Registries: Docker Hub search and tag lists for the Pull dialog (services/hubsearch.py), the switch for
using the user's docker logins, and the UI's answers when the backend asked for one
(services/credentials.py)."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import credentials, hubsearch, registry
from app.services.docker_client import get_docker
from app.services.engines import engines

router = APIRouter(prefix="/registries", tags=["registries"])


class Settings(BaseModel):
    useLogins: bool


class Login(BaseModel):
    server: str = Field(max_length=300)
    username: str = Field("", max_length=1000)
    secret: str = Field(max_length=20000)
    kind: str | None = Field(None, max_length=20)


class Missing(BaseModel):
    server: str = Field(max_length=300)
    reason: str | None = Field(None, max_length=40)


class Answer(BaseModel):
    requestId: str = Field(max_length=64)
    items: list[Login] = Field(default_factory=list, max_length=20)
    missing: list[Missing] = Field(default_factory=list, max_length=20)


@router.get("/settings")
async def get_settings():
    return {"useLogins": credentials.use_logins()}


@router.put("/settings")
async def put_settings(body: Settings):
    credentials.set_use_logins(body.useLogins)
    return {"useLogins": credentials.use_logins()}


@router.post("/credentials")
async def answer_credentials(body: Answer):
    """The UI's answer to a `credentials` event: the logins its host read, and the registries it has
    none for. Only the registries that question named are taken. The answer is never echoed back."""
    ok = credentials.answer(body.requestId, [i.model_dump() for i in body.items], [m.model_dump() for m in body.missing])
    if not ok:
        raise HTTPException(404, "That question was already answered or has expired")
    return {"ok": True}


@router.get("/search")
async def search(q: str, page: int = 0):
    """Images on Docker Hub matching `q` (Hub's web API; the engine's own search when Hub can't be read)."""
    try:
        return await hubsearch.search(q, page, docker=get_docker())
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except hubsearch.HubError as e:
        raise HTTPException(502, str(e)) from None


@router.get("/tags")
async def tags(ref: str, page: int = 0, q: str = ""):
    """A repository's tags, with their architectures and sizes on Docker Hub."""
    try:
        return await hubsearch.tags(ref, page, q, engine_id=engines.active_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except registry.AuthRequired as e:
        why = str(e) if isinstance(e, (registry.NotOverHttp, registry.Redirected)) else "the registry wants a login for this repository"
        raise HTTPException(403, {"message": why[0].upper() + why[1:], "reason": e.reason}) from None
    except registry.NotFound as e:
        raise HTTPException(404, str(e)) from None
    except registry.RateLimited as e:
        raise HTTPException(429, str(e)) from None
    except registry.RegistryError as e:
        raise HTTPException(502, f"The registry can't be read: {e}") from None
