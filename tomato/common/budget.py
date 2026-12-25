"""Rate limits and budgets. Redis holds the live counters; the traces table can rebuild them."""

import asyncio
import logging
import time
from dataclasses import dataclass

import asyncpg
import redis.asyncio as aioredis

from .db import DB_ERRORS
from .money import period_start, to_inr

log = logging.getLogger("tomato.budget")

WINDOW_MS = 60_000
HYDRATE_WAIT_S = 2
RESERVATION_MS = 300_000  # frees the reservation of a gateway that died mid-request
COUNTER_TTL_S = 40 * 86400

# Checks both limits and reserves in one step, so parallel requests can't slip past together.
_ADMIT = """
local rpm_key, budget_key, resv_key = KEYS[1], KEYS[2], KEYS[3]
local now, id = tonumber(ARGV[1]), ARGV[2]
local rpm, max_cost, max_tokens = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local est_cost, est_tokens = tonumber(ARGV[6]), tonumber(ARGV[7])

if redis.call('HEXISTS', budget_key, 'cost') == 0 then
  if ARGV[10] ~= 'without_spend' then return {'hydrate', 0, 0} end
  max_cost, max_tokens = -1, -1
end

redis.call('ZREMRANGEBYSCORE', rpm_key, '-inf', now - tonumber(ARGV[8]))
local used = redis.call('ZCARD', rpm_key)
if used >= rpm then
  local oldest = redis.call('ZRANGE', rpm_key, 0, 0, 'WITHSCORES')
  local wait = tonumber(ARGV[8])
  if oldest[2] then wait = tonumber(oldest[2]) + wait - now end
  return {'rate_limited', used, wait}
end

if max_cost >= 0 or max_tokens >= 0 then
  local c = redis.call('HMGET', budget_key, 'cost', 'tokens')
  local cost, tokens = tonumber(c[1]), tonumber(c[2]) or 0
  redis.call('ZREMRANGEBYSCORE', resv_key, '-inf', now)
  for _, r in ipairs(redis.call('ZRANGE', resv_key, 0, -1)) do
    local rc, rt = string.match(r, '^[^:]+:(%d+):(%d+)$')
    cost, tokens = cost + tonumber(rc), tokens + tonumber(rt)
  end
  if (max_cost >= 0 and cost >= max_cost) or (max_tokens >= 0 and tokens >= max_tokens) then
    return {'budget_exceeded', used, 0}
  end
  redis.call('ZADD', resv_key, now + tonumber(ARGV[9]), id .. ':' .. est_cost .. ':' .. est_tokens)
  redis.call('PEXPIRE', resv_key, tonumber(ARGV[9]))
end

redis.call('ZADD', rpm_key, now, id)
redis.call('PEXPIRE', rpm_key, tonumber(ARGV[8]))
return {'ok', used + 1, 0}
"""

# Swaps the reservation for what the request really used.
_SETTLE = """
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('HINCRBY', KEYS[1], 'cost', ARGV[2])
redis.call('HINCRBY', KEYS[1], 'tokens', ARGV[3])
redis.call('HINCRBY', KEYS[1], 'requests', 1)
redis.call('EXPIRE', KEYS[1], ARGV[4])
"""


@dataclass
class Admission:
    outcome: str  # ok, rate_limited, budget_exceeded
    used: int
    retry_after_ms: int
    reservation: str
    budget_key: str
    resv_key: str
    counted: bool = True  # False when the counters are missing and can't be rebuilt now


def budget_key(team_id: str, period: str) -> str:
    return f"budget:{team_id}:{period}-{period_start(period):%Y%m%d}"


async def hydrate(
    redis: aioredis.Redis, pool: asyncpg.Pool, team_id: str, period: str, key: str
) -> None:
    row = await pool.fetchrow(
        "SELECT coalesce(sum(cost_micro_inr), 0)::bigint AS cost, "
        "coalesce(sum(total_tokens), 0)::bigint AS tokens, count(*) AS requests FROM traces "
        "WHERE team_id = $1 AND ts >= $2 AND kind NOT IN ('guardrail', 'shadow') "
        "AND status IN ('ok', 'error', 'cancelled')",
        team_id, period_start(period),
    )  # fmt: skip
    async with redis.pipeline(transaction=True) as p:
        for name in ("tokens", "requests", "cost"):
            p.hsetnx(key, name, row[name])
        p.expire(key, COUNTER_TTL_S)
        await p.execute()


class Limiter:
    def __init__(self, redis: aioredis.Redis, pool: asyncpg.Pool):
        self.redis, self.pool = redis, pool
        self._admit = redis.register_script(_ADMIT)
        self._settle = redis.register_script(_SETTLE)

    async def admit(
        self,
        request_id: str,
        team_id: str,
        key_id: str,
        rpm: int,
        period: str,
        max_cost: int | None,
        max_tokens: int | None,
        est_cost: int,
        est_tokens: int,
    ) -> Admission:
        bkey, rkey = budget_key(team_id, period), f"resv:{team_id}"
        args = [
            int(time.time() * 1000),
            request_id,
            rpm,
            -1 if max_cost is None else max_cost,
            -1 if max_tokens is None else max_tokens,
            est_cost,
            est_tokens,
            WINDOW_MS,
            RESERVATION_MS,
        ]
        counted = True
        keys = [f"rpm:{key_id}", bkey, rkey]
        outcome, used, wait = await self._admit(keys=keys, args=args)
        if outcome == "hydrate":
            try:
                async with asyncio.timeout(HYDRATE_WAIT_S):
                    await hydrate(self.redis, self.pool, team_id, period, bkey)
                outcome, used, wait = await self._admit(keys=keys, args=args)
            except DB_ERRORS as e:
                # Spend so far is unknown. The rate limit still holds. Nothing is counted, because a
                # counter that starts at 0 now would hide the earlier spend for the whole period.
                # The traces keep the cost, and the counters are rebuilt from them later.
                log.error("budget of %s not checked: %s", team_id, type(e).__name__)
                counted = False
                outcome, used, wait = await self._admit(keys=keys, args=[*args, "without_spend"])
        reservation = f"{request_id}:{est_cost}:{est_tokens}"
        return Admission(outcome, used, wait, reservation, bkey, rkey, counted)

    async def settle(self, a: Admission, cost: int, tokens: int) -> None:
        if not a.counted:
            return
        await self._settle(
            keys=[a.budget_key, a.resv_key],
            args=[a.reservation, cost, tokens, COUNTER_TTL_S],
        )


async def read_usage(
    redis: aioredis.Redis,
    pool: asyncpg.Pool,
    team_id: str,
    period: str,
    max_cost: int | None,
    max_tokens: int | None,
) -> dict:
    key = budget_key(team_id, period)
    if not await redis.hexists(key, "cost"):
        await hydrate(redis, pool, team_id, period, key)
    used = await redis.hgetall(key)
    cost, tokens = int(used["cost"]), int(used.get("tokens", 0))
    return {
        "period": period,
        "period_start": period_start(period).isoformat(),
        "requests": int(used.get("requests", 0)),
        "tokens": tokens,
        "spend_inr": to_inr(cost),
        "budget_inr": to_inr(max_cost),
        "budget_tokens": max_tokens,
        "remaining_inr": None if max_cost is None else to_inr(max(0, max_cost - cost)),
        "remaining_tokens": None if max_tokens is None else max(0, max_tokens - tokens),
    }
