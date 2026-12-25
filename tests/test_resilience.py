import asyncio

from conftest import sse_chunks

CHAOS = {"X-Tomato-Chaos": "fail-provider=alpha"}


def outcomes(trace: dict) -> list[tuple[str, str]]:
    return [(a["provider"], a["outcome"]) for a in trace["attempts"]]


async def test_chaos_falls_back_for_every_provider(gateway, new_team, control):
    key = await new_team()
    names = (await control.get("/api/eval/providers")).json()["providers"]
    assert names == ["alpha", "beta", "gamma"]
    for name in names:
        for stream in (False, True):
            headers = {"X-Tomato-Chaos": f"fail-provider={name}"}
            r = await gateway.chat(key, f"chaos {name}", headers, stream=stream)
            assert r.status_code == 200, r.text
            assert r.headers["x-tomato-provider"] != name
            assert r.headers["x-tomato-fallback"] == str(name == "alpha").lower()


async def test_chaos_retries_then_falls_back_and_never_calls_the_provider(gateway, new_team, mock):
    r = await gateway.chat(await new_team(), "chaos trace", CHAOS)
    t = await gateway.trace(r)
    assert outcomes(t) == [("alpha", "chaos"), ("alpha", "chaos"), ("beta", "ok")]
    assert t["fallback"] and t["cache"] == "bypass"
    assert (await mock.get("/alpha/calls")).json() == []


async def test_chaos_opens_a_breaker_for_that_team_only(gateway, new_team):
    key, other = await new_team(), await new_team()
    for i in range(3):
        assert (await gateway.chat(key, f"n{i}", CHAOS)).status_code == 200
    t = await gateway.trace(await gateway.chat(key, "breaker open", CHAOS))
    assert outcomes(t) == [("alpha", "breaker_open"), ("beta", "ok")]
    for team, headers in ((key, {}), (other, {})):
        r = await gateway.chat(team, "normal traffic", headers)
        assert r.headers["x-tomato-provider"] == "alpha"


async def test_chaos_with_every_provider_failing(gateway, new_team):
    headers = {"X-Tomato-Chaos": "fail-provider=alpha,beta,gamma"}
    r = await gateway.chat(await new_team(), "all down", headers)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "all_providers_failed"


async def test_a_single_500_is_retried_on_the_same_provider(gateway, new_team, mock):
    await mock.post("/alpha/control", json={"fail": 500, "times": 1})
    r = await gateway.chat(await new_team(), "flaky")
    assert r.headers["x-tomato-provider"] == "alpha"
    assert outcomes(await gateway.trace(r)) == [("alpha", "error"), ("alpha", "ok")]


async def test_timeout_falls_back(gateway, new_team, mock):
    await mock.post("/alpha/control", json={"delay_s": 5})
    for stream in (False, True):
        r = await gateway.chat(await new_team(), "slow", stream=stream)
        assert r.status_code == 200
        t = await gateway.trace(r)
        assert outcomes(t) == [("alpha", "timeout"), ("beta", "ok")]


async def test_429_cools_the_model_down_without_opening_the_breaker(
    gateway, new_team, mock, control
):
    key = await new_team()
    await mock.post("/alpha/control", json={"fail": 429, "retry_after": 30})
    first = await gateway.trace(await gateway.chat(key, "one"))
    assert outcomes(first) == [("alpha", "rate_limited"), ("beta", "ok")]
    second = await gateway.trace(await gateway.chat(key, "two"))
    assert outcomes(second) == [("alpha", "breaker_open"), ("beta", "ok")]
    providers = (await control.get("/api/admin/providers")).json()["providers"]
    assert providers[0]["breaker"]["state"] == "closed"


async def test_rejected_request_tries_another_provider_and_leaves_the_breaker_alone(
    gateway, new_team, mock, redis
):
    key = await new_team()
    await mock.post("/alpha/control", json={"fail": 400})
    r = await gateway.chat(key, "alpha says no")
    assert r.headers["x-tomato-provider"] == "beta"
    assert await redis.hget("breaker:live:alpha", "fail") in (None, "0")
    for name in ("beta", "gamma"):
        await mock.post(f"/{name}/control", json={"fail": 400})
    r = await gateway.chat(key, "all say no")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "provider_rejected_request"


async def test_breaker_opens_probes_and_closes(gateway, new_team, mock, control):
    key = await new_team()

    async def state() -> str:
        return (await control.get("/api/admin/providers")).json()["providers"][0]["breaker"][
            "state"
        ]

    await mock.post("/alpha/control", json={"fail": 503})
    for i in range(3):
        assert (await gateway.chat(key, f"outage {i}")).status_code == 200
    assert await state() == "open"
    before = len((await mock.get("/alpha/calls")).json())
    await gateway.chat(key, "while open")
    assert len((await mock.get("/alpha/calls")).json()) == before

    await asyncio.sleep(1.1)  # cooldown over, still broken: one probe, then open for longer
    t = await gateway.trace(await gateway.chat(key, "failed probe"))
    assert outcomes(t)[0] == ("alpha", "error")
    assert len((await mock.get("/alpha/calls")).json()) == before + 1
    assert await state() == "open"

    await mock.post("/alpha/control", json={})
    await asyncio.sleep(2.1)
    r = await gateway.chat(key, "good probe")
    assert r.headers["x-tomato-provider"] == "alpha"
    assert await state() == "closed"


async def test_stream_that_breaks_midway_reports_an_error(gateway, new_team, mock):
    await mock.post("/alpha/control", json={"cut_after": 5})
    r = await gateway.chat(await new_team(), "long", stream=True)
    assert "stream_interrupted" in r.text and "[DONE]" not in r.text
    t = await gateway.trace(r)
    assert (t["status"], t["error_code"]) == ("error", "stream_interrupted")
    assert t["completion_tokens"] > 0


async def test_stream_that_breaks_before_output_falls_back(gateway, new_team, mock):
    await mock.post("/alpha/control", json={"cut_after": 0})
    r = await gateway.chat(await new_team(), "early cut", stream=True)
    text = "".join(c["choices"][0]["delta"].get("content") or "" for c in sse_chunks(r))
    assert text == "echo: early cut"
    assert r.headers["x-tomato-provider"] == "beta"
