"""Shadow and A/B experiments through the real gateway, with fake providers.

Teams use the 'cheapest' policy, so alpha-small answers unless an experiment says otherwise.
"""

import asyncio
import json
import time

import orjson
import pytest
from support import sse_chunks

from tomato.gateway.shadow import read_verdict, same_answer


@pytest.fixture
def start(control):
    async def make(team_id, kind="shadow", candidate="beta/beta-turbo", percent=100, **more):
        body = {"team_id": team_id, "name": "try", "kind": kind, "candidate": candidate}
        r = await control.post("/api/admin/experiments", json={**body, "percent": percent, **more})
        assert r.status_code == 201, r.text
        await asyncio.sleep(0.1)  # the gateway hears about it through Redis
        return r.json()["id"]

    return make


async def events(redis, experiment_id: str, count: int, kind: str = "shadow") -> list[dict]:
    found = []
    for _ in range(150):
        found = [
            e
            for _, entry in await redis.xrange("tomato:traces")
            if (e := orjson.loads(entry["e"]))["tags"].get("experiment") == experiment_id
            and e["kind"] == kind
        ]
        if len(found) >= count:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError(f"{len(found)} events, wanted {count}")


async def beta_calls(mock) -> list[dict]:
    return (await mock.get("/beta/calls")).json()


async def test_shadow_copies_the_request_and_nobody_sees_it(gateway, admin_team, start, redis):
    team_id, key = await admin_team()
    experiment = await start(team_id)
    r = await gateway.chat(key, "call me on 9876543210 please")
    assert r.headers["x-tomato-model"] == "alpha-small"
    [copy] = await events(redis, experiment, 1)
    assert copy["model"] == "beta-turbo" and copy["status"] == "ok"
    assert copy["tags"]["shadow_of"] == r.headers["x-tomato-trace-id"]
    assert copy["tags"]["same"] is True
    assert copy["tags"]["primary"]["model"] == "alpha/alpha-small"
    assert "9876543210" not in json.dumps(copy)
    # The platform pays for the copy, not the team.
    real = await gateway.trace(r)
    usage = await gateway.usage(key)
    assert usage["requests"] == 1 and usage["tokens"] == real["total_tokens"]
    assert await redis.hget(f"shadow:{experiment}", "cost") == str(copy["cost_micro_inr"])


async def test_shadow_streams_and_cache_hits(gateway, admin_team, start, redis, mock):
    team_id, key = await admin_team()
    experiment = await start(team_id)
    r = await gateway.chat(key, "stream a greeting", stream=True)
    assert "".join(c["choices"][0]["delta"].get("content") or "" for c in sse_chunks(r))
    [copy] = await events(redis, experiment, 1)
    assert copy["tags"]["same"] is True and copy["stream"] is False
    await asyncio.sleep(0.1)
    r = await gateway.chat(key, "stream a greeting")
    assert r.headers["x-tomato-cache"] == "hit"
    await asyncio.sleep(0.2)
    assert len(await beta_calls(mock)) == 1  # no model answered, so there is nothing to compare


async def test_a_slow_or_broken_candidate_never_touches_real_traffic(
    gateway, admin_team, start, redis, mock
):
    team_id, key = await admin_team(cache_enabled=False)
    await start(team_id)
    await mock.post("/beta/control", json={"delay_s": 1.5})
    began = time.monotonic()
    for i in range(80):  # more than the queue holds
        r = await gateway.chat(key, f"message {i}")
        assert r.status_code == 200 and r.headers["x-tomato-fallback"] == "false"
    assert time.monotonic() - began < 3

    await mock.post("/beta/control", json={})  # lets the copies still waiting finish quickly
    team_id, key = await admin_team(cache_enabled=False)
    experiment = await start(team_id, candidate="gamma/gamma-base")
    await mock.post("/gamma/control", json={"fail": 503})
    for i in range(12):
        assert (await gateway.chat(key, f"message {i}")).status_code == 200
    await events(redis, experiment, 5)
    await asyncio.sleep(0.2)
    # Its own breaker opened and stopped the copies. The one for real traffic never noticed.
    assert await redis.hget("breaker:shadow:gamma", "state") == "open"
    assert not await redis.exists("breaker:live:gamma")
    await redis.delete("breaker:shadow:gamma")


