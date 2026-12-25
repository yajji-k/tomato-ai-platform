import asyncio

import pytest
import redis.asyncio as aioredis

from tomato.common.redis import BatchingRedis, create_redis


@pytest.fixture
async def client(services):
    r = create_redis()
    yield r
    await r.aclose()


async def test_commands_sent_together_share_a_round_trip(client, monkeypatch):
    pipelines = []
    make = BatchingRedis.pipeline
    monkeypatch.setattr(
        BatchingRedis, "pipeline", lambda *a, **kw: pipelines.append(1) or make(*a, **kw)
    )
    counts = await asyncio.gather(*(client.incr("batch:n") for _ in range(50)))
    assert sorted(counts) == list(range(1, 51))
    assert len(pipelines) == 1
    await client.delete("batch:n")


async def test_one_failing_command_does_not_affect_the_others(client):
    await client.set("batch:text", "x")
    good, bad, stats = await asyncio.gather(
        client.get("batch:text"),
        client.incr("batch:text"),
        client.hgetall("batch:none"),
        return_exceptions=True,
    )
    assert good == "x" and stats == {}
    assert isinstance(bad, aioredis.ResponseError)
    await client.delete("batch:text")


async def test_scripts_are_loaded_when_redis_has_forgotten_them(client):
    double = client.register_script("return tonumber(ARGV[1]) * 2")
    await client.script_flush()
    assert await asyncio.gather(*(double(args=[i]) for i in range(5))) == [0, 2, 4, 6, 8]


async def test_a_caller_that_gives_up_does_not_affect_the_others(client):
    leaving = asyncio.ensure_future(client.ping())
    staying = asyncio.ensure_future(client.ping())
    await asyncio.sleep(0)
    leaving.cancel()
    assert await staying is True


async def test_every_caller_hears_about_an_outage():
    down = BatchingRedis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
    results = await asyncio.gather(*(down.ping() for _ in range(3)), return_exceptions=True)
    assert all(isinstance(r, aioredis.ConnectionError) for r in results)
    await down.aclose()
