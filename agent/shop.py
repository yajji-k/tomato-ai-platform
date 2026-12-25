"""Everything the agent reads from or writes to the `shop` schema.

Every function takes the customer id from the signed-in session. The model never supplies it, so
it cannot reach another customer's order.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg

from tomato.common.money import IST, to_inr, to_micro
from tomato.common.pii import redact

from . import policy

DEMO_KEEP_DAYS = 7


# Demo customers. Each new chat gets its own copy, timed from now, so the claim windows stay open
# and two people trying the demo never use up each other's refunds.
# Order: restaurant, status, payment, fee ₹, discount ₹, minutes since promised, minutes late, items
PERSONAS = {
    "asha": {
        "name": "Asha",
        "about": "One of two naans was missing",
        "try": [
            "One of my garlic naans was missing from today's order",
            "Actually the paneer was fine, I just didn't like it. Refund that too?",
        ],
        "orders": [
            dict(
                restaurant="Punjab Rasoi",
                pay="upi",
                fee=30,
                discount=60,
                ago=45,
                late=5,
                items=[
                    ("Paneer Butter Masala", 1, 280),
                    ("Garlic Naan", 2, 60),
                    ("Sweet Lassi", 1, 80),
                ],
            ),
            dict(
                restaurant="Idli House",
                pay="upi",
                fee=25,
                discount=0,
                ago=60 * 24 * 6,
                late=0,
                items=[("Masala Dosa", 1, 120)],
            ),
        ],
    },
    "vikram": {
        "name": "Vikram",
        "about": "Biryani came 75 minutes late",
        "try": ["My biryani came more than an hour late, I want my money back"],
        "orders": [
            dict(
                restaurant="Hyderabad Dum House",
                pay="card",
                fee=40,
                discount=0,
                ago=100,
                late=75,
                items=[("Chicken Biryani", 2, 260), ("Mirchi ka Salan", 1, 80)],
            ),
        ],
    },
    "meera": {
        "name": "Meera",
        "about": "A large party order arrived cold",
        "try": ["The whole party order was stone cold. Refund everything please"],
        "orders": [
            dict(
                restaurant="Pizza Galli",
                pay="card",
                fee=50,
                discount=200,
                ago=50,
                late=10,
                items=[("Farmhouse Pizza", 4, 520), ("Garlic Bread", 3, 160)],
            ),
        ],
    },
    "rohan": {
        "name": "Rohan",
        "about": "Fourth refund claim this month",
        "try": ["The fries were missing again"],
        "orders": [
            dict(
                restaurant="Burger Adda",
                pay="upi",
                fee=20,
                discount=0,
                ago=40,
                late=0,
                items=[("Aloo Tikki Burger", 1, 110), ("Fries", 1, 90)],
            ),
            *[
                dict(
                    restaurant="Burger Adda",
                    pay="upi",
                    fee=20,
                    discount=0,
                    ago=60 * 24 * day,
                    late=0,
                    items=[("Aloo Tikki Burger", 1, 110), ("Fries", 1, 90)],
                    refunded=("missing_item", {"2": 1}, 90),
                )
                for day in (5, 11, 18)
            ],
        ],
    },
    "fatima": {
        "name": "Fatima",
        "about": "Restaurant cancelled one order; another is three days old",
        "try": [
            "The restaurant cancelled my order but I never got my money",
            "Also the kebab from a few days ago was stale",
        ],
        "orders": [
            dict(
                restaurant="Lucknow Kebabs",
                status="cancelled",
                cancelled_by="restaurant",
                pay="card",
                fee=40,
                discount=0,
                ago=120,
                items=[("Galouti Kebab", 4, 320)],
            ),
            dict(
                restaurant="Old Delhi Grill",
                pay="upi",
                fee=30,
                discount=0,
                ago=60 * 24 * 3,
                late=0,
                items=[("Seekh Kebab", 1, 240), ("Rumali Roti", 3, 25)],
            ),
        ],
    },
    "dev": {
        "name": "Dev",
        "about": "Order never arrived, paid in cash",
        "try": ["Where is my food?? It never came. I want a refund"],
        "orders": [
            dict(
                restaurant="Wok Junction",
                status="out_for_delivery",
                pay="cash",
                fee=35,
                discount=0,
                ago=90,
                items=[("Hakka Noodles", 1, 190), ("Veg Manchurian", 1, 210)],
            ),
        ],
    },
}

PAYMENT = {
    "upi": "original UPI account",
    "card": "original card",
    "cash": "Tomato wallet",
}


async def create_session(pool: asyncpg.Pool, persona: str) -> str:
    """Make a demo customer with fresh orders, and a chat session for them."""
    spec = PERSONAS[persona]
    now = datetime.now(UTC)
    session_id = f"refund-{uuid.uuid4()}"
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "DELETE FROM shop.customers WHERE created_at < $1", now - timedelta(days=DEMO_KEEP_DAYS)
        )
        customer = await conn.fetchval(
            "INSERT INTO shop.customers (persona, name) VALUES ($1, $2) RETURNING id",
            persona,
            spec["name"],
        )
        for o in spec["orders"]:
            await _insert_order(conn, customer, o, now)
        await conn.execute(
            "INSERT INTO shop.agent_sessions (id, customer_id) VALUES ($1, $2)",
            session_id,
            customer,
        )
    return session_id


async def _insert_order(conn, customer: uuid.UUID, o: dict, now: datetime) -> None:
    promised = now - timedelta(minutes=o["ago"])
    status = o.get("status", "delivered")
    delivered = promised + timedelta(minutes=o["late"]) if status == "delivered" else None
    paid = sum(quantity * price for _, quantity, price in o["items"]) + o["fee"] - o["discount"]
    order_id = await conn.fetchval(
        "INSERT INTO shop.orders (customer_id, restaurant, status, cancelled_by, payment_method, "
        "delivery_fee_micro_inr, paid_micro_inr, placed_at, promised_at, delivered_at) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING id",
        customer, o["restaurant"], status, o.get("cancelled_by"), o["pay"],
        to_micro(o["fee"]), to_micro(paid), promised - timedelta(minutes=40), promised, delivered,
    )  # fmt: skip
    await conn.executemany(
        "INSERT INTO shop.order_items VALUES ($1, $2, $3, $4, $5)",
        [
            (order_id, line, name, quantity, to_micro(price))
            for line, (name, quantity, price) in enumerate(o["items"], 1)
        ],
    )
    if "refunded" in o:
        reason, items, amount = o["refunded"]
        await conn.execute(
            "INSERT INTO shop.refunds "
            "(order_id, reason, items, amount_micro_inr, destination, created_at) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            order_id, reason, items, to_micro(amount), PAYMENT[o["pay"]],
            delivered + timedelta(hours=1),
        )  # fmt: skip


async def _load_orders(conn, customer: uuid.UUID, order_id: str | None = None) -> list[dict]:
    rows = await conn.fetch(
        """
        SELECT o.*,
          (SELECT jsonb_agg(jsonb_build_object('line', i.line, 'name', i.name,
                    'quantity', i.quantity, 'unit_price', i.unit_price_micro_inr) ORDER BY i.line)
             FROM shop.order_items i WHERE i.order_id = o.id) AS items,
          (SELECT coalesce(jsonb_agg(jsonb_build_object('reason', r.reason, 'items', r.items,
                    'amount', r.amount_micro_inr)), '[]')
             FROM shop.refunds r WHERE r.order_id = o.id) AS refunds
        FROM shop.orders o
        WHERE o.customer_id = $1 AND ($2::text IS NULL OR o.id = $2)
        ORDER BY o.placed_at DESC LIMIT 10
        """,
        customer,
        order_id,
    )
    return [dict(r) for r in rows]


def _as_policy_order(row: dict) -> policy.Order:
    refunded_quantity: dict[int, int] = {}
    for refund in row["refunds"]:
        for line, quantity in refund["items"].items():
            refunded_quantity[int(line)] = refunded_quantity.get(int(line), 0) + quantity
    return policy.Order(
        id=row["id"],
        status=row["status"],
        paid=row["paid_micro_inr"],
        delivery_fee=row["delivery_fee_micro_inr"],
        promised_at=row["promised_at"],
        delivered_at=row["delivered_at"],
        cancelled_by=row["cancelled_by"],
        refunded=sum(r["amount"] for r in row["refunds"]),
        late_refunded=any(r["reason"] == "late" for r in row["refunds"]),
        lines=tuple(
            policy.Line(**item, refunded_quantity=refunded_quantity.get(item["line"], 0))
            for item in row["items"]
        ),
    )


def _when(value: datetime) -> str:
    return value.astimezone(IST).strftime("%d %b, %I:%M %p")


async def list_orders(pool: asyncpg.Pool, customer: uuid.UUID) -> list[dict]:
    """The customer's orders, as both the model and the page see them."""
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        rows = await _load_orders(conn, customer)
    result = []
    for row in rows:
        order = _as_policy_order(row)
        entry = {
            "order_id": order.id,
            "restaurant": row["restaurant"],
            "status": order.status,
            "paid_inr": to_inr(order.paid),
            "promised": _when(order.promised_at),
            "items": [
                {
                    "line": line.line,
                    "name": line.name,
                    "quantity": line.quantity,
                    "price_inr": to_inr(line.unit_price),
                }
                for line in order.lines
            ],
        }
        if order.delivered_at:
            entry["delivered"] = _when(order.delivered_at)
        if order.status == "cancelled":
            entry["cancelled_by"] = order.cancelled_by
        else:
            entry["minutes_late"] = order.minutes_late(now)
        if order.refunded:
            entry["already_refunded_inr"] = to_inr(order.refunded)
        result.append(entry)
    return result


