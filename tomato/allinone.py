"""The whole platform in one process, for a small host: uvicorn tomato.allinone:app --port 8080

Applies migrations, serves the gateway and the control plane on one port, and stores traces.
"""

import asyncio
from contextlib import asynccontextmanager

from starlette.types import Receive, Scope, Send

from tomato.common.db import create_pool
from tomato.common.migrate import migrate
from tomato.common.redis import create_blocking_redis
from tomato.control.app import app as control
from tomato.gateway.app import app as gateway
from tomato.worker import traces


@asynccontextmanager
async def _everything():
    await migrate()
    stop = asyncio.Event()
    pool, redis = await create_pool(max_size=2), create_blocking_redis()
    try:
        async with (
            control.router.lifespan_context(control),
            gateway.router.lifespan_context(gateway),
        ):
            worker = asyncio.create_task(traces.run(pool, redis, stop))
            yield
            stop.set()
            await worker
    finally:
        await redis.aclose()
        await pool.close()


async def _lifespan(receive: Receive, send: Send) -> None:
    await receive()
    try:
        async with _everything():
            await send({"type": "lifespan.startup.complete"})
            await receive()
    except BaseException as e:
        await send({"type": "lifespan.startup.failed", "message": repr(e)})
        raise
    await send({"type": "lifespan.shutdown.complete"})


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] == "lifespan":
        await _lifespan(receive, send)
        return
    path = scope.get("path", "")
    target = gateway if path.startswith("/v1/") or path in ("/healthz", "/readyz") else control
    await target(scope, receive, send)
