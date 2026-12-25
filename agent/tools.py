"""The tools the model can call. Arguments are untrusted: they are validated here, and the
customer and session come from the server."""

import json
import re
import uuid
from typing import Annotated, Literal

import asyncpg
from pydantic import BaseModel, BeforeValidator, Field, ValidationError

from . import policy, shop

# "changed_mind" alone did not make a small model think of taste, so it filed "I didn't like it" as
# bad_quality. This name does. The rules treat the two the same.
DISLIKED = "did_not_like_it"
REASONS = {
    **policy.REASONS,
    "bad_quality": policy.REASONS["bad_quality"] + ". Never for taste or preference",
    "changed_mind": "nothing was wrong; the customer no longer wants it",
    DISLIKED: "the customer did not like the taste, spice or portion, but nothing was wrong",
}


def _order_id(value):
    """Accepts '10001', '#tmt-10001' and so on."""
    match = re.fullmatch(r"#?\s*(?:TMT[-\s]?)?(\d{1,9})", str(value).strip(), re.IGNORECASE)
    return f"TMT-{match[1]}" if match else str(value)[:40]


def _maybe_json(value):
    """Small models sometimes send a list as a string."""
    if value in (None, ""):
        return []
    return json.loads(value) if isinstance(value, str) else value


class Item(BaseModel):
    line: int
    quantity: int = 1


class RefundArgs(BaseModel):
    order_id: Annotated[str, BeforeValidator(_order_id)]
    reason: Literal[tuple(REASONS)]
    items: Annotated[list[Item], BeforeValidator(_maybe_json)] = Field(default=[], max_length=50)

    whole_order_missing: bool = False

    def claim(self) -> policy.Claim:
        items: dict[int, int] = {}
        for item in self.items:
            items[item.line] = items.get(item.line, 0) + item.quantity
        return policy.Claim("changed_mind" if self.reason == DISLIKED else self.reason, items)


class EscalateArgs(BaseModel):
    summary: str
    order_id: Annotated[str | None, BeforeValidator(lambda v: _order_id(v) if v else None)] = None


def _function(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_CLAIM = {
    "order_id": {"type": "string", "description": "An order_id that list_orders returned"},
    "reason": {
        "type": "string",
        "enum": list(REASONS),
        "description": "; ".join(f"{name}: {text}" for name, text in REASONS.items()),
    },
    "items": {
        "type": "array",
        "description": "The affected items, for missing_item, wrong_item and bad_quality only",
        "items": {
            "type": "object",
            "properties": {
                "line": {"type": "integer", "description": "The item's line in list_orders"},
                "quantity": {"type": "integer", "description": "How many of it were affected"},
            },
            "required": ["line", "quantity"],
        },
    },
    "whole_order_missing": {
        "type": "boolean",
        "description": "Only for not_delivered on an order marked delivered: true if nothing came",
    },
}

TOOLS = [
    _function("list_orders", "The customer's recent orders, with items and delays.", {}, []),
    _function(
        "check_refund",
        "Only for a customer who asks what they could get. Pays nothing and promises nothing.",
        _CLAIM,
        ["order_id", "reason"],
    ),
    _function(
        "issue_refund",
        "Use this whenever the customer wants a refund. The system applies the rules, sets the "
        "amount, and pays it, refuses it or sends it to a person.",
        _CLAIM,
        ["order_id", "reason"],
    ),
    _function(
        "escalate_to_human",
        "Pass the chat to a person: when the customer asks for one, reports illness or a safety "
        "problem, or disputes a decision.",
        {
            "order_id": _CLAIM["order_id"],
            "summary": {"type": "string", "description": "One sentence for the support team"},
        },
        ["summary"],
    ),
]


async def run_tool(
    pool: asyncpg.Pool, customer: uuid.UUID, session_id: str, name: str, arguments: str | dict
) -> dict:
    """Always returns something the model can read. Bad arguments are an answer, not a crash."""
    try:
        args = json.loads(arguments or "{}") if isinstance(arguments, str) else arguments
        if name == "list_orders":
            return {"orders": await shop.list_orders(pool, customer)}
        if name in ("check_refund", "issue_refund"):
            parsed = RefundArgs.model_validate(args)
            claim = parsed.claim()
            if parsed.reason == "not_delivered" and not parsed.whole_order_missing:
                # One missing item is easily taken for a missing order, which only a person settles.
                checked = await shop.check_refund(pool, customer, parsed.order_id, claim)
                if checked["code"] == "delivery_disputed":
                    return {
                        "order_id": parsed.order_id,
                        "issued": False,
                        "error": "Our records say this order was delivered.",
                        "retry": "If only some items did not come, call again with "
                        "missing_item and their lines. If the customer says the whole order "
                        "never came, call again with whole_order_missing true.",
                    }
            if name == "check_refund":
                result = await shop.check_refund(pool, customer, parsed.order_id, claim)
            else:
                result = await shop.issue_refund(pool, customer, session_id, parsed.order_id, claim)
            if result["code"] == "order_not_found":  # often an id the model made up
                result["retry"] = "Call again with the right order_id from this customer's orders."
                result["orders"] = await shop.list_orders(pool, customer)
            elif result["code"] == "not_delivered_yet" and parsed.reason == "late":
                result["retry"] = (
                    "The order has not arrived at all. If the customer wants their money back, "
                    "call again with not_delivered."
                )
            return result
        if name == "escalate_to_human":
            parsed = EscalateArgs.model_validate(args)
            return await shop.escalate(pool, customer, session_id, parsed.order_id, parsed.summary)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(map(str, err['loc'])) or 'arguments'}: {err['msg']}" for err in e.errors()
        )
        return {"error": f"Bad arguments. {problems}"}
    except json.JSONDecodeError:
        return {"error": "Bad arguments. They must be a JSON object."}
    return {"error": f"There is no tool called {name[:40]}."}
