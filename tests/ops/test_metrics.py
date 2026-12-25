from datetime import UTC, datetime, timedelta

import pytest


async def add(pool, team_id, minutes_ago=1, **values):
    row = {
        "trace_id": f"t{await pool.fetchval('SELECT count(*) FROM traces')}",
        "ts": datetime.now(UTC) - timedelta(minutes=minutes_ago),
        "team_id": team_id, "route": "auto", "requested_model": "auto", "status": "ok",
        "http_status": 200, "latency_ms": 100, "provider": "a", "model": "m", **values,
    }  # fmt: skip
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    await pool.execute(f"INSERT INTO traces ({', '.join(row)}) VALUES ({marks})", *row.values())


async def test_totals_follow_the_definitions(api, pool, team):
    for ms in (100, 200, 300):
        await add(pool, team.id, latency_ms=ms, cost_micro_inr=1_000_000, cache="miss")
    await add(pool, team.id, cache="hit", latency_ms=200, saved_micro_inr=500_000)
    await add(pool, team.id, status="error", latency_ms=9000, attempts=[
        {"provider": "a", "outcome": "timeout"}, {"provider": "b", "outcome": "ok"}])  # fmt: skip
    await add(pool, team.id, status="blocked", latency_ms=1)
    await add(pool, team.id, kind="eval", cost_micro_inr=2_000_000, latency_ms=5000)
    await add(pool, team.id, minutes_ago=60 * 25, cost_micro_inr=9_000_000)
    body = (await api.get("/api/admin/metrics?range=24h")).json()
    t = body["totals"]
    assert (t["requests"], t["errors"], t["blocked"]) == (6, 1, 1)
    assert t["spend_inr"] == 5 and t["saved_inr"] == 0.5
    assert t["p50_ms"] == 200 and t["error_rate"] == pytest.approx(1 / 6)
    assert t["cache_hit_rate"] == 0.25
    assert body["teams"][0]["team"] == "support" and body["teams"][0]["spend_inr"] == 5
    assert sum(p["requests"] for p in body["series"]) == 6
    failed = {p["provider"]: p["failed"] for p in body["providers"]}
    assert failed == {"a": 1, "b": 0}


@pytest.mark.parametrize(("span", "points"), [("1h", 30), ("24h", 48), ("7d", 42), ("30d", 30)])
async def test_empty_ranges_still_have_every_bucket(api, span, points):
    body = (await api.get(f"/api/admin/metrics?range={span}")).json()
    assert len(body["series"]) == points
    assert body["totals"]["error_rate"] is None and body["totals"]["spend_inr"] == 0


async def test_filters_by_team(api, pool, team):
    await add(pool, team.id)
    await add(pool, "00000000-0000-0000-0000-000000000001", cost_micro_inr=5)
    body = (await api.get(f"/api/admin/metrics?team_id={team.id}")).json()
    assert body["totals"]["requests"] == 1 and len(body["teams"]) == 1
    every = (await api.get("/api/admin/metrics")).json()["teams"]
    assert [t["team"] for t in every] == ["deleted team", "support"]
