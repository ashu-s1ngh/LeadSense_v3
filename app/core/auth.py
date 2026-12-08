import hmac
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from app.core.config import settings

AUTH_REQUIRED_DETAIL = "Authentication required"
FORBIDDEN_DETAIL = "Insufficient permissions"


@dataclass(frozen=True, slots=True)
class Actor:
    subject: str
    role: str = "owner"
    workspace_id: str = "local"


def _extract_token(request: Request) -> str:
    api_key = request.headers.get("x-api-key", "").strip()
    if api_key:
        return api_key
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


async def require_write_access(request: Request) -> Actor:
    expected = settings.API_WRITE_KEY.get_secret_value().strip()
    if not settings.AUTH_REQUIRED and not expected:
        return Actor(subject="local-dev", role="owner", workspace_id="local")

    if not expected:
        raise HTTPException(
            status_code=401,
            detail=AUTH_REQUIRED_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )

    supplied = _extract_token(request)
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail=AUTH_REQUIRED_DETAIL,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return Actor(subject="api-key-user", role="owner", workspace_id="local")


def require_role(*allowed_roles: str):
    async def _check(actor: Actor = Depends(require_write_access)) -> Actor:
        if actor.role not in allowed_roles:
            raise HTTPException(status_code=403, detail=FORBIDDEN_DETAIL)
        return actor

    return _check