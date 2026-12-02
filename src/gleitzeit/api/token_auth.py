"""
API authentication: every request must carry the API token (see core/api_token.py).

Applied to all routers except /health (see main.py). WebSockets send it as a header
too (never in the URL, which ends up in access logs).
"""

from typing import Optional

from fastapi import HTTPException, Request, Security, WebSocket, status
from fastapi.security import APIKeyHeader

from ..core.api_token import token_from_headers, token_matches

# Shown in /docs ("Authorize"); the check itself also accepts Authorization: Bearer
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False,
                              description="The Gleitzeit API token (`gleitzeit token`)")

_token: Optional[str] = None


def set_api_token(token: str):
    """Called once at startup with the token the API accepts."""
    global _token
    _token = token


async def require_token(request: Request, _key: Optional[str] = Security(api_key_header)) -> None:
    if not token_matches(token_from_headers(request.headers), _token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or wrong API token (send X-API-Key: <token>; see `gleitzeit token`)",
            headers={"WWW-Authenticate": "Bearer"},
        )


def websocket_authorized(websocket: WebSocket) -> bool:
    return token_matches(token_from_headers(websocket.headers), _token)
