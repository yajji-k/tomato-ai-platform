import os

import aiohttp
import asyncpg
import pytest
from agent_stub import StubGateway
from aiohttp import web

from agent import shop
from agent.llm import Gateway
from agent.prompt import PromptSource
from agent.runner import Agent
from tomato.common.db import create_pool
from tomato.common.migrate import migrate


@pytest.fixture(scope="session")
async def pool():
    """Each test makes its own demo customer, so the database needs no cleaning."""
    try:
        await migrate()
    except (OSError, asyncpg.PostgresError) as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"needs Postgres with pgvector at DATABASE_URL: {e}")
    pool = await create_pool()
    yield pool
    await pool.close()


@pytest.fixture
def new_chat(pool):
    async def make(persona: str):
        session_id = await shop.create_session(pool, persona)
        customer = await pool.fetchval(
            "SELECT customer_id FROM shop.agent_sessions WHERE id = $1", session_id
        )
        return session_id, customer, await shop.list_orders(pool, customer)

    return make


@pytest.fixture
async def stub():
    stub = StubGateway()
    app = web.Application()
    app.router.add_post("/v1/chat/completions", stub.chat)
    app.router.add_get("/api/prompts/refund-agent", stub.registry)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    stub.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    yield stub
    await runner.cleanup()


@pytest.fixture
async def agent(pool, stub):
    async with aiohttp.ClientSession() as http:
        yield Agent(
            pool,
            Gateway(http, stub.url, "tmt_test", "auto"),
            PromptSource(http, stub.url, "tmt_test"),
        )
