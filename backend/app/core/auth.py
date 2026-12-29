from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import jwt
import structlog
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings

log = structlog.get_logger(__name__)

# "reviewer" reads the whole console and creates summaries; everything else that writes needs "admin".
Role = Literal["admin", "reviewer"]

_ALGORITHM = "HS256"
_bearer = HTTPBearer(auto_error=False)


def create_token(role: Role) -> str:
    expires_at = datetime.now(UTC) + timedelta(hours=settings.jwt_expire_hours)
    return jwt.encode(
        {"role": role, "exp": expires_at},
        settings.jwt_secret.get_secret_value(),
        algorithm=_ALGORITHM,
    )


def _read_role(token: str) -> Role:
    """Raises jwt.PyJWTError for a token that is expired, forged or names no known role."""
    claims: dict[str, Any] = jwt.decode(
        token,
        settings.jwt_secret.get_secret_value(),
        algorithms=[_ALGORITHM],
        options={"require": ["exp", "role"]},
    )
    if claims["role"] not in get_args(Role):
        raise jwt.InvalidTokenError("unknown role")
    return claims["role"]


def _role_or_401(request: Request, creds: HTTPAuthorizationCredentials | None) -> Role:
    if not creds:
        log.warning("unauthorized request", path=request.url.path, reason="missing_token")
        raise HTTPException(status_code=401, detail="Missing token")
    try:
        return _read_role(creds.credentials)
    except jwt.PyJWTError:
        log.warning("unauthorized request", path=request.url.path, reason="invalid_token")
        # `from None`: why the token failed is not the caller's business.
        raise HTTPException(status_code=401, detail="Invalid or expired token") from None


def require_auth(
    request: Request, creds: HTTPAuthorizationCredentials | None = Security(_bearer)
) -> None:
    if not settings.auth_enabled:
        return  # auth explicitly disabled (AUTH_ENABLED=false)
    _role_or_401(request, creds)


def require_admin(
    request: Request, creds: HTTPAuthorizationCredentials | None = Security(_bearer)
) -> None:
    if not settings.auth_enabled:
        return
    if _role_or_401(request, creds) != "admin":
        log.warning("forbidden request", path=request.url.path)
        raise HTTPException(
            status_code=403,
            detail="Konto recenzenta ma podgląd i nowe streszczenia. Ta operacja wymaga hasła administratora.",
        )


def is_logged_in(creds: HTTPAuthorizationCredentials | None = Security(_bearer)) -> bool:
    """For public endpoints, where a bad token means an ordinary visitor and never an error.
    With auth off nobody counts as logged in, so the public limits apply to everyone."""
    if not settings.auth_enabled or not creds:
        return False
    try:
        _read_role(creds.credentials)
    except jwt.PyJWTError:
        return False
    return True
