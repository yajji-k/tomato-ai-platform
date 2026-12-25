"""A stand-in for the gateway, and the fixtures the refund agent's tests share."""

import json

import aiohttp
import pytest
from aiohttp import web

from agent import shop
from agent.llm import Gateway
from agent.prompt import PromptSource
from agent.runner import Agent
from tomato.common.db import create_pool


def call(name: str, **arguments) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


def say(text: str) -> dict:
    return {"role": "assistant", "content": text}


class StubGateway:
    """Stands in for the gateway over real HTTP. `script` holds the replies, in order: a message,
    or an (HTTP status, error code) pair."""

    def __init__(self):
        self.script: list = []
        self.requests: list[tuple[dict, dict]] = []
        self.prompt: dict | None = None  # what the prompt registry returns

    async def chat(self, request: web.Request) -> web.Response:
        self.requests.append((dict(request.headers), await request.json()))
        reply = self.script.pop(0)
        if isinstance(reply, tuple):
            status, code = reply
            return web.json_response({"error": {"message": "x", "code": code}}, status=status)
        return web.json_response(
            {"choices": [{"message": reply}], "usage": {"total_tokens": 42}},
            headers={"X-Tomato-Trace-Id": f"tr_{len(self.requests)}", "X-Tomato-Provider": "stub"},
        )

    async def registry(self, _: web.Request) -> web.Response:
        return web.json_response(self.prompt or {}, status=200 if self.prompt else 404)


@pytest.fixture(scope="session")
async def pool(services):
    """Each test makes its own demo customer, so the database needs no cleaning."""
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
