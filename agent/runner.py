"""One turn of the conversation: call the model, run its tools, repeat, check the answer."""

import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import asyncpg

from tomato.common.money import IST
from tomato.common.pii import redact

from . import shop
from .checks import find_problem, looks_english
from .llm import Gateway, GatewayError
from .prompt import PromptSource
from .tools import TOOLS, run_tool

log = logging.getLogger(__name__)

MAX_MODEL_CALLS = 8  # per turn
MAX_TOOL_CALLS = 5  # per model reply
MAX_TURNS = 30  # per chat
KEEP_TURNS = 6  # sent to the model, so a small context window still holds the system prompt
TURN_LIMIT = timedelta(minutes=10)

Emit = Callable[[dict], Awaitable[None]]


class Busy(Exception):
    """Another turn is running in this chat."""


class ChatFull(Exception):
    """The chat has used all its turns."""


def _recent(messages: list[dict]) -> list[dict]:
    """Cuts at a customer message, so a tool result is never sent without its call."""
    starts = [i for i, m in enumerate(messages) if m["role"] == "user"]
    return messages[starts[-KEEP_TURNS] :] if len(starts) > KEEP_TURNS else messages


def _plain_reply(results: list[dict]) -> str:
    """A truthful answer built from this turn's tool results, for when the model fails."""
    parts = []
    for r in results:
        if r.get("issued"):
            parts.append(
                f"₹{r['amount_inr']:.2f} for order {r['order_id']} has been refunded to your "
                f"{r['refund_to']}."
            )
        elif r.get("sent_to_human"):
            parts.append(r["explanation"])
    if parts and not any(r.get("issued") for r in results):
        parts.append("Nothing has been refunded so far.")
    if not parts and results and results[-1].get("decision") == "deny":
        parts.append(results[-1]["explanation"])
    return " ".join(dict.fromkeys(parts))


def _error_reply(error: GatewayError) -> str:
    if error.code == "blocked_topic":
        return "I can only help with Tomato orders and refunds."
    if error.status == 429:
        return "I'm handling too many chats right now. Please try again in a minute."
    return "I can't answer right now, and nothing has been refunded. Please try again shortly."


class Agent:
    def __init__(self, pool: asyncpg.Pool, gateway: Gateway, prompts: PromptSource):
        self.pool, self._gateway, self._prompts = pool, gateway, prompts

    async def claim_turn(self, session_id: str) -> asyncpg.Record:
        """Locks the chat for one turn. The lock expires by itself if the process dies."""
        row = await self.pool.fetchrow(
            "UPDATE shop.agent_sessions s SET busy_until = now() + $2, turns = turns + 1 "
            "FROM shop.customers c WHERE s.id = $1 AND c.id = s.customer_id "
            "AND s.busy_until < now() AND s.turns < $3 "
            "RETURNING s.id, s.customer_id, s.messages, c.name",
            session_id,
            TURN_LIMIT,
            MAX_TURNS,
        )
        if row:
            return row
        turns = await self.pool.fetchval(
            "SELECT turns FROM shop.agent_sessions WHERE id = $1", session_id
        )
        if turns is None:
            raise LookupError(session_id)
        raise ChatFull if turns >= MAX_TURNS else Busy

    async def run_turn(
        self, session: asyncpg.Record, text: str, emit: Emit, fail_provider: str | None = None
    ) -> str:
        # The gateway redacts too. Doing it here keeps phone numbers out of the agent's own tables.
        history = [*session["messages"], {"role": "user", "content": redact(text)}]
        steps: list[dict] = []
        results: list[dict] = []

        async def record(step: dict) -> None:
            steps.append(step)
            await emit({"type": "step", "step": step})

        keep = True
        try:
            reply = await self._loop(session, history, results, record, fail_provider)
        except GatewayError as e:
            await record({"kind": "error", "status": e.status, "code": e.code})
            reply = _plain_reply(results)
            if not reply:
                reply = _error_reply(e)
                # Forget the message. A blocked one would otherwise block every later turn.
                keep = False
        except Exception:
            log.exception("turn failed in %s", session["id"])
            reply = _plain_reply(results) or _error_reply(GatewayError(500, "agent_error"))
            keep = False
        history.append({"role": "assistant", "content": reply})
        await self.pool.execute(
            "UPDATE shop.agent_sessions SET busy_until = '-infinity', steps = steps || $2, "
            "messages = $3 WHERE id = $1",
            session["id"],
            steps,
            history if keep else session["messages"],
        )
        return reply

    async def _loop(
        self,
        session: asyncpg.Record,
        history: list[dict],
        results: list[dict],
        record: Emit,
        fail_provider: str | None,
    ) -> str:
        prompt = await self._prompts.get()
        system = prompt.render(
            customer_name=session["name"],
            now=datetime.now(UTC).astimezone(IST).strftime("%d %b %Y, %I:%M %p"),
        )
        correction: list[dict] = []  # sent to the model but not kept
        corrected = retried = False
        for _ in range(MAX_MODEL_CALLS):
            answer = await self._gateway.chat(
                [*system, *_recent(history), *correction],
                TOOLS,
                session["id"],
                prompt,
                fail_provider,
            )
            await record(answer.step)
            calls = (answer.message.get("tool_calls") or [])[:MAX_TOOL_CALLS]
            content = answer.message.get("content") or ""
            if calls:
                correction, corrected = [], False
                for call in calls:
                    call["id"] = call.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                # Calls go back as received: some providers attach fields they need returned.
                history.append({"role": "assistant", "content": content, "tool_calls": calls})
                for call in calls:
                    result = await self._run_call(session, call, record)
                    results.append(result)
                    history.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                    )
                continue
            retry = results[-1].get("retry") if results and not retried else None
            if retry:  # small models tend to pass this question on to the customer
                retried = True
                problem = f"Your last tool call needs a correction before you answer. {retry}"
            else:
                outcome = await shop.outcomes(self.pool, session["id"])
                problem = find_problem(content, [*system, *history], outcome)
            if problem is None:
                # The checks can't read every language, so say what happened in our own words too.
                facts = "" if looks_english(content) else _plain_reply(results)
                return "\n\n".join(filter(None, (content.strip(), facts)))
            await record({"kind": "check", "problem": problem})
            if corrected:
                break
            corrected = True
            correction = [
                {"role": "assistant", "content": content or "(empty)"},
                {"role": "user", "content": f"[Automatic check, not the customer] {problem}"},
            ]
        return _plain_reply(results) or (
            "Sorry, I couldn't work that out, and nothing has been refunded for it. "
            "Which order is it, and what went wrong?"
        )

    async def _run_call(self, session: asyncpg.Record, call: dict, record: Emit) -> dict:
        function = call.get("function") or {}
        name = str(function.get("name") or "")
        arguments = function.get("arguments") or "{}"
        started = time.monotonic()
        result = await run_tool(self.pool, session["customer_id"], session["id"], name, arguments)
        await record(
            {
                "kind": "tool",
                "name": name[:40],
                "arguments": arguments,
                "result": result,
                "ms": round((time.monotonic() - started) * 1000),
            }
        )
        return result
