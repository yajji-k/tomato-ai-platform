"""MCP server at /mcp: lets an AI assistant ask about spend, errors, traces and live prompts.

Read only. These bearer tokens work, and none can change anything here:

- MCP_TOKEN and REVIEWER_TOKEN see every team. ADMIN_TOKEN is refused, so an assistant never holds
  a token that can edit budgets or create keys.
- A team's ordinary API key sees that team and nothing else.

No tool returns message text, not even redacted. It would let whoever wrote a prompt speak to the
assistant that reads the trace. The dashboard shows it to people instead.
"""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
from fastapi import FastAPI
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from tomato.common.breaker import Breaker
from tomato.common.keys import hash_key
from tomato.common.money import IST, period_start, to_inr
from tomato.common.settings import get_settings

from .deps import is_token
from .metrics import STATS, shown

server = MCPServer(
    "tomato-ai-platform",
    instructions=(
        "Read-only facts about Tomato's AI platform: spend, latency, errors, budgets, traces and "
        "live prompt versions per team. Days are Indian days and money is in rupees. A team's own "
        "key sees only that team."
    ),
    log_level=None,  # The service that hosts this decides about logging.
)
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


@dataclass(frozen=True)
class Caller:
    app: FastAPI
    team_id: UUID | None  # None means every team
    team: str | None

    @property
    def pool(self) -> asyncpg.Pool:
        return self.app.state.pool


def _caller(ctx: Context) -> Caller:
    return ctx.request_context.request.state.caller


# --- arguments ---

Period = Annotated[
    Literal["today", "yesterday", "last_7_days", "last_30_days", "this_month", "last_month"],
    Field(description="Indian calendar days. last_7_days and last_30_days include today."),
]
Day = Annotated[
    date | None,
    Field(description="YYYY-MM-DD, an Indian day. If set, start_date and end_date replace period."),
]
Team = Annotated[
    str | None,
    Field(description="A team's name. Leave out for every team the token can see."),
]


def _window(
    period: str, start_date: date | None, end_date: date | None, now: datetime | None = None
) -> tuple[datetime, datetime, dict]:
    """Start (included) and end (not included), and how to describe them in the answer."""
    today = (now or datetime.now(IST)).astimezone(IST).date()
    if end_date and not start_date:
        raise ToolError("end_date needs a start_date")
    if start_date:
        first, last = start_date, end_date or today
        if last < first:
            raise ToolError("end_date is before start_date")
        if (last - first).days > 366:
            raise ToolError("Ask for at most a year at a time")
    elif period == "yesterday":
        first = last = today - timedelta(days=1)
    elif period == "last_month":
        last = today.replace(day=1) - timedelta(days=1)
        first = last.replace(day=1)
    else:
        last = today
        first = {
            "today": today,
            "last_7_days": today - timedelta(days=6),
            "last_30_days": today - timedelta(days=29),
            "this_month": today.replace(day=1),
        }[period]
    start = datetime.combine(first, time(), IST)
    end = datetime.combine(last, time(), IST) + timedelta(days=1)
    return start, end, {"first_day": str(first), "last_day": str(last), "timezone": "Asia/Kolkata"}


async def _team_id(caller: Caller, name: str | None) -> UUID | None:
    """The team to filter by. Nothing about other teams leaks to a team's key, not even names."""
    if caller.team_id:
        if name and name.casefold() != caller.team.casefold():
            raise ToolError(f"This key can only see its own team, {caller.team!r}")
        return caller.team_id
    if not name:
        return None
    rows = await caller.pool.fetch(
        "SELECT id FROM teams WHERE lower(name) = lower($1) ORDER BY name <> $1 LIMIT 1", name
    )
    if not rows:
        raise ToolError(f"No team is named {name!r}. list_teams shows the names")
    return rows[0]["id"]


# --- tools ---


