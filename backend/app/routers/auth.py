import hmac

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, SecretStr

from ..core.auth import create_token
from ..core.config import settings

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


class TokenRequest(BaseModel):
    password: str


class TokenResponse(BaseModel):
    token: str


class AuthStatusResponse(BaseModel):
    enabled: bool


@router.get("/status", response_model=AuthStatusResponse)
def get_auth_status() -> AuthStatusResponse:
    return AuthStatusResponse(enabled=settings.auth_enabled)


def _password_matches(password: str, secret: SecretStr) -> bool:
    # Bytes, since compare_digest refuses a str with letters outside ASCII.
    return hmac.compare_digest(password.encode(), secret.get_secret_value().encode())


@router.post("/token", response_model=TokenResponse)
def get_token(payload: TokenRequest) -> TokenResponse:
    if not settings.auth_enabled:
        raise HTTPException(status_code=404, detail="Authentication is disabled")
    if _password_matches(payload.password, settings.auth_secret):
        log.info("logged in", role="admin")
        return TokenResponse(token=create_token("admin"))
    for name, secret in settings.reviewer_secrets.items():
        if _password_matches(payload.password, secret):
            log.info("logged in", role="reviewer", reviewer=name)
            return TokenResponse(token=create_token("reviewer"))
    log.warning("login refused")
    raise HTTPException(status_code=401, detail="Nieprawidłowe hasło.")
