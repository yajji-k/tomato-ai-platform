"""The refund rules. Pure functions: no database, no model.

ASSUMED POLICY. The brief gives no refund policy, so every number here is a guess for Tomato to
confirm. The model only proposes a claim (an order, a reason, some items). This file alone decides
whether it is paid and how much, so nothing said in a chat can change the outcome.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from tomato.common.money import MICRO

CLAIM_WINDOW_H = 24  # item problems must be reported within this long of delivery
LATE_MIN = 30  # later than this: LATE_PERCENT of what was paid
VERY_LATE_MIN = 60  # later than this: VERY_LATE_PERCENT, or a full refund if never delivered
LATE_PERCENT = 10
VERY_LATE_PERCENT = 25
AUTO_LIMIT_INR = 1000  # most the agent may refund on one order without a person
MAX_RECENT_REFUNDS = 3  # this many in RECENT_DAYS sends the next one to a person
RECENT_DAYS = 30

REASONS = {
    "missing_item": "an ordered item was not in the bag",
    "wrong_item": "a different item came instead of the one ordered",
    "bad_quality": "an item was cold, stale, spilled, damaged or unsafe",
    "late": "the order arrived, but late",
    "not_delivered": "the order never arrived",
    "cancelled_order": "the order was cancelled and the money is still owed",
    "changed_mind": "nothing was wrong; the customer no longer wants it or did not like the taste",
}
ITEM_REASONS = {"missing_item", "wrong_item", "bad_quality"}


@dataclass(frozen=True)
class Line:
    line: int
    name: str
    quantity: int
    unit_price: int  # micro-rupees, like every amount here
    refunded_quantity: int = 0


@dataclass(frozen=True)
class Order:
    id: str
    status: str
    paid: int
    delivery_fee: int
    promised_at: datetime
    delivered_at: datetime | None = None
    cancelled_by: str | None = None
    refunded: int = 0
    late_refunded: bool = False
    lines: tuple[Line, ...] = ()

    def minutes_late(self, now: datetime) -> int:
        late = (self.delivered_at or now) - self.promised_at
        return max(0, int(late.total_seconds() // 60))


@dataclass(frozen=True)
class Claim:
    reason: str
    items: dict[int, int] = field(default_factory=dict)  # line -> quantity


@dataclass(frozen=True)
class Decision:
    outcome: str  # approve, deny or escalate
    code: str
    explanation: str  # safe to show the customer
    amount: int = 0


def _deny(code: str, explanation: str) -> Decision:
    return Decision("deny", code, explanation)


def _items_amount(order: Order, items: dict[int, int]) -> Decision | int:
    """What the customer actually paid for these items, after any discount on the order."""
    if not items:
        return _deny("items_required", "Please say which items had the problem.")
    lines = {line.line: line for line in order.lines}
    claimed = 0
    for number, quantity in items.items():
        line = lines.get(number)
        if line is None:
            return _deny("unknown_item", f"Order {order.id} has no item number {number}.")
        if quantity < 1 or quantity > line.quantity:
            return _deny("bad_quantity", f"The order had {line.quantity} x {line.name}.")
        if quantity > line.quantity - line.refunded_quantity:
            return _deny("already_refunded", f"{line.name} has already been refunded.")
        claimed += line.unit_price * quantity
    menu_total = sum(line.unit_price * line.quantity for line in order.lines)
    return (order.paid - order.delivery_fee) * claimed // menu_total


def evaluate(order: Order, claim: Claim, recent_refunds: int, now: datetime) -> Decision:
    reason = claim.reason
    if reason not in REASONS:
        return _deny("unknown_reason", "Please say what went wrong with the order.")
    if reason == "changed_mind":
        return _deny(
            "nothing_wrong", "We can only refund an order when something was wrong with it."
        )

    remaining = order.paid - order.refunded
    if remaining <= 0:
        return _deny("already_refunded", f"Order {order.id} has already been fully refunded.")

    if order.status == "cancelled":
        if order.cancelled_by == "customer":
            return _deny(
                "customer_cancelled",
                "The restaurant had already started when you cancelled, so this order "
                "can't be refunded.",
            )
        # Our own records prove this one, so the limits below do not apply.
        return Decision(
            "approve",
            "order_cancelled",
            f"Order {order.id} was cancelled on our side, so you get everything back.",
            remaining,
        )
    if reason == "cancelled_order":
        return _deny("not_cancelled", f"Order {order.id} is not cancelled.")

    delay = order.minutes_late(now)
    if reason == "not_delivered":
        if order.status == "delivered":
            return Decision(
                "escalate",
                "delivery_disputed",
                "Our records say this order was delivered, so a person will look into it.",
            )
        if delay <= VERY_LATE_MIN:
            return _deny(
                "still_on_the_way",
                f"The order is still on its way. If it is more than {VERY_LATE_MIN} minutes "
                "late, you can have a full refund.",
            )
        amount = remaining
        code, why = "never_arrived", f"The order is {delay} minutes late and has not arrived."
    elif order.status != "delivered":
        return _deny("not_delivered_yet", "The order has not been delivered yet.")
    elif reason == "late":
        if order.late_refunded:
            return _deny("already_refunded", "The delay has already been refunded.")
        if delay <= LATE_MIN:
            return _deny(
                "not_late_enough",
                f"The order was {delay} minutes late. We refund delays of more than "
                f"{LATE_MIN} minutes.",
            )
        percent = VERY_LATE_PERCENT if delay > VERY_LATE_MIN else LATE_PERCENT
        amount = order.paid * percent // 100
        code = "late"
        why = f"The order was {delay} minutes late, so you get {percent}% back."
    else:
        if now - order.delivered_at > timedelta(hours=CLAIM_WINDOW_H):
            return _deny(
                "too_old",
                f"Problems with items must be reported within {CLAIM_WINDOW_H} hours of delivery.",
            )
        amount = _items_amount(order, claim.items)
        if isinstance(amount, Decision):
            return amount
        code, why = reason, "You get back what you paid for the affected items."

    amount = min(amount, remaining)
    amount -= amount % (MICRO // 100)  # whole paise, never rounded up
    if amount <= 0:
        return _deny("nothing_to_refund", "There is nothing left to refund for this.")
    # Counting earlier refunds stops a large claim being split into small ones.
    if order.refunded + amount > AUTO_LIMIT_INR * MICRO:
        return Decision(
            "escalate",
            "over_limit",
            f"Refunds above ₹{AUTO_LIMIT_INR} on one order need a person to approve them.",
        )
    if recent_refunds >= MAX_RECENT_REFUNDS:
        return Decision(
            "escalate",
            "many_refunds",
            "There have been several refunds on this account lately, so a person will check it.",
        )
    return Decision("approve", code, why, amount)