@server.tool(annotations=READ_ONLY)
async def spend_by_team(
    ctx: Context,
    period: Period = "yesterday",
    start_date: Day = None,
    end_date: Day = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """Teams ranked by what they spent on models, highest first. Answers questions such as "which
    team spent the most yesterday?". Spend includes evals and shadow traffic."""
    caller = _caller(ctx)
    start, end, days = _window(period, start_date, end_date)
    rows = await caller.pool.fetch(
        """SELECT s.*, coalesce(t.name, 'deleted team ' || s.team_id) AS team,
                  sum(s.cost) OVER () AS total, count(*) OVER () AS teams
           FROM (SELECT team_id, sum(cost_micro_inr)::bigint AS cost,
                        sum(total_tokens)::bigint AS tokens,
                        count(*) FILTER (WHERE kind = 'request') AS requests
                 FROM traces WHERE ts >= $1 AND ts < $2 AND ($3::uuid IS NULL OR team_id = $3)
                 GROUP BY team_id) s
           LEFT JOIN teams t ON t.id = s.team_id
           ORDER BY s.cost DESC, s.tokens DESC, team LIMIT $4""",
        start, end, caller.team_id, limit,
    )  # fmt: skip
    return {
        **days,
        "total_spend_inr": to_inr(int(rows[0]["total"])) if rows else 0,
        "teams_with_traffic": rows[0]["teams"] if rows else 0,
        "teams": [
            {
                "rank": i,
                "team": r["team"],
                "spend_inr": to_inr(r["cost"]),
                "tokens": r["tokens"],
                "requests": r["requests"],
            }
            for i, r in enumerate(rows, 1)
        ],
    }


@server.tool(annotations=READ_ONLY)
async def usage_report(
    ctx: Context,
    team: Team = None,
    period: Period = "today",
    start_date: Day = None,
    end_date: Day = None,
) -> dict[str, Any]:
    """Requests, error rate, p50 and p95 latency, cache hit rate, fallbacks, tokens and spend, in
    total and per model, for one team or all of them."""
    caller = _caller(ctx)
    start, end, days = _window(period, start_date, end_date)
    team_id = await _team_id(caller, team)
    where = "FROM traces WHERE ts >= $1 AND ts < $2 AND ($3::uuid IS NULL OR team_id = $3)"
    totals = await caller.pool.fetchrow(f"SELECT {STATS} {where}", start, end, team_id)
    models = await caller.pool.fetch(
        f"SELECT provider, model, {STATS} {where} AND provider IS NOT NULL "
        "GROUP BY provider, model ORDER BY cost DESC, requests DESC LIMIT 50",
        start, end, team_id,
    )  # fmt: skip
    return {
        **days,
        "team": caller.team or team or "all teams",
        "totals": shown(totals),
        "models": [shown(r) for r in models],
    }


@server.tool(annotations=READ_ONLY)
async def list_teams(
    ctx: Context, limit: Annotated[int, Field(ge=1, le=200)] = 50
) -> dict[str, Any]:
    """Teams with their budget, what they have spent of it in the current budget period, and their
    routing policy. The teams closest to their rupee budget come first."""
    caller = _caller(ctx)
    rows = await caller.pool.fetch(
        """SELECT t.name, t.policy, t.budget_period, t.budget_micro_inr, t.budget_tokens,
                  t.default_rpm, t.blocked_topics, t.pii_redaction, t.cache_enabled,
                  s.cost, s.tokens, count(*) OVER () AS teams
           FROM teams t CROSS JOIN LATERAL (
             SELECT coalesce(sum(cost_micro_inr), 0)::bigint AS cost,
                    coalesce(sum(total_tokens), 0)::bigint AS tokens
             FROM traces WHERE team_id = t.id AND kind <> 'guardrail'
               AND ts >= CASE t.budget_period WHEN 'day' THEN $2::timestamptz ELSE $3 END) s
           WHERE CASE WHEN $1::uuid IS NULL THEN NOT t.is_eval ELSE t.id = $1 END
           ORDER BY s.cost::float8 / nullif(t.budget_micro_inr, 0) DESC NULLS LAST, t.name
           LIMIT $4""",
        caller.team_id, period_start("day"), period_start("month"), limit,
    )  # fmt: skip
    teams = []
    for r in rows:
        budget = r["budget_micro_inr"]
        teams.append(
            {
                "team": r["name"],
                "policy": r["policy"],
                "budget_period": r["budget_period"],
                "budget_inr": to_inr(budget),
                "spent_inr": to_inr(r["cost"]),
                "budget_used": round(r["cost"] / budget, 4) if budget else None,
                "budget_tokens": r["budget_tokens"],
                "tokens_used": r["tokens"],
                "requests_per_minute": r["default_rpm"],
                "blocked_topics": r["blocked_topics"],
                "pii_redaction": r["pii_redaction"],
                "cache_enabled": r["cache_enabled"],
            }
        )
    return {"team_count": rows[0]["teams"] if rows else 0, "teams": teams}


_TRACE = """tr.trace_id, tr.ts, tr.kind, tr.status, tr.http_status, tr.error_code, tr.route,
tr.requested_model, tr.provider, tr.model, tr.total_tokens, tr.cost_micro_inr, tr.latency_ms,
tr.overhead_ms, tr.cache, tr.fallback, tr.session_id,
coalesce(t.name, 'deleted team ' || tr.team_id) AS team"""


# Callers choose these freely, so a sentence in one could be an instruction for the assistant.
_FROM_CALLERS = ("requested_model", "session_id", "prompt_name")
_IDENTIFIER = re.compile(r"[\w.:/@+\-]{1,100}")


def _trace(row: asyncpg.Record) -> dict:
    out = dict(row)
    for name in _FROM_CALLERS:
        if out.get(name) and not _IDENTIFIER.fullmatch(out[name]):
            out[name] = "(not shown: not a plain identifier)"
    out["cost_inr"] = to_inr(out.pop("cost_micro_inr"))
    out["ts"] = out["ts"].astimezone(IST).isoformat(timespec="milliseconds")
    if "attempts" in out:
        # An attempt's error is the provider's own words, so it stays out like other text.
        keep = ("provider", "model", "outcome", "status", "ms")
        out["attempts"] = [{k: a.get(k) for k in keep} for a in out["attempts"]]
    return out


@server.tool(annotations=READ_ONLY)
async def find_traces(
    ctx: Context,
    team: Team = None,
    period: Period = "today",
    start_date: Day = None,
    end_date: Day = None,
    status: Literal["ok", "error", "blocked", "rate_limited", "budget_exceeded", "cancelled"]
    | None = None,
    fallback_only: bool = False,
    order: Literal["newest", "slowest", "most_expensive"] = "newest",
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """Single requests: which failed, fell back to another provider, were slowest or cost most.
    Message text is never included; people can read it, redacted, in the dashboard."""
    caller = _caller(ctx)
    start, end, days = _window(period, start_date, end_date)
    column = {"newest": "tr.ts", "slowest": "tr.latency_ms", "most_expensive": "tr.cost_micro_inr"}
    rows = await caller.pool.fetch(
        f"""SELECT {_TRACE} FROM traces tr LEFT JOIN teams t ON t.id = tr.team_id
            WHERE tr.ts >= $1 AND tr.ts < $2 AND ($3::uuid IS NULL OR tr.team_id = $3)
              AND ($4::text IS NULL OR tr.status = $4) AND (NOT $5 OR tr.fallback)
            ORDER BY {column[order]} DESC, tr.trace_id LIMIT $6""",
        start, end, await _team_id(caller, team), status, fallback_only, limit,
    )  # fmt: skip
    return {**days, "traces": [_trace(r) for r in rows]}


@server.tool(annotations=READ_ONLY)
async def get_trace(ctx: Context, trace_id: str) -> dict[str, Any]:
    """One request in detail, with every provider attempt, tokens, cost, timing and the kinds of
    personal data that were redacted. Message text is never included."""
    caller = _caller(ctx)
    row = await caller.pool.fetchrow(
        f"""SELECT {_TRACE}, tr.policy, tr.stream, tr.prompt_tokens, tr.completion_tokens,
                   tr.usage_estimated, tr.ttft_ms, tr.provider_ms, tr.cache_similarity,
                   tr.attempts, tr.pii, tr.blocked_topic, tr.schema_repaired, tr.prompt_name,
                   tr.prompt_version
            FROM traces tr LEFT JOIN teams t ON t.id = tr.team_id
            WHERE tr.trace_id = $1 AND ($2::uuid IS NULL OR tr.team_id = $2)""",
        trace_id, caller.team_id,
    )  # fmt: skip
    if not row:
        raise ToolError("No trace with this id")
    return _trace(row)


@server.tool(annotations=READ_ONLY)
async def live_prompts(ctx: Context) -> dict[str, Any]:
    """Which version of each prompt is live, the newest version, and when the live one changed."""
    rows = await _caller(ctx).pool.fetch(
        """SELECT p.name, l.version AS live_version, l.updated_at AS live_since,
                  (SELECT max(version) FROM prompt_versions WHERE prompt_id = p.id) AS newest
           FROM prompts p
           LEFT JOIN prompt_labels l ON l.prompt_id = p.id AND l.label = 'production'
           ORDER BY p.name LIMIT 200"""
    )
    return {
        "prompts": [
            {
                "prompt": r["name"],
                "live_version": r["live_version"],
                "newest_version": r["newest"],
                "live_since": r["live_since"]
                and r["live_since"].astimezone(IST).isoformat(timespec="seconds"),
            }
            for r in rows
        ]
    }


@server.tool(annotations=READ_ONLY)
async def provider_health(ctx: Context) -> dict[str, Any]:
    """Each model provider's circuit breaker, right now. "open" means the gateway is skipping it."""
    state = _caller(ctx).app.state
    breaker = Breaker(state.redis)
    return {
        "providers": [
            {"provider": p.name, "models": len(p.models), **await breaker.describe(p.name)}
            for p in state.registry.providers.values()
        ]
    }


# --- serving ---


async def _authenticate(app: FastAPI, token: str) -> Caller | None:
    settings = get_settings()
    if is_token(token, settings.mcp_token) or is_token(token, settings.reviewer_token):
        return Caller(app, None, None)
    row = await app.state.pool.fetchrow(
        "SELECT t.id, t.name FROM api_keys k JOIN teams t ON t.id = k.team_id "
        "WHERE k.key_hash = $1 AND k.revoked_at IS NULL",
        hash_key(token),
    )
    return Caller(app, row["id"], row["name"]) if row else None


def _refuse(status: int, message: str, **headers: str) -> JSONResponse:
    return JSONResponse(
        {"error": message}, status, {k.replace("_", "-"): v for k, v in headers.items()}
    )


class _Endpoint:
    """Checks the token on every request, so revoking a key works at once."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await (await self._target(scope))(scope, receive, send)

    async def _target(self, scope: Scope) -> ASGIApp:
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin and urlsplit(origin).netloc != headers.get("host"):
            return _refuse(403, "Requests from other websites are not allowed")
        scheme, _, token = headers.get("authorization", "").partition(" ")
        caller = (
            await _authenticate(scope["app"], token.strip())
            if scheme.lower() == "bearer" and token.strip()
            else None
        )
        if not caller:
            return _refuse(
                401,
                "Send MCP_TOKEN or a team's API key as 'Authorization: Bearer <token>'",
                WWW_Authenticate='Bearer realm="tomato"',
            )
        if scope["method"] != "POST":
            # There are no sessions and nothing to push, so no stream to open with GET.
            return _refuse(405, "Use POST", Allow="POST")
        scope["state"] = {**scope.get("state", {}), "caller": caller}
        return scope["app"].state.mcp


route = Route("/mcp", _Endpoint(), include_in_schema=False)


@asynccontextmanager
async def serving(app: FastAPI) -> AsyncIterator[None]:
    """Runs the server for the life of the app. Stateless, so any replica can answer."""
    # The library's host check needs a list of public names. The token already stops the attack it
    # is for, a website reaching this server through a visitor's browser.
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app.state.mcp = server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    async with app.state.mcp.router.lifespan_context(app.state.mcp):
        yield