async def _decide(
    conn, customer: uuid.UUID, order_id: str, claim: policy.Claim
) -> tuple[dict | None, policy.Decision]:
    rows = await _load_orders(conn, customer, order_id)
    if not rows:
        # The same answer whether the order is someone else's or does not exist.
        return None, policy.Decision(
            "deny", "order_not_found", f"There is no order {order_id} on this account."
        )
    now = datetime.now(UTC)
    # Refunds for orders we cancelled ourselves say nothing about the customer.
    recent = await conn.fetchval(
        "SELECT count(*) FROM shop.refunds r JOIN shop.orders o ON o.id = r.order_id "
        "WHERE o.customer_id = $1 AND r.created_at > $2 AND r.reason <> 'cancelled_order'",
        customer,
        now - timedelta(days=policy.RECENT_DAYS),
    )
    return rows[0], policy.evaluate(_as_policy_order(rows[0]), claim, recent, now)


def _result(order_id: str, decision: policy.Decision, row: dict | None) -> dict:
    result = {
        "order_id": order_id,
        "decision": decision.outcome,
        "code": decision.code,
        "explanation": decision.explanation,
    }
    if decision.outcome == "approve":
        result["amount_inr"] = to_inr(decision.amount)
        result["refund_to"] = PAYMENT[row["payment_method"]]
    return result