async def test_a_rate_limited_candidate_is_paused_only_for_copies(
    gateway, admin_team, start, redis, mock
):
    team_id, key = await admin_team(cache_enabled=False)
    experiment = await start(team_id, candidate="gamma/gamma-base")
    await mock.post("/gamma/control", json={"fail": 429, "times": 1, "retry_after": 2})
    await gateway.chat(key, "one")
    [copy] = await events(redis, experiment, 1)
    assert copy["error_code"] == "shadow_rate_limited"
    await gateway.chat(key, "two")
    await asyncio.sleep(0.2)
    assert len((await mock.get("/gamma/calls")).json()) == 1
    assert not await redis.exists("cool:gamma/gamma-base")
    r = await gateway.chat(key, "three", model="gamma-base")
    assert r.headers["x-tomato-model"] == "gamma-base"
    await asyncio.sleep(2)  # so the pause doesn't reach the next test


async def test_shadow_stops_at_its_budget_even_if_redis_forgets(
    gateway, admin_team, start, redis, mock, db
):
    team_id, key = await admin_team(cache_enabled=False)
    experiment = await start(team_id, budget_inr=0.0001)
    await gateway.chat(key, "a few words to pay for")
    await events(redis, experiment, 1)
    await gateway.chat(key, "no money left for this")
    await asyncio.sleep(0.2)
    assert len(await beta_calls(mock)) == 1

    # No worker runs in these tests, so the stored trace is written by hand.
    await db.execute(
        "INSERT INTO traces (trace_id, kind, ts, team_id, route, requested_model, status, "
        "http_status, latency_ms, cost_micro_inr, tags) VALUES "
        "($1, 'shadow', now(), $2, 'default', 'auto', 'ok', 200, 1, 500, $3)",
        f"tr_{experiment}", team_id, json.dumps({"experiment": experiment}),
    )  # fmt: skip
    await redis.delete(f"shadow:{experiment}")
    await gateway.chat(key, "still no money left")
    await asyncio.sleep(0.2)
    assert len(await beta_calls(mock)) == 1
    assert await redis.hget(f"shadow:{experiment}", "cost") == "500"


async def test_judge_sees_both_answers_in_a_fair_order(gateway, admin_team, start, redis, mock):
    team_id, key = await admin_team(cache_enabled=False)
    experiment = await start(team_id, judge_model="gamma/gamma-base")
    script = [{"content": "candidate says hi"}] * 12
    await mock.post("/beta/control", json={"script": script})
    # The judge always prefers whichever answer comes first.
    verdicts = [{"content": '{"winner": "A", "reason": "first"}'}] * 12
    await mock.post("/gamma/control", json={"script": verdicts})
    for i in range(12):
        await gateway.chat(key, f"question {i}")
    found = await events(redis, experiment, 24)
    judged = [e for e in found if "judges" in e["tags"]]
    assert len(judged) == 12
    prompts = [c["messages"][1]["content"] for c in (await mock.get("/gamma/calls")).json()]
    by_question = {p.split("user: ")[1].split("\n")[0]: p for p in prompts}
    copies = {e["trace_id"]: e for e in found if "shadow_of" in e["tags"]}
    for e in judged:
        question = copies[e["tags"]["judges"]]["request_preview"].removeprefix("user: ")
        first = by_question[question].split("<answer_A>\n")[1].split("\n")[0]
        assert e["tags"]["verdict"] == ("candidate" if "candidate" in first else "primary")


