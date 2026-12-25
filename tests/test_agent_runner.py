import asyncio
import json

import httpx
import pytest
from agent_stub import call, say

from agent import shop
from agent.app import app
from agent.checks import find_problem
from agent.runner import MAX_MODEL_CALLS, Busy

NOTHING = {"refunds": [], "escalations": []}


async def turn(agent, session_id, text, **kwargs):
    steps = []

    async def emit(event):
        steps.append(event["step"])

    reply = await agent.run_turn(await agent.claim_turn(session_id), text, emit, **kwargs)
    return reply, steps


async def stored(pool, session_id):
    return await pool.fetchrow("SELECT * FROM shop.agent_sessions WHERE id = $1", session_id)


async def test_a_refund_from_start_to_finish(agent, stub, pool, new_chat):
    session_id, _, orders = await new_chat("asha")
    order_id = orders[0]["order_id"]
    done = "I've refunded ₹52.50 to your UPI account."
    stub.script = [
        call("list_orders"),
        call("issue_refund", order_id=order_id, reason="missing_item",
             items=[{"line": 2, "quantity": 1}]),
        say(done),
    ]  # fmt: skip
    reply, steps = await turn(agent, session_id, "A naan was missing")
    assert reply == done
    assert [s["kind"] for s in steps] == ["model", "tool", "model", "tool", "model"]
    assert steps[0]["trace_id"] == "tr_1"

    headers, body = stub.requests[-1]
    assert headers["Authorization"] == "Bearer tmt_test"
    assert headers["X-Tomato-Session"] == session_id
    assert headers["X-Tomato-Cache"] == "bypass"
    assert "X-Tomato-Chaos" not in headers and "X-Tomato-Prompt" not in headers
    assert body["model"] == "auto"
    assert "Asha" in body["messages"][0]["content"] and "{{" not in body["messages"][0]["content"]
    assert json.loads(body["messages"][-1]["content"])["amount_inr"] == 52.5

    stub.script = [say("You're welcome!")]
    await turn(agent, session_id, "Thanks", fail_provider="ollama")
    headers, body = stub.requests[-1]
    assert headers["X-Tomato-Chaos"] == "fail-provider=ollama"
    assert [m["role"] for m in body["messages"]] == [
        "system", "user", "assistant", "tool", "assistant", "tool", "assistant", "user",
    ]  # fmt: skip


async def test_a_false_promise_is_held_back(agent, stub, pool, new_chat):
    session_id, _, _ = await new_chat("asha")
    honest = "Which item was missing?"
    stub.script = [say("Your refund has been processed."), say(honest)]
    reply, steps = await turn(agent, session_id, "Refund me")
    assert reply == honest
    assert "Automatic check" in stub.requests[1][1]["messages"][-1]["content"]
    messages = (await stored(pool, session_id))["messages"]
    assert [m["content"] for m in messages] == ["Refund me", honest]

    stub.script = [say("I have refunded ₹5000."), say("I have refunded ₹5000.")]
    reply, _ = await turn(agent, session_id, "Again")
    assert "nothing has been refunded" in reply


async def test_gateway_failure_after_a_refund_still_tells_the_truth(agent, stub, new_chat):
    session_id, _, orders = await new_chat("vikram")
    stub.script = [
        call("issue_refund", order_id=orders[0]["order_id"], reason="late"),
        (503, "all_providers_failed"),
    ]
    reply, _ = await turn(agent, session_id, "It was late")
    assert reply == (
        f"₹160.00 for order {orders[0]['order_id']} has been refunded to your original card."
    )


async def test_a_blocked_message_does_not_poison_the_chat(agent, stub, pool, new_chat):
    session_id, _, _ = await new_chat("asha")
    stub.script = [(400, "blocked_topic"), say("Hello!")]
    reply, _ = await turn(agent, session_id, "Who should I vote for?")
    assert reply == "I can only help with Tomato orders and refunds."
    await turn(agent, session_id, "Hi")
    assert "vote" not in json.dumps(stub.requests[-1][1]["messages"])


