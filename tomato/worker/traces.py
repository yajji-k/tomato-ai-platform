"""Moves trace events from the Redis stream to Postgres: python -m tomato.worker.traces

An event is acknowledged only after its row is committed. A crash in between delivers it again and
ON CONFLICT DO NOTHING drops the copy. Rows Postgres can never accept go to a dead-letter stream,
so one bad event cannot block the rest.
"""

import asyncio
import json
import logging
import os
import signal
import socket

import asyncpg
import redis.asyncio as aioredis
from redis.exceptions import RedisError, ResponseError

from tomato.common.db import create_pool
from tomato.common.redis import create_blocking_redis

log = logging.getLogger("tomato.traces")

STREAM = "tomato:traces"
DEAD = "tomato:traces:dead"
GROUP = "store"
BATCH = 500
BLOCK_MS = 1000
CLAIM_IDLE_MS = 60_000
CLAIM_EVERY_S = 30

# A missing key becomes NULL in jsonb_populate_record, so the table's defaults are given here.
DEFAULTS = {
    "kind": "request",
    "stream": False,
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0,
    "usage_estimated": False,
    "cost_micro_inr": 0,
    "saved_micro_inr": 0,
    "provider_ms": 0,
    "overhead_ms": 0,
    "cache": "off",
    "fallback": False,
    "attempts": [],
    "pii": {},
    "schema_repaired": False,
    "tags": {},
}
INSERT = """
INSERT INTO traces SELECT * FROM jsonb_populate_recordset(NULL::traces, $1::jsonb)
ON CONFLICT DO NOTHING
"""
# Errors caused by the event itself. Anything else is Postgres being unavailable: keep and retry.
BAD_ROW = (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError)

Entry = tuple[str, dict]


def parse(fields: dict) -> dict:
    event = json.loads(fields["e"])
    if not isinstance(event, dict):
        raise ValueError("event is not an object")
    given = {k: v for k, v in event.items() if v is not None or k not in DEFAULTS}
    return {**DEFAULTS, **given}


async def store(pool: asyncpg.Pool, redis: aioredis.Redis, entries: list[Entry]) -> int:
    """Writes one batch and acknowledges it. Raises, acknowledging nothing, if Postgres is down."""
    rows, dead = [], []
    for entry_id, fields in entries:
        try:
            rows.append((entry_id, parse(fields)))
        except (KeyError, TypeError, ValueError) as exc:
            dead.append((fields, f"unreadable: {exc}"))
    try:
        if rows:
            await pool.execute(INSERT, [row for _, row in rows])
    except BAD_ROW:
        for _, row in rows:
            try:
                await pool.execute(INSERT, [row])
            except BAD_ROW as exc:
                dead.append(({"e": json.dumps(row)}, str(exc)))
    async with redis.pipeline(transaction=True) as pipe:
        for fields, reason in dead:
            log.error("trace event moved to %s: %s", DEAD, reason)
            pipe.xadd(DEAD, {"e": fields.get("e", ""), "error": reason}, maxlen=1000)
        ids = [entry_id for entry_id, _ in entries]
        pipe.xack(STREAM, GROUP, *ids)
        pipe.xdel(STREAM, *ids)  # one consumer group, so a stored event has no other reader
        await pipe.execute()
    return len(entries) - len(dead)


async def _ensure_group(redis: aioredis.Redis) -> None:
    try:
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def run(pool: asyncpg.Pool, redis: aioredis.Redis, stop: asyncio.Event) -> None:
    """Runs until `stop` is set. `redis` must allow reads that block for BLOCK_MS."""
    consumer = f"{socket.gethostname()}-{os.getpid()}"
    loop = asyncio.get_running_loop()
    next_claim = 0.0
    delay = 0.5
    ready = False
    while not stop.is_set():
        try:
            if not ready:
                await _ensure_group(redis)
                ready = True
            entries: list[Entry] = []
            if loop.time() >= next_claim:
                # Take over events that a stopped worker, or a failed write here, left behind.
                claimed = await redis.xautoclaim(
                    STREAM, GROUP, consumer, min_idle_time=CLAIM_IDLE_MS, count=BATCH
                )
                entries = claimed[1]
                if len(entries) < BATCH:
                    next_claim = loop.time() + CLAIM_EVERY_S
            if not entries:
                reply = await redis.xreadgroup(
                    GROUP, consumer, {STREAM: ">"}, count=BATCH, block=BLOCK_MS
                )
                entries = reply[0][1] if reply else []
            while entries:
                try:
                    await store(pool, redis, entries)
                    break
                except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
                    if stop.is_set():
                        return  # still pending in Redis; the next worker claims it
                    log.exception("could not store %d traces, retrying", len(entries))
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 15)
            delay = 0.5
        except (RedisError, OSError) as exc:
            log.warning("trace stream unavailable, retrying: %s", exc)
            ready = False  # Redis may have restarted without the group
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)


def stop_on_signal() -> asyncio.Event:
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    return stop


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    stop = stop_on_signal()
    pool, redis = await create_pool(max_size=2), create_blocking_redis()
    try:
        await run(pool, redis, stop)
    finally:
        await redis.aclose()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
