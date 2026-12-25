"""Teams, API keys, routes, usage and cache settings."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tomato.common.budget import read_usage
from tomato.common.keys import new_key
from tomato.common.money import to_inr, to_micro

from .deps import require_admin

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)], tags=["teams"])

CONFIG_CHANNEL = "tomato:config"
Policy = Literal["cheapest", "fastest", "best"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MAX_INT = 2**31 - 1
MAX_INR = 1e9
MAX_TOKENS = 10**15

# These columns can hold null, which means "no limit" or "use the team's default".
NULLABLE = {"budget_inr", "budget_tokens", "rpm"}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def changes(self) -> dict[str, Any]:
        values = self.model_dump(exclude_unset=True)
        for key, value in values.items():
            if value is None and key not in NULLABLE:
                raise HTTPException(422, f"{key} can't be null")
        if "budget_inr" in values:
            inr = values.pop("budget_inr")
            values["budget_micro_inr"] = None if inr is None else to_micro(inr)
        return values


class TeamFields(Strict):
    policy: Policy | None = None
    budget_period: Literal["day", "month"] | None = None
    budget_inr: float | None = Field(None, ge=0, le=MAX_INR)
    budget_tokens: int | None = Field(None, ge=0, le=MAX_TOKENS)
    default_rpm: int | None = Field(None, ge=0, le=MAX_INT)
    blocked_topics: list[Topic] | None = Field(None, max_length=50)
    pii_redaction: bool | None = None
    cache_enabled: bool | None = None
    cache_threshold: float | None = Field(None, ge=0, le=1)
    cache_ttl_s: int | None = Field(None, gt=0, le=30 * 86400)


class TeamCreate(TeamFields):
    name: Name


class TeamUpdate(TeamFields):
    name: Name | None = None


class KeyCreate(Strict):
    name: Name = "default"
    rpm: int | None = Field(None, ge=0, le=MAX_INT)


class KeyUpdate(Strict):
    name: Name | None = None
    rpm: int | None = Field(None, ge=0, le=MAX_INT)


class RouteBody(Strict):
    policy: Policy
    models: list[Name] = Field(default_factory=list, max_length=50)


def team_json(row: asyncpg.Record) -> dict:
    team = dict(row)
    team["budget_inr"] = to_inr(team.pop("budget_micro_inr"))
    team["cache_threshold"] = round(team["cache_threshold"], 4)
    return team


async def insert_team(conn, values: dict[str, Any]) -> asyncpg.Record:
    columns = ", ".join(values)
    marks = ", ".join(f"${i}" for i in range(1, len(values) + 1))
    # Column names come from the models above, never from the request.
    return await conn.fetchrow(
        f"INSERT INTO teams ({columns}) VALUES ({marks}) RETURNING *", *values.values()
    )


async def insert_key(conn, team_id: UUID, name: str, rpm: int | None) -> tuple[str, asyncpg.Record]:
    key, key_hash, prefix = new_key()
    row = await conn.fetchrow(
        "INSERT INTO api_keys (team_id, name, key_hash, prefix, rpm) VALUES ($1, $2, $3, $4, $5) "
        "RETURNING id, team_id, name, prefix, rpm, revoked_at, created_at",
        team_id, name, key_hash, prefix, rpm,
    )  # fmt: skip
    return key, row


async def _update(request: Request, table: str, row_id: UUID, values: dict) -> asyncpg.Record:
    if not values:
        raise HTTPException(422, "nothing to change")
    sets = ", ".join(f"{c} = ${i}" for i, c in enumerate(values, 2))
    row = await request.app.state.pool.fetchrow(
        f"UPDATE {table} SET {sets} WHERE id = $1 RETURNING *", row_id, *values.values()
    )
    if not row:
        raise HTTPException(404, "not found")
    return row


async def publish_change(request: Request, team_id: UUID) -> None:
    await request.app.state.redis.publish(CONFIG_CHANNEL, str(team_id))


async def _team(request: Request, team_id: UUID) -> asyncpg.Record:
    row = await request.app.state.pool.fetchrow("SELECT * FROM teams WHERE id = $1", team_id)
    if not row:
        raise HTTPException(404, "team not found")
    return row


@router.get("/teams")
async def list_teams(request: Request, include_eval: bool = False):
    rows = await request.app.state.pool.fetch(
        "SELECT * FROM teams WHERE $1 OR NOT is_eval ORDER BY created_at DESC LIMIT 1000",
        include_eval,
    )
    return {"teams": [team_json(r) for r in rows]}


@router.post("/teams", status_code=201)
async def create_team(body: TeamCreate, request: Request):
    try:
        return team_json(await insert_team(request.app.state.pool, body.changes()))
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "a team with this name exists") from None


@router.get("/teams/{team_id}")
async def get_team(team_id: UUID, request: Request):
    return team_json(await _team(request, team_id))


@router.patch("/teams/{team_id}")
async def update_team(team_id: UUID, body: TeamUpdate, request: Request):
    try:
        row = await _update(
            request, "teams", team_id, {**body.changes(), "updated_at": datetime.now().astimezone()}
        )
    except asyncpg.UniqueViolationError:
        raise HTTPException(409, "a team with this name exists") from None
    await publish_change(request, team_id)
    return team_json(row)


@router.delete("/teams/{team_id}", status_code=204)
async def delete_team(team_id: UUID, request: Request):
    """Removes the team, its keys, routes and cache. Its traces stay for reporting."""
    await _team(request, team_id)
    await request.app.state.pool.execute("DELETE FROM teams WHERE id = $1", team_id)
    await publish_change(request, team_id)


@router.get("/teams/{team_id}/keys")
async def list_keys(team_id: UUID, request: Request):
    await _team(request, team_id)
    rows = await request.app.state.pool.fetch(
        "SELECT id, team_id, name, prefix, rpm, revoked_at, created_at FROM api_keys "
        "WHERE team_id = $1 ORDER BY created_at",
        team_id,
    )
    return {"keys": [dict(r) for r in rows]}


@router.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: UUID, body: KeyCreate, request: Request):
    """The response is the only time the key itself is shown."""
    await _team(request, team_id)
    key, row = await insert_key(request.app.state.pool, team_id, body.name, body.rpm)
    return {**dict(row), "api_key": key}


@router.patch("/keys/{key_id}")
async def update_key(key_id: UUID, body: KeyUpdate, request: Request):
    row = await _update(request, "api_keys", key_id, body.changes())
    await publish_change(request, row["team_id"])
    return {k: v for k, v in dict(row).items() if k != "key_hash"}


@router.delete("/keys/{key_id}", status_code=204)
async def revoke_key(key_id: UUID, request: Request):
    team_id = await request.app.state.pool.fetchval(
        "UPDATE api_keys SET revoked_at = coalesce(revoked_at, now()) WHERE id = $1 "
        "RETURNING team_id",
        key_id,
    )
    if not team_id:
        raise HTTPException(404, "key not found")
    await publish_change(request, team_id)


@router.get("/teams/{team_id}/routes")
async def list_routes(team_id: UUID, request: Request):
    await _team(request, team_id)
    rows = await request.app.state.pool.fetch(
        "SELECT name, policy, models, created_at FROM routes WHERE team_id = $1 ORDER BY name",
        team_id,
    )
    return {"routes": [dict(r) for r in rows]}


@router.put("/teams/{team_id}/routes/{name}")
async def put_route(team_id: UUID, name: str, body: RouteBody, request: Request):
    await _team(request, team_id)
    registry = request.app.state.registry
    if unknown := [m for m in body.models if not registry.find(m)]:
        raise HTTPException(422, f"unknown models: {', '.join(unknown)}")
    row = await request.app.state.pool.fetchrow(
        "INSERT INTO routes (team_id, name, policy, models) VALUES ($1, $2, $3, $4) "
        "ON CONFLICT (team_id, name) DO UPDATE SET policy = excluded.policy, "
        "models = excluded.models RETURNING name, policy, models, created_at",
        team_id, name, body.policy, [registry.find(m).id for m in body.models],
    )  # fmt: skip
    await publish_change(request, team_id)
    return dict(row)


@router.delete("/teams/{team_id}/routes/{name}", status_code=204)
async def delete_route(team_id: UUID, name: str, request: Request):
    done = await request.app.state.pool.execute(
        "DELETE FROM routes WHERE team_id = $1 AND name = $2", team_id, name
    )
    if done == "DELETE 0":
        raise HTTPException(404, "route not found")
    await publish_change(request, team_id)


@router.get("/teams/{team_id}/usage")
async def team_usage(team_id: UUID, request: Request):
    team = await _team(request, team_id)
    return await read_usage(
        request.app.state.redis,
        request.app.state.pool,
        str(team_id),
        team["budget_period"],
        team["budget_micro_inr"],
        team["budget_tokens"],
    )


@router.get("/teams/{team_id}/cache")
async def cache_stats(team_id: UUID, request: Request):
    team = await _team(request, team_id)
    stats = await request.app.state.redis.hgetall(f"cachestats:{team_id}")
    hits, misses = int(stats.get("hit", 0)), int(stats.get("miss", 0))
    entries = await request.app.state.pool.fetchval(
        "SELECT count(*) FROM semantic_cache WHERE team_id = $1 AND expires_at > now()", team_id
    )
    return {
        "enabled": team["cache_enabled"],
        "threshold": round(team["cache_threshold"], 4),
        "ttl_s": team["cache_ttl_s"],
        "entries": entries,
        "hits": hits,
        "misses": misses,
        "hit_rate": hits / (hits + misses) if hits + misses else None,
    }


@router.post("/teams/{team_id}/cache/flush", status_code=204)
async def flush_cache(team_id: UUID, request: Request):
    await _team(request, team_id)
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await conn.execute("UPDATE teams SET cache_epoch = cache_epoch + 1 WHERE id = $1", team_id)
        await conn.execute("DELETE FROM semantic_cache WHERE team_id = $1", team_id)
    await publish_change(request, team_id)
