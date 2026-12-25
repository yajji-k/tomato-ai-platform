"""Control plane: uvicorn tomato.control.app:app --port 8001"""

import asyncio
from contextlib import asynccontextmanager

import aiohttp
from fastapi import FastAPI

from tomato.common.db import create_pool
from tomato.common.redis import create_redis
from tomato.common.registry import Registry
from tomato.common.settings import get_settings

from . import eval_hooks, evals, experiments, mcp, metrics, operations, prompts, teams, ui


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = await create_pool()
    app.state.redis = create_redis()
    app.state.registry = Registry.load(get_settings())
    async with aiohttp.ClientSession(trust_env=True) as session:
        await app.state.registry.discover(session)
        refresh = asyncio.create_task(app.state.registry.discover_forever(session))
        async with mcp.serving(app):
            yield
        refresh.cancel()
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="Tomato AI Platform: control plane", lifespan=lifespan)
app.include_router(eval_hooks.router)
app.include_router(teams.router)
app.include_router(operations.router)
for extra in (prompts, evals, experiments, metrics, ui):
    app.include_router(extra.router)
app.router.routes.append(mcp.route)


@app.get("/healthz")
async def healthz():
    return {"ok": True}