async def check_refund(
    pool: asyncpg.Pool, customer: uuid.UUID, order_id: str, claim: policy.Claim
) -> dict:
    async with pool.acquire() as conn:
        row, decision = await _decide(conn, customer, order_id, claim)
    result = {**_result(order_id, decision, row), "issued": False}
    if decision.outcome != "deny":
        # Without this, small models treat an approval here as a refund already on its way.
        result["next"] = (
            "Nothing has been paid or sent to a person yet. If the customer asked for a refund, "
            "call issue_refund now with the same arguments."
        )
    return result


async def issue_refund(
    pool: asyncpg.Pool, customer: uuid.UUID, session_id: str, order_id: str, claim: policy.Claim
) -> dict:
    """Decide again from the database and pay in the same transaction."""
    items = {str(line): quantity for line, quantity in sorted(claim.items.items())}
    if claim.reason not in policy.ITEM_REASONS:
        items = {}
    async with pool.acquire() as conn, conn.transaction():
        # One refund at a time per customer, so parallel chats cannot both slip under a limit.
        await conn.execute("SELECT 1 FROM shop.customers WHERE id = $1 FOR UPDATE", customer)
        repeat = await conn.fetchrow(
            "SELECT amount_micro_inr, destination FROM shop.refunds "
            "WHERE session_id = $1 AND order_id = $2 AND items = $4 "
            "AND (reason = $3 OR reason = 'cancelled_order')",
            session_id, order_id, claim.reason, items,
        )  # fmt: skip
        if repeat:
            return {
                "order_id": order_id,
                "decision": "approve",
                "code": "already_issued",
                "explanation": "This refund was already issued in this chat. It is not paid twice.",
                "amount_inr": to_inr(repeat["amount_micro_inr"]),
                "refund_to": repeat["destination"],
                "issued": True,
                "new": False,
            }
        row, decision = await _decide(conn, customer, order_id, claim)
        result = _result(order_id, decision, row)
        if decision.outcome == "escalate":
            await _escalate(
                conn, session_id, order_id, f"{claim.reason} {json.dumps(items)}: {decision.code}"
            )
            return {**result, "issued": False, "sent_to_human": True}
        if decision.outcome == "deny":
            return {**result, "issued": False}
        reason = "cancelled_order" if decision.code == "order_cancelled" else claim.reason
        if reason == "cancelled_order":
            items = {}
        await conn.execute(
            "INSERT INTO shop.refunds "
            "(order_id, session_id, reason, items, amount_micro_inr, destination) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            order_id, session_id, reason, items, decision.amount, result["refund_to"],
        )  # fmt: skip
        if reason == "not_delivered":  # or the customer could get the food and the money
            await conn.execute(
                "UPDATE shop.orders SET status = 'cancelled', cancelled_by = 'tomato' "
                "WHERE id = $1",
                order_id,
            )
        return {**result, "issued": True, "new": True}


