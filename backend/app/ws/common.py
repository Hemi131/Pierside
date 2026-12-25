from fastapi import WebSocket

from app.security import token_ok
from app.services import pageengine


async def accept_authorized(ws: WebSocket) -> bool:
    """Accept the socket if the token matches; otherwise close with 4401.
    One for a page that shows another engine (`?pageEngine=`, services/pageengine.py) gets an error and ends."""
    token = ws.query_params.get("token", "")
    if not token_ok(token):
        await ws.close(code=4401)
        return False
    await ws.accept()
    if not pageengine.is_active(ws.query_params.get(pageengine.PARAM)):
        await ws.send_json({"type": "error", "status": 409, "message": pageengine.MESSAGE})
        await ws.close()
        return False
    return True
