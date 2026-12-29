"""Which engine a request is meant for.

A page shows one engine; another window can switch the backend to a different one meanwhile. Volumes,
images, projects and stacks are addressed by name, and the same names are usual on a test and a production
server, so a click on the old page must not run on the new engine. The UI therefore sends the engine its page
shows with every changing request, and with those that read the engine's things (`?pageEngine=<id>`,
ui/src/api/pageEngine.ts), and:

  - `PageEngine` (ASGI, inside the token check) refuses the request with 409 when another one is active;
  - `docker_client.get_docker()` calls `check()`, so a switch in the middle of a request refuses its next step
    too, instead of running it on the other engine.

It holds only while the request runs: work started in the background goes on by its own rules (take the client
once, or know the engine's id). Requests without the parameter aren't bound (Pierside's own settings, the MCP server, older pages).
"""

import json
from contextvars import ContextVar
from urllib.parse import parse_qs

PARAM = "pageEngine"
MESSAGE = "Pierside was switched to another engine, so nothing more was done here. Look at the page again before you repeat this."


READ_MESSAGE = "Pierside was switched to another engine, which this page doesn't show."


class EngineChanged(Exception):
    def __init__(self) -> None:
        super().__init__(MESSAGE)


class _Binding:
    __slots__ = ("engine", "live")

    def __init__(self, engine: str) -> None:
        self.engine, self.live = engine, True


_binding: ContextVar[_Binding | None] = ContextVar("page_engine", default=None)

DETAIL = {"message": MESSAGE, "engineChanged": True}


def _active() -> str:
    from app.services.engines import engines  # late import: docker_client imports this module

    return engines.active_id


def is_active(engine: str | None) -> bool:
    """Whether the engine a page named is the active one (True when it named none)."""
    return not engine or engine == _active()


def check() -> None:
    """Raises EngineChanged when this request is meant for another engine than the active one."""
    b = _binding.get()
    if b is not None and b.live and b.engine != _active():
        raise EngineChanged()


class PageEngine:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        engine = None
        if scope["type"] == "http":  # WebSockets: ws/common.py
            engine = (parse_qs(scope.get("query_string", b"").decode("latin-1")).get(PARAM) or [None])[0]
        if not engine:
            return await self.app(scope, receive, send)
        if not is_active(engine):
            await send({"type": "http.response.start", "status": 409, "headers": [(b"content-type", b"application/json")]})
            detail = {**DETAIL, "message": READ_MESSAGE} if scope.get("method") == "GET" else DETAIL
            await send({"type": "http.response.body", "body": json.dumps({"detail": detail}).encode()})
            return
        binding = _Binding(engine)
        reset = _binding.set(binding)
        try:
            await self.app(scope, receive, send)
        finally:
            binding.live = False  # tasks it started copied the context; they aren't bound any more
            _binding.reset(reset)