async def _escalate(conn, session_id: str, order_id: str | None, summary: str) -> None:
    await conn.execute(
        "INSERT INTO shop.escalations (session_id, order_id, summary) VALUES ($1, $2, $3) "
        "ON CONFLICT (session_id, order_id) DO NOTHING",
        session_id,
        order_id,
        redact(summary)[:500],
    )


async def escalate(
    pool: asyncpg.Pool, customer: uuid.UUID, session_id: str, order_id: str | None, summary: str
) -> dict:
    async with pool.acquire() as conn:
        if order_id and not await conn.fetchval(
            "SELECT 1 FROM shop.orders WHERE id = $1 AND customer_id = $2", order_id, customer
        ):
            order_id = None
        await _escalate(conn, session_id, order_id, summary)
    return {
        "sent_to_human": True,
        "order_id": order_id,
        "explanation": "A person from Tomato support will get in touch about this.",
    }


async def outcomes(pool: asyncpg.Pool, session_id: str) -> dict:
    """What really happened in a chat, read from the database and never from the model's words."""
    refunds = await pool.fetch(
        "SELECT order_id, reason, amount_micro_inr, destination FROM shop.refunds "
        "WHERE session_id = $1 ORDER BY created_at",
        session_id,
    )
    escalations = await pool.fetch(
        "SELECT order_id, summary FROM shop.escalations WHERE session_id = $1 ORDER BY created_at",
        session_id,
    )
    return {
        "refunds": [
            {
                "order_id": r["order_id"],
                "reason": r["reason"],
                "amount_inr": to_inr(r["amount_micro_inr"]),
                "refund_to": r["destination"],
            }
            for r in refunds
        ],
        "escalations": [dict(r) for r in escalations],
    }