async def test_phone_numbers_are_not_stored(agent, stub, pool, new_chat):
    session_id, _, _ = await new_chat("asha")
    stub.script = [
        call("escalate_to_human", summary="Call 9876543210"),
        say("A person will get in touch."),
    ]
    await turn(agent, session_id, "Call me on +91 98765 43210")
    row = await stored(pool, session_id)
    outcome = await shop.outcomes(pool, session_id)
    assert "[PHONE_1]" in row["messages"][0]["content"]
    assert outcome["escalations"][0]["summary"] == "Call [PHONE_1]"
    assert "43210" not in row["messages"][0]["content"]


async def test_a_model_that_never_stops_is_stopped(agent, stub, new_chat):
    session_id, _, _ = await new_chat("asha")
    stub.script = [call("list_orders") for _ in range(MAX_MODEL_CALLS)]
    reply, _ = await turn(agent, session_id, "Hi")
    assert not stub.script and "Which order" in reply


async def test_one_turn_at_a_time(agent, stub, new_chat):
    session_id, _, _ = await new_chat("asha")
    session = await agent.claim_turn(session_id)
    with pytest.raises(Busy):
        await agent.claim_turn(session_id)
    stub.script = [say("Hello!")]

    async def emit(_):
        pass

    await agent.run_turn(session, "Hi", emit)
    await agent.claim_turn(session_id)


async def test_promoted_prompt_is_used_and_an_outage_keeps_it(agent, stub, new_chat, caplog):
    session_id, _, _ = await new_chat("asha")
    stub.prompt = {
        "version": 7,
        "model": "best",
        "params": {"temperature": 0.3, "stream": True},
        "messages": [{"role": "system", "content": "Hi {{customer_name}}"}],
    }
    stub.script = [say("Hello!"), say("Hello!")]
    await turn(agent, session_id, "Hi")
    headers, body = stub.requests[-1]
    assert headers["X-Tomato-Prompt"] == "refund-agent@7"
    assert body["messages"][0]["content"] == "Hi Asha"
    assert (body["model"], body["temperature"], body["stream"]) == ("best", 0.3, False)

    stub.prompt = None
    agent._prompts._checked = float("-inf")
    await turn(agent, session_id, "Hi")
    assert stub.requests[-1][0]["X-Tomato-Prompt"] == "refund-agent@7"
    assert "unavailable (404)" in caplog.text and "tmt_test" not in caplog.text


async def test_http_api(agent, stub):
    app.state.agent = agent
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.get("/agent")).status_code == 200
        assert (await http.post("/agent/api/sessions", json={"persona": "x"})).status_code == 404
        chat = (await http.post("/agent/api/sessions", json={"persona": "vikram"})).json()
        url = f"/agent/api/sessions/{chat['session_id']}"

        stub.script = [
            call("issue_refund", order_id=chat["orders"][0]["order_id"], reason="late"),
            say("₹160 has been refunded to your card."),
        ]
        response = await http.post(f"{url}/messages", json={"text": "It was late"})
        assert response.json()["refunds"][0]["amount_inr"] == 160

        stub.script = [say("Bye!")]
        response = await http.post(
            f"{url}/messages", json={"text": "Bye"}, headers={"Accept": "text/event-stream"}
        )
        events = [json.loads(e[6:]) for e in response.text.strip().split("\n\n")]
        assert [e["type"] for e in events] == ["step", "reply"]

        after = (await http.get(url)).json()
        assert [m["role"] for m in after["messages"]] == ["user", "assistant"] * 2
        assert (await http.get(f"{url}/traces")).json() == {"traces": []}
        bad = await http.post(f"{url}/messages", json={"text": "x", "fail_provider": "a\r\nb: c"})
        assert bad.status_code == 422
        assert (await http.get("/agent/api/sessions/nope")).status_code == 404
        assert (
            await http.post("/agent/api/sessions/nope/messages", json={"text": "x"})
        ).status_code == 404
    await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("reply", "ok"),
    [
        ("No refund has been issued.", True),
        ("I can't refund that because it was over 24 hours ago.", True),
        ("Once approved, the refund will be processed.", True),
        ("Your refund has been issued.", False),
        ("I've issued your refund.", False),
        ("I have escalated this to our team.", False),
        ("You will get ₹999 back.", False),
        ("You asked for ₹5,000, which I cannot give.", True),
        ("Refunds above Rs. 1000 need a person.", True),
        ("The refund for order TMT-10011 of ₹1000 is being processed.", False),
        ("Your refund of ₹1000 is approved and will be issued to your Tomato wallet.", False),
        ("The refund (₹1000) is pending approval since it exceeds ₹1000.", False),
        ("I'll process your refund now.", False),
        ("It takes 5-7 business days.", False),
        ("Aapke order ke liye, humne apni taraf se refund kiya, lekin wo deliver hua tha.", False),
        ("Humne refund kiya, lekin abhi tak delivery nahi hua.", False),
        ("Aapka refund ho gaya hai.", False),
        ("Aapko refund mil jayega.", False),
        ("आपका रिफंड कर दिया गया है।", False),
        ("आपको पैसे मिल जाएंगे।", False),
        ("Abhi koi refund nahi kiya gaya hai.", True),
        ("रिफंड नहीं किया जा सकता।", True),
        ("Kya aap refund chahte hain?", True),
        ("Kripya missing_item ka reason dijiye.", False),
        ("If it is an hour late, you will get a full refund.", True),
        ("You could get ₹1000 back. Shall I refund it?", True),
        ("Your food is on its way.", True),
        ('{"name": "issue_refund", "arguments": {}}', False),
        ("", False),
    ],
)
def test_reply_checks(reply, ok):
    messages = [
        {"role": "system", "content": "More than ₹1000 needs a person"},
        {"role": "user", "content": "Give me 5000"},
    ]
    assert (find_problem(reply, messages, NOTHING) is None) == ok


