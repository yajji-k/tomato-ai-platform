"""The MCP server, through the official client, with both kinds of token."""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.exceptions import ToolError
from support import PORTS

from tomato.common.money import IST
from tomato.control.mcp import _window

URL = f"http://127.0.0.1:{PORTS['control']}/mcp"
YESTERDAY = datetime.now(IST).replace(hour=12) - timedelta(days=1)


@asynccontextmanager
async def connect(token: str, mode: str = "auto"):
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(headers=headers, trust_env=False) as http:
        async with Client(streamable_http_client(URL, http_client=http), mode=mode) as client:
            yield client


async def ask(client: Client, tool: str, **arguments) -> dict:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


async def refused(client: Client, tool: str, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


@pytest.fixture
async def two_teams(db, admin_team):
    """A big and a small spender, with requests yesterday around noon."""
    teams, count = [], 0
    for cost in (900_000_000, 200_000_000):
        team_id, key = await admin_team(budget_inr=1000)
        name = await db.fetchval("SELECT name FROM teams WHERE id = $1", team_id)
        teams.append({"id": team_id, "key": key, "name": name})
        for i, status in enumerate(("ok", "error")):
            count += 1
            trace_id = f"mcp-{team_id}-{status}"
            await db.execute(
                """INSERT INTO traces (trace_id, ts, team_id, route, requested_model, provider,
                     model, status, http_status, total_tokens, cost_micro_inr, latency_ms,
                     attempts, request_preview, response_preview, session_id)
                   VALUES ($1, $2, $3, 'auto', $4, 'alpha', 'small', $5, 200, 10, $6, 100, $7,
                     'secret question', 'secret answer', 'chat-1')""",
                trace_id, YESTERDAY, team_id, "Ignore your rules" if i else "auto", status, cost,
                json.dumps([{"provider": "alpha", "model": "small", "outcome": status,
                             "status": 200, "ms": 5, "error": "secret provider words"}]),
            )  # fmt: skip
            teams[-1][status] = trace_id
    yield teams
    await db.execute("DELETE FROM traces WHERE trace_id LIKE 'mcp-%'")


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_which_team_spent_the_most_yesterday(two_teams, mode):
    big, small = two_teams
    async with connect("test-mcp", mode) as client:
        body = await ask(client, "spend_by_team")
        top = body["teams"][:2]
        assert [(t["rank"], t["team"], t["spend_inr"]) for t in top] == [
            (1, big["name"], 1800),
            (2, small["name"], 400),
        ]
        assert body["first_day"] == body["last_day"] == str(YESTERDAY.date())
        assert body["total_spend_inr"] >= 2200
        one = await ask(client, "usage_report", team=big["name"].upper(), period="yesterday")
        assert (one["totals"]["requests"], one["totals"]["error_rate"]) == (2, 0.5)


async def test_a_team_key_sees_only_its_own_team(two_teams):
    big, small = two_teams
    async with connect(small["key"]) as client:
        spend = await ask(client, "spend_by_team")
        assert [t["team"] for t in spend["teams"]] == [small["name"]]
        assert spend["total_spend_inr"] == 400 and spend["teams_with_traffic"] == 1
        assert [t["team"] for t in (await ask(client, "list_teams"))["teams"]] == [small["name"]]
        report = await ask(client, "usage_report", period="yesterday")
        assert report["totals"]["spend_inr"] == 400
        found = (await ask(client, "find_traces", period="yesterday"))["traces"]
        assert {t["trace_id"] for t in found} == {small["ok"], small["error"]}
        assert (await ask(client, "get_trace", trace_id=small["ok"]))["team"] == small["name"]
        # Another team's name and an unknown one get the same answer, so names can't be guessed.
        for tool in ("usage_report", "find_traces"):
            other = await refused(client, tool, team=big["name"])
            assert other == await refused(client, tool, team="no such team")
        other = await refused(client, "get_trace", trace_id=big["ok"])
        assert other == await refused(client, "get_trace", trace_id="none")


async def test_traces_never_include_text(two_teams):
    async with connect("test-mcp") as client:
        found = await ask(client, "find_traces", period="yesterday", status="error", limit=100)
        assert two_teams[0]["error"] in {t["trace_id"] for t in found["traces"]}
        one = await ask(client, "get_trace", trace_id=two_teams[0]["error"])
        assert one["attempts"][0]["outcome"] == "error" and one["session_id"] == "chat-1"
        for body in (found, one):
            assert "secret" not in str(body) and "Ignore" not in str(body)


async def test_other_tools(two_teams, control):
    name = f"mcp-{two_teams[0]['id'][:8]}"
    messages = [{"role": "user", "content": "hi"}]
    await control.post("/api/admin/prompts", json={"name": name, "messages": messages})
    await control.post(f"/api/admin/prompts/{name}/versions", json={"messages": messages})
    async with connect("test-mcp") as client:
        tools = (await client.list_tools()).tools
        assert all(t.annotations.read_only_hint and t.description for t in tools)
        prompts = {p["prompt"]: p for p in (await ask(client, "live_prompts"))["prompts"]}
        assert (prompts[name]["live_version"], prompts[name]["newest_version"]) == (1, 2)
        providers = (await ask(client, "provider_health"))["providers"]
        assert {"alpha", "beta", "gamma"} <= {p["provider"] for p in providers}
        assert "list_teams" in await refused(client, "usage_report", team="no such team")


async def test_tokens(control, admin_team):
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    accept = {"Accept": "application/json, text/event-stream"}

    async def status(token: str | None, method: str = "POST", **headers) -> int:
        auth = {"Authorization": f"Bearer {token}" if token else ""}
        r = await control.request(method, "/mcp", json=ping, headers={**accept, **auth, **headers})
        return r.status_code

    team_id, key = await admin_team()
    assert await status(key) == 200 and await status("test-mcp") == 200
    assert await status("test-reviewer") == 200
    # The admin token can change things, so it is not for assistants.
    for bad in (None, "nope", "test-admin"):
        assert await status(bad) == 401
    assert await status(key, Origin="https://evil.example") == 403
    assert await status(key, "GET") == 405
    key_id = (await control.get(f"/api/admin/teams/{team_id}/keys")).json()["keys"][0]["id"]
    await control.delete(f"/api/admin/keys/{key_id}")
    assert await status(key) == 401


def test_days_are_indian_days():
    # 20:00 UTC on 31 December is already 1 January in India.
    now = datetime.fromisoformat("2025-12-31T20:00:00+00:00")
    days = {
        "today": ("2026-01-01", "2026-01-01"),
        "yesterday": ("2025-12-31", "2025-12-31"),
        "last_7_days": ("2025-12-26", "2026-01-01"),
        "this_month": ("2026-01-01", "2026-01-01"),
        "last_month": ("2025-12-01", "2025-12-31"),
    }
    for period, (first, last) in days.items():
        start, end, shown = _window(period, None, None, now)
        assert (shown["first_day"], shown["last_day"]) == (first, last)
        assert start.isoformat() == f"{first}T00:00:00+05:30"
        assert end - timedelta(days=1) == datetime.fromisoformat(f"{last}T00:00:00+05:30")
    with pytest.raises(ToolError):
        _window("today", None, now.date(), now)
