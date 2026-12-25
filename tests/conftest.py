"""Runs the real services against Postgres and Redis, with fake providers.

Needs TEST_DATABASE_URL (a database this suite may wipe) and TEST_REDIS_URL.
"""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import asyncpg
import httpx
import orjson
import pytest
import redis.asyncio as aioredis
from agent_stub import agent, new_chat, pool, stub  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parents[1]
DB = os.environ.get("TEST_DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato_test")
REDIS = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/5")
PORTS = {"mock": 19100, "gateway": 18000, "control": 18001}
ENV = {
    "DATABASE_URL": DB,
    "REDIS_URL": REDIS,
    "ADMIN_TOKEN": "test-admin",
    "EVAL_HOOKS_ENABLED": "true",
    "PROVIDERS_FILE": str(ROOT / "config" / "providers.mock.yaml"),
    "MOCK_LLM_URL": f"http://127.0.0.1:{PORTS['mock']}",
    "BREAKER_OPEN_S": "1",
    "NO_PROXY": "127.0.0.1,localhost",
}
os.environ.update(ENV)


@pytest.fixture(scope="session")
def services():
    async def prepare():
        conn = await asyncpg.connect(DB)
        await conn.execute(
            "DROP SCHEMA IF EXISTS shop CASCADE; DROP SCHEMA public CASCADE; CREATE SCHEMA public"
        )
        await conn.close()
        r = aioredis.from_url(REDIS)
        await r.flushdb()
        await r.aclose()

    asyncio.run(prepare())
    subprocess.run([sys.executable, "-m", "tomato.common.migrate"], cwd=ROOT, check=True)
    apps = {
        "mock": "tomato.mockllm.app:app",
        "gateway": "tomato.gateway.app:app",
        "control": "tomato.control.app:app",
    }
    running = [
        subprocess.Popen(
            [sys.executable, "-m", "uvicorn", target, "--port", str(PORTS[name])]
            + ["--log-level", "warning"],
            cwd=ROOT,
        )
        for name, target in apps.items()
    ]
    try:
        for port in (PORTS["gateway"], PORTS["control"]):
            for _ in range(100):
                try:
                    if httpx.get(f"http://127.0.0.1:{port}/healthz").status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            else:
                raise RuntimeError(f"nothing answered on port {port}")
        yield
    finally:
        for p in running:
            p.terminate()
        for p in running:
            p.wait(10)


@pytest.fixture
async def redis(services):
    r = aioredis.from_url(REDIS, decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def db(services):
    conn = await asyncpg.connect(DB)
    yield conn
    await conn.close()


@pytest.fixture
async def mock(services):
    async with httpx.AsyncClient(base_url=ENV["MOCK_LLM_URL"], trust_env=False) as c:
        await c.post("/reset")
        yield c
        await c.post("/reset")


@pytest.fixture
async def control(services):
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{PORTS['control']}",
        headers={"Authorization": "Bearer test-admin"},
        trust_env=False,
    ) as c:
        yield c


class Gateway:
    def __init__(self, client: httpx.AsyncClient, redis: aioredis.Redis):
        self.client, self.redis = client, redis

    async def chat(self, key: str, text: str | list, headers: dict | None = None, **body):
        messages = [{"role": "user", "content": text}] if isinstance(text, str) else text
        return await self.client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": messages, **body},
            headers={"Authorization": f"Bearer {key}", **(headers or {})},
        )

    async def usage(self, key: str) -> dict:
        r = await self.client.get("/v1/usage", headers={"Authorization": f"Bearer {key}"})
        return r.json()

    async def trace(self, response: httpx.Response) -> dict:
        """The trace event as it reached the queue."""
        wanted = response.headers["x-tomato-trace-id"]
        for _ in range(100):
            for _, entry in await self.redis.xrevrange("tomato:traces", count=300):
                event = orjson.loads(entry["e"])
                if event["trace_id"] == wanted:
                    return event
            await asyncio.sleep(0.02)
        raise AssertionError(f"no trace for {wanted}")


@pytest.fixture
async def gateway(services, redis, mock):
    # Breakers are shared, so one test's failures must not leak into the next.
    for pattern in ("breaker:*", "cool:*", "lat:*"):
        async for key in redis.scan_iter(pattern):
            await redis.delete(key)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{PORTS['gateway']}", timeout=30, trust_env=False
    ) as c:
        yield Gateway(c, redis)


@pytest.fixture
def new_team(control):
    async def make(**limits) -> str:
        r = await control.post("/api/eval/team", json=limits)
        assert r.status_code == 200, r.text
        return r.json()["api_key"]

    return make


@pytest.fixture
def admin_team(control):
    """Returns (team id, key) for a team with any admin setting."""
    count = 0

    async def make(**settings) -> tuple[str, str]:
        nonlocal count
        count += 1
        name = f"team-{time.time_ns()}-{count}"
        r = await control.post("/api/admin/teams", json={"name": name, **settings})
        assert r.status_code == 201, r.text
        team_id = r.json()["id"]
        r = await control.post(f"/api/admin/teams/{team_id}/keys", json={})
        return team_id, r.json()["api_key"]

    return make


def sse_chunks(response: httpx.Response) -> list[dict]:
    lines = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    return [orjson.loads(line) for line in lines[:-1]]
