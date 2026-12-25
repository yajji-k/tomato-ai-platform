"""API key lookup, kept in memory so that most requests never touch Postgres."""

import asyncio
import logging
import time
from dataclasses import dataclass, field

import asyncpg
import redis.asyncio as aioredis

from tomato.common.keys import hash_key

log = logging.getLogger("tomato.gateway")

CONFIG_CHANNEL = "tomato:config"
MAX_AGE_S = 10  # upper bound on stale settings if a change notice is lost


@dataclass(frozen=True)
class Route:
    name: str
    policy: str
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class Experiment:
    id: str
    kind: str  # shadow or ab
    route: str | None  # None = all of the team's traffic
    candidate: str
    percent: float
    judge_model: str | None = None
    budget_micro_inr: int | None = None


@dataclass(frozen=True)
class Team:
    id: str
    key_id: str
    name: str
    rpm: int
    policy: str
    budget_period: str
    budget_micro_inr: int | None
    budget_tokens: int | None
    blocked_topics: tuple[str, ...]
    pii_redaction: bool
    cache_enabled: bool
    cache_threshold: float
    cache_ttl_s: int
    cache_epoch: int
    routes: dict[str, Route] = field(default_factory=dict)
    experiments: tuple[Experiment, ...] = ()


class TeamStore:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self._by_hash: dict[str, tuple[float, Team]] = {}

    async def by_key(self, key: str) -> Team | None:
        key_hash = hash_key(key)
        cached = self._by_hash.get(key_hash)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        team = await self._load(key_hash)
        if team:
            self._by_hash[key_hash] = (time.monotonic() + MAX_AGE_S, team)
        else:
            self._by_hash.pop(key_hash, None)
        return team

    async def _load(self, key_hash: str) -> Team | None:
        row = await self.pool.fetchrow(
            "SELECT t.*, k.id AS key_id, coalesce(k.rpm, t.default_rpm) AS rpm, "
            "(SELECT coalesce(jsonb_agg(jsonb_build_object('name', r.name, 'policy', r.policy, "
            "'models', r.models)), '[]') FROM routes r WHERE r.team_id = t.id) AS routes, "
            "(SELECT coalesce(jsonb_agg(jsonb_build_object('id', e.id, 'kind', e.kind, 'route', "
            "e.route, 'candidate', e.candidate, 'percent', e.percent, 'judge_model', "
            "e.judge_model, 'budget_micro_inr', e.budget_micro_inr)), '[]') FROM experiments e "
            "WHERE e.team_id = t.id AND e.stopped_at IS NULL) AS experiments "
            "FROM api_keys k JOIN teams t ON t.id = k.team_id "
            "WHERE k.key_hash = $1 AND k.revoked_at IS NULL",
            key_hash,
        )
        if not row:
            return None
        return Team(
            id=str(row["id"]),
            key_id=str(row["key_id"]),
            name=row["name"],
            rpm=row["rpm"],
            policy=row["policy"],
            budget_period=row["budget_period"],
            budget_micro_inr=row["budget_micro_inr"],
            budget_tokens=row["budget_tokens"],
            blocked_topics=tuple(row["blocked_topics"]),
            pii_redaction=row["pii_redaction"],
            cache_enabled=row["cache_enabled"],
            cache_threshold=round(row["cache_threshold"], 4),
            cache_ttl_s=row["cache_ttl_s"],
            cache_epoch=row["cache_epoch"],
            routes={
                r["name"]: Route(r["name"], r["policy"], tuple(r["models"])) for r in row["routes"]
            },
            experiments=tuple(Experiment(**e) for e in row["experiments"]),
        )

    def forget(self, team_id: str) -> None:
        for key_hash in [h for h, (_, t) in self._by_hash.items() if t.id == team_id]:
            del self._by_hash[key_hash]

    async def listen(self, redis: aioredis.Redis) -> None:
        """Drops a team's cached settings as soon as the control plane changes them."""
        while True:
            try:
                async with redis.pubsub() as channel:
                    await channel.subscribe(CONFIG_CHANNEL)
                    self._by_hash.clear()  # changes may have been missed while disconnected
                    async for message in channel.listen():
                        if message["type"] == "message":
                            self.forget(message["data"])
            except (aioredis.RedisError, OSError) as e:
                log.warning("config channel lost: %s", type(e).__name__)
                await asyncio.sleep(1)