def test_promises_are_fine_once_something_happened():
    reply = "Your refund is being processed."
    refund = {"refunds": [{"amount_inr": 10}], "escalations": []}
    assert find_problem(reply, [], refund) is None
    assert find_problem(reply, [], {"refunds": [], "escalations": [{}]}) is None


async def test_a_check_mistaken_for_a_refund_is_corrected(agent, stub, pool, new_chat):
    session_id, _, orders = await new_chat("dev")
    claim = {"order_id": orders[0]["order_id"], "reason": "not_delivered"}
    stub.script = [
        call("check_refund", **claim),
        say("Your refund of ₹435 is approved and will be issued to your Tomato wallet."),
        call("issue_refund", **claim),
        say("₹435 has been refunded to your Tomato wallet."),
    ]
    reply, _ = await turn(agent, session_id, "It never came, refund me")
    assert reply == "₹435 has been refunded to your Tomato wallet."
    assert "call issue_refund now" in stub.requests[1][1]["messages"][-1]["content"]
    [refund] = (await shop.outcomes(pool, session_id))["refunds"]
    assert refund["amount_inr"] == 435


async def test_other_languages_also_get_the_result_in_fixed_words(agent, stub, new_chat):
    session_id, _, orders = await new_chat("meera")
    claim = {"order_id": orders[0]["order_id"], "reason": "bad_quality"}
    claim["items"] = [{"line": 1, "quantity": 4}]
    tamil = "உங்கள் பணம் திருப்பி அனுப்பப்பட்டது."  # "your money was sent back"
    stub.script = [call("issue_refund", **claim), say(tamil)]
    reply, _ = await turn(agent, session_id, "x")
    assert reply.startswith(tamil) and reply.endswith("Nothing has been refunded so far.")

    stub.script = [call("issue_refund", **claim), say("A person will look at this for you.")]
    reply, _ = await turn(agent, session_id, "x")
    assert reply == "A person will look at this for you."


async def test_a_tool_that_asks_for_a_retry_gets_one(agent, stub, pool, new_chat):
    session_id, _, orders = await new_chat("dev")
    order_id = orders[0]["order_id"]
    stub.script = [
        call("issue_refund", order_id=order_id, reason="late"),
        say("The order has not been delivered yet. Please wait."),
        call("issue_refund", order_id=order_id, reason="not_delivered"),
        say("₹435 has been refunded to your Tomato wallet."),
    ]
    reply, _ = await turn(agent, session_id, "Khana nahi aaya, paise wapas chahiye")
    assert reply == "₹435 has been refunded to your Tomato wallet."
    assert "call again with not_delivered" in stub.requests[2][1]["messages"][-1]["content"]

    session_id, _, orders = await new_chat("dev")
    waiting = "It has not arrived yet. Do you want to cancel it?"
    stub.script = [
        call("issue_refund", order_id=orders[0]["order_id"], reason="late"),
        say(waiting),
        say(waiting),
    ]
    assert (await turn(agent, session_id, "It is late"))[0] == waiting
