import asyncio
import json
import uuid
from datetime import UTC, datetime

import asyncpg

from tomato.worker import traces


def event(**changes):
    return {
        "v": 1,
        "trace_id": uuid.uuid4().hex,
        "ts": datetime.now(UTC).isoformat(),
        "team_id": str(uuid.uuid4()),
        "route": "auto",
        "requested_model": "auto",
        "status": "ok",
        "http_status": 200,
        "latency_ms": 12.5,
        "cost_micro_inr": 1500,
        "attempts": [{"provider": "a", "outcome": "ok"}],
        **changes,
    }


async def send(redis, *events):
    for e in events:
        await redis.xadd(traces.STREAM, {"e": e if isinstance(e, str) else json.dumps(e)})


async def run_until(pool, redis, done, timeout=8):
    stop = asyncio.Event()
    task = asyncio.create_task(traces.run(pool, redis, stop))
    try:
        async with asyncio.timeout(timeout):
            while not await done():
                await asyncio.sleep(0.02)
    finally:
        stop.set()
        await task


async def drained(redis):
    return await redis.xlen(traces.STREAM) == 0


async def test_stores_once_and_keeps_bad_events_apart(pool, redis):
    good = event(kind=None, tags=None)
    await send(redis, good, good, "{broken", event(latency_ms="slow"), event(route=None), event())
    await run_until(pool, redis, lambda: drained(redis))
    assert await pool.fetchval("SELECT count(*) FROM traces") == 2
    row = await pool.fetchrow("SELECT * FROM traces WHERE trace_id = $1", good["trace_id"])
    assert row["kind"] == "request" and row["tags"] == {} and row["cost_micro_inr"] == 1500
    assert row["attempts"] == good["attempts"]
    assert await redis.xlen(traces.DEAD) == 3


async def test_retries_while_postgres_is_down(pool, redis):
    class Flaky:
        failures = 2

        async def execute(self, *args):
            if self.failures:
                self.failures -= 1
                raise asyncpg.CannotConnectNowError("starting up")
            return await pool.execute(*args)

    await send(redis, event())
    await run_until(Flaky(), redis, lambda: drained(redis))
    assert await pool.fetchval("SELECT count(*) FROM traces") == 1


async def test_takes_over_events_from_a_dead_worker(pool, redis, monkeypatch):
    monkeypatch.setattr(traces, "CLAIM_IDLE_MS", 0)
    await send(redis, event())
    await redis.xgroup_create(traces.STREAM, traces.GROUP, id="0")
    await redis.xreadgroup(traces.GROUP, "dead", {traces.STREAM: ">"})
    await run_until(pool, redis, lambda: drained(redis))
    assert await pool.fetchval("SELECT count(*) FROM traces") == 1


async def test_recovers_when_redis_loses_the_group(pool, redis):
    async def stored():
        return await pool.fetchval("SELECT count(*) FROM traces") == 1

    stop = asyncio.Event()
    task = asyncio.create_task(traces.run(pool, redis, stop))
    await asyncio.sleep(0.2)
    await redis.flushdb()
    await send(redis, event())
    async with asyncio.timeout(8):
        while not await stored():
            await asyncio.sleep(0.05)
    stop.set()
    await task
