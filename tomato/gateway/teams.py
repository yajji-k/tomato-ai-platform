"""API key lookup, kept in memory so that most requests never touch Postgres."""

import asyncio
import logging
import time
from dataclasses import dataclass, field

import asyncpg
import redis.asyncio as aioredis

from tomato.common.db import DB_ERRORS
from tomato.common.keys import hash_key
from tomato.common.settings import get_settings

log = logging.getLogger("tomato.gateway")

CONFIG_CHANNEL = "tomato:config"
MAX_AGE_S = 10  # upper bound on stale settings if a change notice is lost, while Postgres works
RENEW_AGE_S = 5  # from here on a key in use is read again in the background
RENEW_WAIT_S = 1  # a request with a known key waits this long for Postgres before it goes on
READ_WAIT_S = 5  # and one with an unknown key this long before it fails
RETRY_S = 1  # how often Postgres is tried while it is down


class TeamsUnavailable(Exception):
    """Postgres can't be reached, and this key isn't in memory."""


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
        self._by_hash: dict[str, tuple[float, Team]] = {}  # when it was read, and what
        self._loading: dict[str, asyncio.Task] = {}
        self._down = False  # whether the last read failed
        self._retry_at = 0.0

    async def by_key(self, key: str) -> Team | None:
        key_hash = hash_key(key)
        read_at, team = self._by_hash.get(key_hash, (0.0, None))
        age = time.monotonic() - read_at
        if team and age < MAX_AGE_S:
            if age > RENEW_AGE_S:
                self._read(key_hash)
            return team
        # Nothing can be changed while Postgres is down, so what was last read is still right. If
        # only this gateway is cut off, a change notice removes the entry, so a revoked key stops.
        usable = team is not None and age < MAX_AGE_S + get_settings().key_grace_s
        if usable and self._down:
            if time.monotonic() >= self._retry_at:
                self._retry_at = time.monotonic() + RETRY_S
                self._read(key_hash)
            return team
        try:
            # Shielded, because one caller leaving must not fail the others.
            async with asyncio.timeout(RENEW_WAIT_S if usable else READ_WAIT_S):
                return await asyncio.shield(self._read(key_hash))
        except DB_ERRORS as e:
            if not self._down:
                log.error("Postgres unavailable, using the keys in memory: %s", type(e).__name__)
            self._down = True
            # A change notice may have arrived during the wait.
            if usable and key_hash in self._by_hash:
                return team
            raise TeamsUnavailable from e

    def _read(self, key_hash: str) -> asyncio.Task:
        """Requests that need the same key at the same time share one query."""
        if task := self._loading.get(key_hash):
            return task
        started = time.monotonic()

        def keep(task: asyncio.Task) -> None:
            if not task.cancelled():
                self._down = isinstance(task.exception(), DB_ERRORS)
            if self._loading.get(key_hash) is not task:
                return  # the settings changed meanwhile, so this may be the old version
            del self._loading[key_hash]
            if task.cancelled() or task.exception():
                return
            if team := task.result():
                self._by_hash[key_hash] = (started, team)
            else:
                self._by_hash.pop(key_hash, None)

        task = self._loading[key_hash] = asyncio.create_task(self._load(key_hash))
        task.add_done_callback(keep)
        return task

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
        self._loading.clear()  # what they are reading may be out of date already

    async def listen(self, redis: aioredis.Redis) -> None:
        """Drops a team's cached settings as soon as the control plane changes them."""
        while True:
            try:
                async with redis.pubsub() as channel:
                    await channel.subscribe(CONFIG_CHANNEL)
                    self._by_hash.clear()  # changes may have been missed while disconnected
                    self._loading.clear()
                    async for message in channel.listen():
                        if message["type"] == "message":
                            self.forget(message["data"])
            except (aioredis.RedisError, OSError) as e:
                log.warning("config channel lost: %s", type(e).__name__)
                await asyncio.sleep(1)
