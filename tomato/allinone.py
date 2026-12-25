"""The whole platform in one process, for a small host: uvicorn tomato.allinone:app --port 8080

Applies migrations, loads the seed prompts, serves the gateway, the control plane and the refund
agent on one port, stores traces and runs evals. The agent and the eval runner still call the
gateway over HTTP, so GATEWAY_URL and CONTROL_URL must be this server's own address.
"""

import asyncio
from contextlib import asynccontextmanager

from starlette.types import Receive, Scope, Send

from agent.app import app as agent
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
            agent.router.lifespan_context(agent),
        ):
            workers = [
                asyncio.create_task(traces.run(pool, redis, stop)),
                asyncio.create_task(evals.run(pool, stop)),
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
    if path.startswith("/v1/") or path in ("/healthz", "/readyz"):
        target = gateway
    elif path == "/agent" or path.startswith("/agent/"):
        target = agent
    else:
        target = control
    await target(scope, receive, send)
