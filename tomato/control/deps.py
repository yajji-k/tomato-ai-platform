import secrets

import asyncpg
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from tomato.common.keys import hash_key
from tomato.common.settings import get_settings

_bearer = HTTPBearer(auto_error=False)


def pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


def is_token(given: str, expected: str) -> bool:
    """False when the expected token is not set."""
    return bool(expected) and secrets.compare_digest(given.encode(), expected.encode())


def require_admin(
    request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> None:
    """ADMIN_TOKEN may do everything. REVIEWER_TOKEN may only read."""
    settings = get_settings()
    if not settings.admin_token:
        raise HTTPException(503, "ADMIN_TOKEN is not set")
    given = creds.credentials if creds else ""
    if is_token(given, settings.admin_token):
        return
    if not is_token(given, settings.reviewer_token):
        raise HTTPException(401, "invalid admin token")
    if request.method != "GET":
        raise HTTPException(403, "This login can look at everything but not change it")


async def require_team(
    request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> str:
    """Accepts a normal team key and returns the team id."""
    team_id = creds and await request.app.state.pool.fetchval(
        "SELECT team_id FROM api_keys WHERE key_hash = $1 AND revoked_at IS NULL",
        hash_key(creds.credentials),
    )
    if not team_id:
        raise HTTPException(401, "invalid API key")
    return str(team_id)
