"""Registry, evals, traces and metrics against a real Postgres and Redis.

Needs a database named tomato_ops_test and uses Redis database 9, which it empties.
"""

import os
from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncpg
import httpx
import pytest
import redis.asyncio as aioredis
from fastapi import FastAPI

from tomato.common.db import _setup
from tomato.common.registry import Model, Provider, Registry
from tomato.common.settings import ROOT
from tomato.control import deps, evals, experiments, metrics, prompts, ui

DATABASE = os.environ.get(
    "OPS_TEST_DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato_ops_test"
)
REDIS = os.environ.get("OPS_TEST_REDIS_URL", "redis://localhost:6379/9")


@pytest.fixture(scope="session")
async def pool():
    pool = await asyncpg.create_pool(DATABASE, min_size=1, max_size=8, init=_setup)
    # The pool's codecs need no schema, so it can be rebuilt from the migrations here.
    await pool.execute(
        "DROP SCHEMA IF EXISTS shop CASCADE; DROP SCHEMA public CASCADE; CREATE SCHEMA public"
    )
    for path in sorted((ROOT / "migrations").glob("*.sql")):
        await pool.execute(path.read_text())
    yield pool
    await pool.close()


@pytest.fixture
async def redis():
    client = aioredis.from_url(REDIS, decode_responses=True)
    await client.flushdb()
    yield client
    await client.aclose()


@pytest.fixture(autouse=True)
async def clean(pool):
    await pool.execute("TRUNCATE teams, traces, prompts, eval_datasets CASCADE")


@asynccontextmanager
async def _client(pool, redis):
    app = FastAPI()
    for module in (prompts, evals, experiments, metrics, ui):
        app.include_router(module.router)
    models = {n: Model(provider="mock", name=n) for n in ("small", "large")}
    provider = Provider("mock", "http://unused", None, frozenset(), models=models)
    app.state.pool, app.state.redis = pool, redis
    app.state.registry = Registry({"mock": provider}, 90)
    app.dependency_overrides[deps.require_admin] = lambda: None
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
async def api(pool, redis):
    async with _client(pool, redis) as client:
        yield client


@pytest.fixture
async def team(pool):
    from tomato.common.keys import new_key

    key, key_hash, prefix = new_key()
    team_id = await pool.fetchval("INSERT INTO teams (name) VALUES ('support') RETURNING id")
    await pool.execute(
        "INSERT INTO api_keys (team_id, key_hash, prefix) VALUES ($1, $2, $3)",
        team_id, key_hash, prefix,
    )  # fmt: skip
    return SimpleNamespace(id=team_id, headers={"Authorization": f"Bearer {key}"})
