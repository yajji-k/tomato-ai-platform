"""Circuit breaker, shared by every gateway process through Redis.

closed     calls pass. It opens when a window holds at least `min_failures` failures and failures
           are at least half of all calls.
open       calls are skipped until the cooldown ends.
half-open  one probe call passes. Success closes the breaker. Failure opens it again for twice as
           long, up to `MAX_OPEN_MS`.
"""

import time

import redis.asyncio as aioredis

from .settings import get_settings

MAX_OPEN_MS = 120_000
PROBE_MS = 30_000  # a probe that never reports back frees its slot after this long

_ALLOW = """
if KEYS[2] ~= '' and redis.call('EXISTS', KEYS[2]) == 1 then return 'cooling' end
local now = tonumber(ARGV[1])
local b = redis.call('HMGET', KEYS[1], 'state', 'until')
if not b[1] or b[1] == 'closed' then return 'ok' end
if now < tonumber(b[2]) then return 'open' end
redis.call('HSET', KEYS[1], 'state', 'half_open', 'until', now + tonumber(ARGV[2]))
return 'probe'
"""

_RECORD = """
local key, now, ok = KEYS[1], tonumber(ARGV[1]), ARGV[2] == '1'
local min_failures, window, open_ms = tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local b = redis.call('HMGET', key, 'state', 'start', 'fail', 'ok', 'open_ms')
local state = b[1] or 'closed'
redis.call('PEXPIRE', key, 3600000)
if state == 'open' then return state end
if state == 'half_open' then
  if ok then redis.call('DEL', key) return 'closed' end
  local wait = math.min((tonumber(b[5]) or open_ms) * 2, tonumber(ARGV[6]))
  redis.call('HSET', key, 'state', 'open', 'until', now + wait, 'open_ms', wait)
  return 'open'
end
local start, fail, good = tonumber(b[2]) or now, tonumber(b[3]) or 0, tonumber(b[4]) or 0
if now - start > window then start, fail, good = now, 0, 0 end
if ok then good = good + 1 else fail = fail + 1 end
if fail >= min_failures and fail >= good then
  redis.call('HSET', key, 'state', 'open', 'until', now + open_ms, 'open_ms', open_ms)
  redis.call('HDEL', key, 'start', 'fail', 'ok')
  return 'open'
end
redis.call('HSET', key, 'state', 'closed', 'start', start, 'fail', fail, 'ok', good)
redis.call('PEXPIRE', key, 3600000)
return 'closed'
"""


def _now() -> int:
    return int(time.time() * 1000)


class Breaker:
    """`scope` keeps real traffic apart from a team's chaos tests, so a test can open its own
    breaker without cutting the provider off for everyone else."""

    def __init__(self, redis: aioredis.Redis):
        self.redis = redis
        self._allow = redis.register_script(_ALLOW)
        self._record = redis.register_script(_RECORD)

    @staticmethod
    def key(provider: str, scope: str = "live") -> str:
        return f"breaker:{scope}:{provider}"

    async def allow(self, provider: str, model_id: str = "", scope: str = "live") -> str:
        """Returns ok, probe, open, or cooling (the provider asked us to slow down)."""
        cool = f"cool:{model_id}" if model_id else ""
        return await self._allow(keys=[self.key(provider, scope), cool], args=[_now(), PROBE_MS])

    async def record(self, provider: str, ok: bool, scope: str = "live") -> str:
        s = get_settings()
        return await self._record(
            keys=[self.key(provider, scope)],
            args=[
                _now(),
                int(ok),
                s.breaker_min_failures,
                int(s.breaker_window_s * 1000),
                int(s.breaker_open_s * 1000),
                MAX_OPEN_MS,
            ],
        )

    async def cool_down(self, model_id: str, seconds: float) -> None:
        await self.redis.set(f"cool:{model_id}", 1, px=max(1, int(seconds * 1000)))

    async def describe(self, provider: str, scope: str = "live") -> dict:
        b = await self.redis.hgetall(self.key(provider, scope))
        state = b.get("state", "closed")
        waiting = max(0, int(b.get("until", 0)) - _now()) if state == "open" else 0
        return {
            "state": state,
            "retry_in_s": round(waiting / 1000, 1),
            "recent_failures": int(b.get("fail", 0)),
        }
