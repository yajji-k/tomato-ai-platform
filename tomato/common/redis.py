import asyncio
from typing import Any

import redis.asyncio as aioredis

from .settings import get_settings


class BatchingRedis(aioredis.Redis):
    """Sends commands issued in the same turn of the event loop as one pipeline.

    When many requests arrive together, each step they all take costs one round trip instead of one
    per request. Every command still gets its own result or error. Don't run blocking commands on
    it: they would hold up the others in their batch.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._queued: list[tuple[tuple, dict, asyncio.Future]] = []
        self._sending: set[asyncio.Task] = set()

    async def execute_command(self, *args, **options) -> Any:
        future = asyncio.get_running_loop().create_future()
        self._queued.append((args, options, future))
        if len(self._queued) == 1:
            task = asyncio.create_task(self._send_queued())
            self._sending.add(task)
            task.add_done_callback(self._sending.discard)
        return await future

    async def _send_queued(self) -> None:
        batch, self._queued = self._queued, []
        try:
            if len(batch) == 1:
                args, options, _ = batch[0]
                results = [await super().execute_command(*args, **options)]
            else:
                async with self.pipeline(transaction=False) as p:
                    for args, options, _ in batch:
                        p.execute_command(*args, **options)
                    results = await p.execute(raise_on_error=False)
        except asyncio.CancelledError:
            for _, _, future in batch:
                future.cancel()
            raise
        except Exception as e:
            results = [e] * len(batch)
        for (_, _, future), result in zip(batch, results, strict=True):
            if future.done():  # the caller gave up waiting
                continue
            if isinstance(result, Exception):
                future.set_exception(result)
            else:
                future.set_result(result)


def create_redis() -> aioredis.Redis:
    return BatchingRedis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
        max_connections=200,
    )


def create_blocking_redis() -> aioredis.Redis:
    """For consumers that block on a read longer than the normal socket timeout."""
    return aioredis.from_url(get_settings().redis_url, decode_responses=True)
