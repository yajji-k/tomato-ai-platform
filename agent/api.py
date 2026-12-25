"""The agent's HTTP API and chat page, all under /agent.

There is no real sign-in: picking a demo customer stands in for one. After that the unguessable
session id is the credential, and it is tied to that customer on the server.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from tomato.common.db import create_pool
from tomato.common.money import to_inr
from tomato.common.settings import get_settings

from . import shop
from .llm import Gateway
from .prompt import PromptSource
from .runner import Agent, Busy, ChatFull

log = logging.getLogger(__name__)
router = APIRouter(prefix="/agent")
PAGE = Path(__file__).parent / "page.html"
_turns: set[asyncio.Task] = set()  # keeps running turns from being garbage collected


@asynccontextmanager
async def open_agent() -> AsyncIterator[Agent]:
    """Put the result on `app.state.agent` of whichever app includes the router."""
    s = get_settings()
    if not s.agent_api_key:
        log.warning("AGENT_API_KEY is not set, so the gateway will refuse the refund agent")
    pool = await create_pool()
    try:
        async with aiohttp.ClientSession() as http:
            yield Agent(
                pool,
                Gateway(http, s.gateway_url, s.agent_api_key, s.agent_model),
                PromptSource(http, s.control_url, s.agent_api_key),
            )
            if _turns:
                await asyncio.wait(_turns, timeout=20)
    finally:
        await pool.close()


class NewSession(BaseModel):
    persona: str


class NewMessage(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    # Demonstrates fallback. The gateway ignores it unless EVAL_HOOKS_ENABLED is set.
    fail_provider: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,40}$")


def _agent(request: Request) -> Agent:
    return request.app.state.agent


@router.get("", include_in_schema=False)
async def page():
    return FileResponse(PAGE, media_type="text/html")


@router.get("/api/personas")
async def personas():
    return {
        "personas": [
            {"id": key, "name": p["name"], "about": p["about"], "try": p["try"]}
            for key, p in shop.PERSONAS.items()
        ]
    }


@router.post("/api/sessions", status_code=201)
async def create_session(body: NewSession, request: Request):
    if body.persona not in shop.PERSONAS:
        raise HTTPException(404, "No such demo customer")
    session_id = await shop.create_session(_agent(request).pool, body.persona)
    return await get_session(session_id, request)


@router.get("/api/sessions/{session_id}")
async def get_session(session_id: str, request: Request):
    pool = _agent(request).pool
    row = await pool.fetchrow(
        "SELECT s.*, c.name, c.persona FROM shop.agent_sessions s "
        "JOIN shop.customers c ON c.id = s.customer_id WHERE s.id = $1",
        session_id,
    )
    if row is None:
        raise HTTPException(404, "No such chat")
    return {
        "session_id": session_id,
        "customer": {"name": row["name"], "persona": row["persona"]},
        "orders": await shop.list_orders(pool, row["customer_id"]),
        "messages": [
            {"role": m["role"], "content": m["content"]}
            for m in row["messages"]
            if m["role"] in ("user", "assistant") and not m.get("tool_calls")
        ],
        "steps": row["steps"],
        **await shop.outcomes(pool, session_id),
    }


@router.get("/api/sessions/{session_id}/traces")
async def session_traces(session_id: str, request: Request):
    """The gateway's own records of this chat. They land a moment after each call."""
    rows = await _agent(request).pool.fetch(
        "SELECT t.trace_id, t.ts, t.provider, t.model, t.status, t.total_tokens, "
        "t.cost_micro_inr, t.latency_ms, t.overhead_ms, t.fallback, t.prompt_version "
        "FROM traces t WHERE t.session_id = $1 "
        "AND EXISTS (SELECT 1 FROM shop.agent_sessions s WHERE s.id = $1) ORDER BY t.ts",
        session_id,
    )
    return {
        "traces": [
            {
                **{k: v for k, v in dict(r).items() if k != "cost_micro_inr"},
                "cost_inr": to_inr(r["cost_micro_inr"]),
            }
            for r in rows
        ]
    }


@router.post("/api/sessions/{session_id}/messages")
async def send_message(session_id: str, body: NewMessage, request: Request):
    """Returns the reply as JSON, or every step as it happens with Accept: text/event-stream."""
    agent = _agent(request)
    try:
        session = await agent.claim_turn(session_id)
    except LookupError:
        raise HTTPException(404, "No such chat") from None
    except Busy:
        raise HTTPException(409, "Still answering your last message") from None
    except ChatFull:
        raise HTTPException(409, "This chat is full. Please start a new one") from None

    events: asyncio.Queue[dict | None] = asyncio.Queue()

    async def turn() -> dict:
        try:
            reply = await agent.run_turn(session, body.text, events.put, body.fail_provider)
            done = {
                "type": "reply",
                "reply": reply,
                **await shop.outcomes(agent.pool, session_id),
                "orders": await shop.list_orders(agent.pool, session["customer_id"]),
            }
            await events.put(done)
            return done
        finally:
            await events.put(None)

    # Its own task, so closing the page cannot stop a turn between a refund and its record.
    task = asyncio.create_task(turn())
    _turns.add(task)
    task.add_done_callback(_turns.discard)

    if "text/event-stream" not in request.headers.get("accept", ""):
        done = await asyncio.shield(task)
        return {k: v for k, v in done.items() if k != "type"}

    async def stream():
        while (event := await events.get()) is not None:
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )
