"""The whole platform in one process, for a small host: uvicorn tomato.allinone:app --port 8080

Applies migrations, loads the seed prompts, serves the gateway and the control plane on one port,
stores traces and runs evals. The eval runner calls this same server, on $PORT (8080 if not set).
"""

import asyncio
import os
from contextlib import asynccontextmanager

from starlette.types import Receive, Scope, Send

from tomato.common.db import create_pool
from tomato.common.migrate import migrate
from tomato.common.redis import create_blocking_redis
from tomato.control.app import app as control
from tomato.control.seed import DIRECTORY, seed
from tomato.gateway.app import app as gateway
from tomato.worker import evals, traces


@asynccontextmanager
async def _everything():
    await migrate()
    stop = asyncio.Event()
    pool, redis = await create_pool(max_size=4), create_blocking_redis()
    try:
        await seed(pool, DIRECTORY)
        async with (
            control.router.lifespan_context(control),
            gateway.router.lifespan_context(gateway),
        ):
            own_url = f"http://127.0.0.1:{os.environ.get('PORT') or 8080}"
            workers = [
                asyncio.create_task(traces.run(pool, redis, stop)),
                asyncio.create_task(evals.run(pool, stop, own_url)),
            ]
            yield
            stop.set()
            await asyncio.gather(*workers)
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
