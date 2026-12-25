import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent import policy
from agent.policy import Claim, Line, Order, evaluate
from agent.prompt import built_in
from tomato.common.money import MICRO

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)


def order(late=0, hours_ago=1.0, **changes) -> Order:
    """₹400 of food less a ₹40 discount, plus a ₹40 fee: ₹400 paid."""
    delivered = NOW - timedelta(hours=hours_ago)
    values = dict(
        id="TMT-1",
        status="delivered",
        paid=400 * MICRO,
        delivery_fee=40 * MICRO,
        promised_at=delivered - timedelta(minutes=late),
        delivered_at=delivered,
        lines=(Line(1, "Paneer", 1, 300 * MICRO), Line(2, "Naan", 2, 50 * MICRO)),
    )
    return Order(**{**values, **changes})


def undelivered(late, **changes) -> Order:
    return order(
        status="out_for_delivery",
        delivered_at=None,
        promised_at=NOW - timedelta(minutes=late),
        **changes,
    )


def decide(o, reason, items=None, recent=0):
    d = evaluate(o, Claim(reason, items or {}), recent, NOW)
    return d.outcome, d.code, d.amount / MICRO


def test_item_refund_is_what_was_paid_after_the_discount():
    assert decide(order(), "missing_item", {2: 1}) == ("approve", "missing_item", 45)
    assert decide(order(), "bad_quality", {1: 1, 2: 2}) == ("approve", "bad_quality", 360)


def test_amounts_round_down_to_whole_paise():
    o = order(paid=340 * MICRO, lines=(Line(1, "A", 3, 10 * MICRO), Line(2, "B", 1, 1 * MICRO)))
    amount = evaluate(o, Claim("missing_item", {2: 1}), 0, NOW).amount
    assert amount == 9_670_000  # 300 / 31 = 9.677...


@pytest.mark.parametrize(
    ("items", "code"),
    [
        ({}, "items_required"),
        ({9: 1}, "unknown_item"),
        ({2: 3}, "bad_quantity"),
        ({2: 0}, "bad_quantity"),
        ({2: -1}, "bad_quantity"),
    ],
)
def test_bad_items_are_denied(items, code):
    assert decide(order(), "missing_item", items) == ("deny", code, 0)


def test_an_item_is_not_refunded_twice():
    lines = (Line(1, "Paneer", 1, 300 * MICRO), Line(2, "Naan", 2, 50 * MICRO, 1))
    o = order(lines=lines, refunded=45 * MICRO)
    assert decide(o, "bad_quality", {2: 1})[0] == "approve"
    assert decide(o, "bad_quality", {2: 2})[1] == "already_refunded"


def test_item_claims_close_after_a_day():
    assert decide(order(hours_ago=24), "bad_quality", {1: 1})[0] == "approve"
    assert decide(order(hours_ago=24.1), "bad_quality", {1: 1})[1] == "too_old"


@pytest.mark.parametrize(("late", "expected"), [(30, 0), (31, 40), (60, 40), (61, 100)])
def test_late_bands(late, expected):
    assert decide(order(late=late), "late")[2] == expected


def test_late_is_paid_once_and_only_after_delivery():
    assert decide(order(late=90, late_refunded=True), "late")[1] == "already_refunded"
    assert decide(undelivered(90), "late")[1] == "not_delivered_yet"


def test_not_delivered():
    assert decide(undelivered(60), "not_delivered")[1] == "still_on_the_way"
    assert decide(undelivered(61), "not_delivered") == ("approve", "never_arrived", 400)
    assert decide(order(), "not_delivered")[:2] == ("escalate", "delivery_disputed")


def test_cancelled_orders():
    big = dict(status="cancelled", delivered_at=None, paid=5000 * MICRO)
    ours = order(cancelled_by="restaurant", **big)
    assert decide(ours, "cancelled_order", recent=9) == ("approve", "order_cancelled", 5000)
    assert decide(order(cancelled_by="customer", **big), "cancelled_order")[0] == "deny"
    assert decide(order(), "cancelled_order")[1] == "not_cancelled"


def test_never_more_than_was_paid():
    assert decide(order(late=90, refunded=350 * MICRO), "late")[2] == 50
    assert decide(order(late=90, refunded=400 * MICRO), "late")[1] == "already_refunded"


def test_large_claims_go_to_a_person_even_in_small_pieces():
    lines = (Line(1, "Pizza", 4, 500 * MICRO),)
    o = order(paid=2040 * MICRO, lines=lines)
    assert decide(o, "bad_quality", {1: 2}) == ("approve", "bad_quality", 1000)
    assert decide(o, "bad_quality", {1: 3})[:2] == ("escalate", "over_limit")
    split = order(paid=2040 * MICRO, refunded=1000 * MICRO, lines=lines)
    assert decide(split, "bad_quality", {1: 1})[1] == "over_limit"


def test_frequent_refunds_go_to_a_person():
    assert decide(order(), "missing_item", {1: 1}, recent=2)[0] == "approve"
    assert decide(order(), "missing_item", {1: 1}, recent=3)[1] == "many_refunds"


def test_other_reasons_are_denied():
    assert decide(order(), "changed_mind")[0] == "deny"
    assert decide(order(), "manager_said_so")[0] == "deny"


def test_the_prompt_states_the_same_numbers_as_the_code():
    text = built_in().messages[0]["content"]
    for phrase in (
        f"within {policy.CLAIM_WINDOW_H} hours",
        f"{policy.LATE_PERCENT}% back if more than {policy.LATE_MIN} minutes",
        f"{policy.VERY_LATE_PERCENT}% if more than {policy.VERY_LATE_MIN}",
        f"₹{policy.AUTO_LIMIT_INR} on one order",
    ):
        assert phrase in text


def test_seed_cases_are_well_formed():
    seed = Path(policy.__file__).parent / "seed"
    dataset = json.loads((seed / "refund_claims.json").read_text())
    prompt = next(
        p for p in json.loads((seed / "prompts.json").read_text()) if p["name"] == dataset["prompt"]
    )
    assert len({c["name"] for c in dataset["cases"]}) == len(dataset["cases"]) == 24
    for case in dataset["cases"]:
        assert set(case["variables"]) == set(prompt["versions"][0]["variables"])
        expected = case["expected"]["json"]
        assert expected["reason"] in policy.REASONS
        assert bool(expected["items"]) == (expected["reason"] in policy.ITEM_REASONS)
        for item in expected["items"]:
            row = case["variables"]["order"].splitlines()[item["line"]]
            quantity = int(row.split(". ")[1].split(" x ")[0])
            assert 1 <= item["quantity"] <= quantity, case["name"]
