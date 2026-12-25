import secrets

import asyncpg
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from tomato.common.keys import hash_key
from tomato.common.settings import get_settings

_bearer = HTTPBearer(auto_error=False)


def pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


def require_admin(creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
    token = get_settings().admin_token
    if not token:
        raise HTTPException(503, "ADMIN_TOKEN is not set")
    if not creds or not secrets.compare_digest(creds.credentials.encode(), token.encode()):
        raise HTTPException(401, "invalid admin token")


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
