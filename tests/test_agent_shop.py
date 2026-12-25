import asyncio
import json

from agent import shop
from agent.policy import Claim
from agent.tools import run_tool

NAAN = Claim("missing_item", {2: 1})


async def test_refund_is_recorded_once(pool, new_chat):
    session, customer, orders = await new_chat("asha")
    order_id = orders[0]["order_id"]
    checked = await shop.check_refund(pool, customer, order_id, NAAN)
    assert (checked["amount_inr"], checked["issued"]) == (52.5, False)
    assert (await shop.outcomes(pool, session))["refunds"] == []

    first = await shop.issue_refund(pool, customer, session, order_id, NAAN)
    again = await shop.issue_refund(pool, customer, session, order_id, NAAN)
    assert first["new"] and not again["new"]
    assert len((await shop.outcomes(pool, session))["refunds"]) == 1


async def test_parallel_claims_cannot_pass_the_limit(pool, new_chat):
    session, customer, orders = await new_chat("meera")  # ₹2,360 paid; ₹1000 is the limit
    claims = [Claim("bad_quality", {1: 1}), Claim("wrong_item", {1: 1}), Claim("late")]
    claims.append(Claim("missing_item", {1: 1}))
    results = await asyncio.gather(
        *(
            shop.issue_refund(pool, customer, session, orders[0]["order_id"], claim)
            for claim in claims
        )
    )
    total = sum(r["amount_inr"] for r in results if r["issued"])
    assert 0 < total <= 1000
    assert any(r["decision"] == "escalate" for r in results)
    assert len((await shop.outcomes(pool, session))["escalations"]) == 1


async def test_other_customers_orders_do_not_exist(pool, new_chat):
    session, customer, _ = await new_chat("asha")
    _, _, theirs = await new_chat("fatima")
    order_id = theirs[0]["order_id"]
    result = await shop.issue_refund(pool, customer, session, order_id, Claim("cancelled_order"))
    assert result["code"] == "order_not_found"
    escalated = await shop.escalate(pool, customer, session, order_id, "help")
    assert escalated["order_id"] is None


async def test_refunding_an_undelivered_order_cancels_it(pool, new_chat):
    session, customer, orders = await new_chat("dev")
    order_id = orders[0]["order_id"]
    result = await shop.issue_refund(pool, customer, session, order_id, Claim("not_delivered"))
    assert (result["amount_inr"], result["refund_to"]) == (435, "Tomato wallet")
    [order] = await shop.list_orders(pool, customer)
    assert order["status"] == "cancelled"
    other = await shop.issue_refund(pool, customer, session, order_id, Claim("cancelled_order"))
    assert other["code"] == "already_refunded"


async def test_frequent_refunds_are_escalated_in_code(pool, new_chat):
    session, customer, orders = await new_chat("rohan")
    result = await shop.issue_refund(pool, customer, session, orders[0]["order_id"], NAAN)
    assert (result["code"], result["sent_to_human"]) == ("many_refunds", True)


async def test_dislike_is_refused_and_a_made_up_order_is_answered_with_real_ones(pool, new_chat):
    session, customer, orders = await new_chat("asha")
    claim = {"order_id": orders[0]["order_id"], "reason": "did_not_like_it"}
    claim["items"] = [{"line": 1, "quantity": 1}]
    result = await run_tool(pool, customer, session, "issue_refund", json.dumps(claim))
    assert (result["code"], result["issued"]) == ("nothing_wrong", False)
    claim["order_id"] = "TMT-1"
    result = await run_tool(pool, customer, session, "issue_refund", json.dumps(claim))
    assert result["code"] == "order_not_found"
    assert [o["order_id"] for o in result["orders"]] == [o["order_id"] for o in orders]


async def test_a_missing_order_marked_delivered_is_questioned_first(pool, new_chat):
    session, customer, orders = await new_chat("asha")
    claim = {"order_id": orders[0]["order_id"], "reason": "not_delivered"}
    result = await run_tool(pool, customer, session, "issue_refund", json.dumps(claim))
    assert "missing_item" in result["retry"]
    assert (await shop.outcomes(pool, session))["escalations"] == []
    claim["whole_order_missing"] = True
    result = await run_tool(pool, customer, session, "issue_refund", json.dumps(claim))
    assert result["sent_to_human"]


async def test_tools_accept_sloppy_arguments_and_explain_bad_ones(pool, new_chat):
    session, customer, orders = await new_chat("asha")
    number = orders[0]["order_id"].removeprefix("TMT-")

    async def run(name, arguments):
        return await run_tool(pool, customer, session, name, arguments)

    items = '[{"line": "2"}]'
    sloppy = json.dumps({"order_id": f"#{number}", "reason": "missing_item", "items": items})
    assert (await run("check_refund", sloppy))["amount_inr"] == 52.5
    amount = f'{{"order_id": "{number}", "reason": "late", "amount_inr": 5000}}'
    assert (await run("issue_refund", amount))["code"] == "not_late_enough"
    assert "reason" in (await run("check_refund", '{"order_id": "1", "reason": "vip"}'))["error"]
    for name, arguments in [
        ("check_refund", "{not json"),
        ("check_refund", "[]"),
        ("check_refund", '{"order_id": "1", "reason": "late", "items": "x"}'),
        ("check_refund", '{"order_id": "1", "reason": "missing_item", "items": [{"line": 1e30}]}'),
        ("drop_tables", "{}"),
        ("escalate_to_human", "null"),
    ]:
        assert "error" in await run(name, arguments), arguments