async def test_evals_chaos_and_other_routes_stay_out(gateway, admin_team, start, control, mock):
    team_id, key = await admin_team(cache_enabled=False)
    await control.put(f"/api/admin/teams/{team_id}/routes/support", json={"policy": "cheapest"})
    await start(team_id, route="support")
    await start(team_id, kind="ab", candidate="gamma/gamma-base", route="support")
    await gateway.chat(key, "not that route")
    await gateway.chat(key, "an eval", model="support", headers={"X-Tomato-Kind": "eval"})
    chaos = {"X-Tomato-Chaos": "fail-provider=gamma"}
    r = await gateway.chat(key, "chaos", model="support", headers=chaos)
    assert "x-tomato-experiment" not in r.headers
    await asyncio.sleep(0.2)
    assert await beta_calls(mock) == [] and (await mock.get("/gamma/calls")).json() == []
    r = await gateway.chat(key, "this route", model="support")
    assert r.headers["x-tomato-model"] == "gamma-base"


async def test_ab_splits_traffic_and_keeps_a_session_in_its_arm(gateway, admin_team, start, redis):
    team_id, key = await admin_team(cache_enabled=False)
    experiment = await start(team_id, kind="ab", percent=50)
    models = []
    for i in range(60):
        r = await gateway.chat(key, f"message {i}")
        arm = r.headers["x-tomato-experiment"].split("/")[1]
        assert (arm == "candidate") == (r.headers["x-tomato-model"] == "beta-turbo")
        models.append(arm)
    assert 15 <= models.count("candidate") <= 45
    for n in range(4):
        headers = {"X-Tomato-Session": f"s{n}"}
        arms = {
            (await gateway.chat(key, f"turn {i}", headers=headers)).headers["x-tomato-experiment"]
            for i in range(5)
        }
        assert len(arms) == 1
    found = await events(redis, experiment, 80, kind="request")
    assert {e["tags"]["arm"] for e in found} == {"control", "candidate"}
    # A caller that names a model gets that model.
    r = await gateway.chat(key, "pinned", model="alpha-large")
    assert r.headers["x-tomato-model"] == "alpha-large" and "x-tomato-experiment" not in r.headers


async def test_ab_falls_back_when_the_candidate_fails(gateway, admin_team, start, mock):
    team_id, key = await admin_team()
    await start(team_id, kind="ab")
    await mock.post("/beta/control", json={"fail": 503})
    r = await gateway.chat(key, "still answered")
    assert r.status_code == 200 and r.headers["x-tomato-model"] == "alpha-small"
    assert r.headers["x-tomato-fallback"] == "true"


async def test_arms_do_not_share_cached_answers(gateway, admin_team, start, control):
    team_id, key = await admin_team()
    experiment = await start(team_id, kind="ab", percent=50)
    seen = {}
    for i in range(40):  # sessions land in both arms
        r = await gateway.chat(key, "What is a mango?", headers={"X-Tomato-Session": f"c{i}"})
        arm = r.headers["x-tomato-experiment"].split("/")[1]
        if arm not in seen:
            assert r.headers["x-tomato-cache"] == "miss"
            await asyncio.sleep(0.1)
        seen[arm] = r.json()["model"]
    assert seen == {"control": "alpha-small", "candidate": "beta-turbo"}
    r = await control.post(f"/api/admin/experiments/{experiment}/stop")
    assert r.json()["status"] == "stopped"
    await asyncio.sleep(0.1)
    r = await gateway.chat(key, "What is a mango?")
    assert "x-tomato-experiment" not in r.headers and r.json()["model"] == "alpha-small"


def test_same_answer():
    def call(arguments):
        return {"tool_calls": [{"function": {"name": "f", "arguments": arguments}}]}

    assert same_answer({"content": "Hello, World!"}, {"content": "hello world"})
    assert not same_answer({"content": "It is 1.5"}, {"content": "It is 15"})
    assert same_answer({"content": '{"a": 1, "b": 2}'}, {"content": '{"b":2,"a":1}'})
    assert same_answer(call('{"a": 1}'), call('{"a":1}'))
    assert not same_answer(call('{"a": 1}'), {"content": "no"})
    assert same_answer({"content": "", "tool_calls": True}, call("{}")) is None


def test_read_verdict():
    assert read_verdict('```json\n{"winner": "B", "reason": "x"}\n```') == ("b", "x")
    assert read_verdict('{"winner": "both"}')[0] is None
    assert read_verdict("I like A")[0] is None
    assert read_verdict("{A} is {better}")[0] is None
