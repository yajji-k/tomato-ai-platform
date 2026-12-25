"""The agent through the real gateway. Only the provider behind it is fake."""

import aiohttp
import orjson
from agent_stub import call, say
from conftest import PORTS

from agent import shop
from agent.llm import Gateway
from agent.prompt import PromptSource
from agent.runner import Agent


async def test_refund_through_the_gateway_with_a_provider_down(
    pool, gateway, mock, redis, admin_team, new_chat
):
    team_id, key = await admin_team(policy="cheapest")
    session_id, _, orders = await new_chat("vikram")
    script = [
        call("list_orders"),
        call("issue_refund", order_id=orders[0]["order_id"], reason="late"),
        say("I've refunded ₹160 to your card."),
    ]
    await mock.post("/alpha/control", json={"script": script})
    await mock.post("/beta/control", json={"script": [say("You're welcome!")]})
    steps = []

    async def emit(event):
        steps.append(event["step"])

    async with aiohttp.ClientSession() as http:
        url = f"http://127.0.0.1:{PORTS['gateway']}"
        control = f"http://127.0.0.1:{PORTS['control']}"
        agent = Agent(pool, Gateway(http, url, key, "auto"), PromptSource(http, control, key))
        reply = await agent.run_turn(
            await agent.claim_turn(session_id), "It was late. Call me on 9876543210", emit
        )
        assert reply == "I've refunded ₹160 to your card."
        reply = await agent.run_turn(
            await agent.claim_turn(session_id), "Thanks", emit, fail_provider="alpha"
        )
        assert reply == "You're welcome!"

    assert [r["amount_inr"] for r in (await shop.outcomes(pool, session_id))["refunds"]] == [160]
    models = [s for s in steps if s["kind"] == "model"]
    assert [(s["provider"], s["fallback"]) for s in models] == [
        ("alpha", False),
        ("alpha", False),
        ("alpha", False),
        ("beta", True),
    ]
    assert "9876543210" not in str((await mock.get("/alpha/calls")).json())

    last = await gateway.trace(_Response(models[-1]["trace_id"]))
    assert (last["session_id"], last["team_id"]) == (session_id, team_id)
    entries = [orjson.loads(e["e"]) for _, e in await redis.xrevrange("tomato:traces", count=50)]
    assert {e["trace_id"] for e in entries if e["session_id"] == session_id} == {
        s["trace_id"] for s in models
    }


class _Response:
    def __init__(self, trace_id: str):
        self.headers = {"x-tomato-trace-id": trace_id}
