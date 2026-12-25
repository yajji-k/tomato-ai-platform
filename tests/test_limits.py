import asyncio

from tomato.common.registry import Model, Registry


async def test_rpm_gives_clear_429(gateway, new_team):
    key = await new_team(rpm=3)
    for i in range(3):
        r = await gateway.chat(key, f"ok {i}")
        assert r.status_code == 200
        assert r.headers["x-ratelimit-remaining-requests"] == str(2 - i)
    r = await gateway.chat(key, "too many")
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limit_exceeded"
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert (await gateway.trace(r))["status"] == "rate_limited"


async def test_rpm_holds_under_parallel_requests(gateway, new_team):
    key = await new_team(rpm=10)
    replies = await asyncio.gather(*(gateway.chat(key, f"p{i}") for i in range(30)))
    codes = [r.status_code for r in replies]
    assert codes.count(200) == 10 and codes.count(429) == 20


async def test_rupee_budget_is_enforced(gateway, new_team):
    key = await new_team(budget_inr=0.001)
    codes = []
    for i in range(60):
        r = await gateway.chat(key, f"spend {i} long")
        codes.append(r.status_code)
        if r.status_code == 429:
            break
    assert codes[0] == 200 and codes[-1] == 429
    assert r.json()["error"]["code"] == "budget_exceeded"
    used = await gateway.usage(key)
    assert used["spend_inr"] >= 0.001 and used["remaining_inr"] == 0
    # A stream is refused the same way, before anything is sent.
    assert (await gateway.chat(key, "again", stream=True)).status_code == 429


async def test_parallel_requests_cannot_run_past_the_budget(gateway, new_team):
    key = await new_team(budget_inr=0.01)
    replies = await asyncio.gather(*(gateway.chat(key, f"rush {i} long") for i in range(40)))
    ok = sum(r.status_code == 200 for r in replies)
    assert 1 <= ok < 40
    assert (await gateway.usage(key))["spend_inr"] < 0.03


async def test_zero_and_token_budgets(gateway, new_team, admin_team):
    assert (await gateway.chat(await new_team(budget_inr=0), "x")).status_code == 429
    _, key = await admin_team(budget_tokens=10)
    assert (await gateway.chat(key, "a b c d e f")).status_code == 200
    r = await gateway.chat(key, "more")
    assert (r.status_code, r.json()["error"]["code"]) == (429, "budget_exceeded")


async def test_accounting_matches_provider_counts(gateway, new_team):
    key = await new_team()
    tokens = 0
    for i in range(5):
        stream = i % 2 == 1
        r = await gateway.chat(key, f"count these words {i}", stream=stream)
        t = await gateway.trace(r)
        tokens += t["total_tokens"]
        assert t["prompt_tokens"] == 4 and t["completion_tokens"] == 5
        assert not t["usage_estimated"]
        # alpha-small: $0.05 in, $0.10 out per million, at 92.85 rupees per dollar
        assert t["cost_micro_inr"] == 65  # ceil((4 * 0.05 + 5 * 0.10) * 92.85)
    used = await gateway.usage(key)
    assert used["tokens"] == tokens == 45
    assert used["requests"] == 5
    assert round(used["spend_inr"] * 1e6) == 5 * 65


async def test_missing_usage_is_estimated(gateway, new_team, mock):
    await mock.post("/alpha/control", json={"omit_usage": True})
    t = await gateway.trace(await gateway.chat(await new_team(), "guess my tokens"))
    assert t["usage_estimated"] and t["total_tokens"] > 0


async def test_counters_are_rebuilt_from_traces(gateway, admin_team, control, redis, db):
    team_id, key = await admin_team(budget_inr=1)
    await db.execute(
        "INSERT INTO traces (trace_id, ts, team_id, route, requested_model, status, http_status, "
        "latency_ms, total_tokens, cost_micro_inr) "
        "VALUES ($1, now(), $1::text::uuid, 'default', 'auto', 'ok', 200, 1, 77, 1000000)",
        team_id,
    )
    async for k in redis.scan_iter(f"budget:{team_id}:*"):
        await redis.delete(k)
    assert (await gateway.chat(key, "over budget already")).status_code == 429
    used = (await control.get(f"/api/admin/teams/{team_id}/usage")).json()
    assert (used["tokens"], used["spend_inr"]) == (77, 1.0)


def test_cost_rounds_up():
    registry = Registry({}, usd_inr=100)
    assert registry.cost_micro_inr(Model("p", "m", 0.1, 0.4), 1, 1) == 50
    assert registry.cost_micro_inr(Model("p", "m", 0.001, 0), 1, 0) == 1
