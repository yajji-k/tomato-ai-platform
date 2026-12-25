"""Sends trace events to Redis without ever holding up a request."""

import asyncio
import logging

import orjson
import redis.asyncio as aioredis

log = logging.getLogger("tomato.gateway")

STREAM = "tomato:traces"
MAX_QUEUED = 10_000
MAX_STREAM = 200_000
BATCH = 200


class TraceEmitter:
    def __init__(self, redis: aioredis.Redis):
        self.redis = redis
        self.dropped = 0
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(MAX_QUEUED)

    def emit(self, event: dict) -> None:
        try:
            self._queue.put_nowait(orjson.dumps({"v": 1, **event}))
        except asyncio.QueueFull:  # Redis has been down for a while; serving matters more
            self.dropped += 1

    async def run(self) -> None:
        while True:
            await self._send([await self._queue.get()])

    async def _send(self, batch: list[bytes]) -> None:
        while len(batch) < BATCH and not self._queue.empty():
            batch.append(self._queue.get_nowait())
        while True:
            try:
                async with self.redis.pipeline(transaction=False) as p:
                    for event in batch:
                        p.xadd(STREAM, {"e": event}, maxlen=MAX_STREAM, approximate=True)
                    await p.execute()
                return
            except (aioredis.RedisError, OSError) as e:
                log.warning("trace send failed, will retry: %s", type(e).__name__)
                await asyncio.sleep(1)

    async def flush(self, timeout_s: float = 5) -> None:
        """On shutdown, sends what is still queued."""
        try:
            async with asyncio.timeout(timeout_s):
                while not self._queue.empty():
                    await self._send([])
        except TimeoutError:
            log.warning("%d traces lost at shutdown", self._queue.qsize())
