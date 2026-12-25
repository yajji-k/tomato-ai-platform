import asyncio

import openai
import pytest
from conftest import PORTS, sse_chunks

TOOL = {
    "type": "function",
    "function": {
        "name": "get_order",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}},
    },
}


def sdk(key: str) -> openai.AsyncOpenAI:
    return openai.AsyncOpenAI(
        api_key=key, base_url=f"http://127.0.0.1:{PORTS['gateway']}/v1", max_retries=0
    )


async def test_openai_sdk_plain_stream_and_tools(gateway, new_team):
    client = sdk(await new_team())
    answer = await client.chat.completions.create(
        model="auto", messages=[{"role": "user", "content": "hello there"}]
    )
    assert answer.choices[0].message.content == "echo: hello there"
    assert answer.choices[0].finish_reason == "stop"
    assert answer.usage.prompt_tokens == 2 and answer.usage.completion_tokens == 3

    stream = await client.chat.completions.create(
        model="auto",
        messages=[{"role": "user", "content": "stream this please"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    chunks = [c async for c in stream]
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert text == "echo: stream this please"
    assert chunks[-1].usage.total_tokens == 7
    assert len({c.id for c in chunks}) == 1

    for streaming in (False, True):
        answer = await client.chat.completions.create(
            model="auto",
            messages=[{"role": "user", "content": "use-tool now"}],
            tools=[TOOL],
            stream=streaming,
        )
        if streaming:
            parts = [c.choices[0] async for c in answer]
            call = next(p.delta.tool_calls[0] for p in parts if p.delta.tool_calls)
            assert parts[-1].finish_reason == "tool_calls"
        else:
            call = answer.choices[0].message.tool_calls[0]
            assert answer.choices[0].finish_reason == "tool_calls"
        assert call.function.name == "get_order"
        assert "TMT-1001" in call.function.arguments


async def test_usage_chunk_only_when_asked(gateway, new_team):
    r = await gateway.chat(await new_team(), "no usage wanted", stream=True)
    assert not any(c.get("usage") for c in sse_chunks(r))


@pytest.mark.parametrize("key", ["", "tmt_wrong"])
async def test_bad_key(gateway, key):
    r = await gateway.chat(key, "hi") if key else await gateway.client.post("/v1/chat/completions")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize(
    "body",
    [
        {"messages": []},
        {"messages": "hi"},
        {"messages": [{"content": "no role"}]},
        {"messages": [{"role": "user", "content": 5}]},
        {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 0},
        {"messages": [{"role": "user", "content": "hi"}], "n": 2},
        {"messages": [{"role": "user", "content": "hi"}], "tools": "x"},
        {"messages": [{"role": "user", "content": "hi"}], "response_format": {"type": "xml"}},
    ],
)
async def test_malformed_requests(gateway, new_team, body):
    r = await gateway.client.post(
        "/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {await new_team()}"}
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"


async def test_policies_routes_and_known_models(gateway, control, admin_team):
    team_id, key = await admin_team()
    expected = {
        "auto": "alpha-small",  # the team's policy is cheapest
        "cheapest": "alpha-small",
        "best": "alpha-large",
        "gamma-base": "gamma-base",
        "gamma/gamma-base": "gamma-base",
        "no-such-model": "alpha-small",
    }
    for i, (name, model) in enumerate(expected.items()):
        r = await gateway.chat(key, f"route {i}", model=name)
        assert (r.status_code, r.headers["x-tomato-model"]) == (200, model), name

    route = {"policy": "best", "models": ["beta-turbo", "gamma-base"]}
    assert (await control.put(f"/api/admin/teams/{team_id}/routes/chat", json=route)).is_success
    await asyncio.sleep(0.1)  # the change notice travels through Redis
    r = await gateway.chat(key, "via the route", model="chat")
    assert r.headers["x-tomato-model"] == "gamma-base"
    trace = await gateway.trace(r)
    assert (trace["route"], trace["policy"]) == ("chat", "best")


async def test_settings_change_and_key_revocation_apply_at_once(gateway, control, admin_team):
    team_id, key = await admin_team()
    assert (await gateway.chat(key, "before")).status_code == 200
    await control.patch(f"/api/admin/teams/{team_id}", json={"policy": "best"})
    await asyncio.sleep(0.1)
    assert (await gateway.chat(key, "after")).headers["x-tomato-model"] == "alpha-large"
    keys = (await control.get(f"/api/admin/teams/{team_id}/keys")).json()["keys"]
    await control.delete(f"/api/admin/keys/{keys[0]['id']}")
    await asyncio.sleep(0.1)
    assert (await gateway.chat(key, "revoked")).status_code == 401


async def test_unknown_fields_do_not_reach_providers(gateway, new_team, mock):
    await gateway.chat(await new_team(), "hi", user="u1", metadata={"a": "b"}, logit_bias={"1": 1})
    sent = (await mock.get("/alpha/calls")).json()[-1]
    assert set(sent) == {"model", "messages", "stream"}


async def test_trace_describes_the_request(gateway, new_team):
    r = await gateway.chat(
        await new_team(),
        "trace me",
        {"X-Tomato-Session": "run-1", "X-Tomato-Prompt": "refund@3", "X-Tomato-Kind": "eval"},
    )
    t = await gateway.trace(r)
    assert (t["status"], t["provider"], t["cache"], t["fallback"]) == ("ok", "alpha", "miss", False)
    assert (t["session_id"], t["prompt_name"], t["prompt_version"]) == ("run-1", "refund", 3)
    assert t["kind"] == "eval"
    assert t["total_tokens"] == r.json()["usage"]["total_tokens"]
    assert t["latency_ms"] >= t["provider_ms"] > 0
    assert t["request_preview"] == "user: trace me"
    assert t["response_preview"] == "echo: trace me"


async def test_client_that_leaves_mid_stream_is_still_charged(gateway, new_team, mock):
    key = await new_team()
    await mock.post("/alpha/control", json={"token_delay_s": 0.02})
    async with gateway.client.stream(
        "POST",
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "long"}], "stream": True},
        headers={"Authorization": f"Bearer {key}"},
    ) as r:
        async for _ in r.aiter_lines():
            break
    t = await gateway.trace(r)
    assert t["status"] == "cancelled" and t["usage_estimated"]
    assert (await gateway.usage(key))["tokens"] == t["total_tokens"] > 0
