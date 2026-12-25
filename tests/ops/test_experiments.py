from datetime import UTC, datetime

import pytest

URL = "/api/admin/experiments"
count = 0


async def add(pool, team_id, tags, **values):
    global count
    count += 1
    row = {
        "trace_id": f"x{count}", "ts": datetime.now(UTC), "team_id": team_id, "route": "default",
        "requested_model": "auto", "status": "ok", "http_status": 200, "latency_ms": 100,
        "provider": "mock", "model": "small", "tags": tags, **values,
    }  # fmt: skip
    marks = ", ".join(f"${i}" for i in range(1, len(row) + 1))
    await pool.execute(f"INSERT INTO traces ({', '.join(row)}) VALUES ({marks})", *row.values())
    return row["trace_id"]


@pytest.fixture
def start(api, team):
    async def make(status=201, **body):
        base = {"team_id": str(team.id), "name": "try", "kind": "ab", "candidate": "large"}
        r = await api.post(URL, json={**base, **body})
        assert r.status_code == status, r.text
        return r.json()

    return make


async def test_rules_for_starting_one(start, api):
    first = await start()
    assert first["candidate"] == "mock/large" and first["status"] == "running"
    await start(409)
    await start(route="default")  # other traffic
    shadow = await start(kind="shadow", judge_model="small")  # another kind
    assert shadow["budget_inr"] == 100
    await start(422, route="nope")
    await start(422, candidate="nope")
    await start(422, kind="ab", route="best", judge_model="small")
    await start(422, kind="shadow", route="best", judge_model="large")
    await start(422, route="best", percent=0)
    await start(404, team_id="00000000-0000-0000-0000-000000000001")
    assert (await api.post(f"{URL}/{first['id']}/stop")).json()["status"] == "stopped"
    assert (await api.patch(f"{URL}/{first['id']}", json={"percent": 5})).status_code == 409
    second = await start()
    r = await api.patch(f"{URL}/{second['id']}", json={"percent": 50})
    assert r.json()["percent"] == 50
    assert len((await api.get(URL)).json()["experiments"]) == 4
    assert (await api.delete(f"{URL}/{second['id']}")).status_code == 204
    assert (await api.get(f"{URL}/{second['id']}")).status_code == 404


async def test_ab_report(start, api, pool, team):
    e = await start()
    empty = (await api.get(f"{URL}/{e['id']}")).json()["report"]
    assert [a["requests"] for a in empty["arms"]] == [0, 0]

    for arm, ms, cost in (("control", 100, 1_000_000), ("candidate", 200, 1_000_000)):
        tags = {"experiment": e["id"], "arm": arm}
        for i in range(40):
            trace = await add(
                pool, team.id, tags, latency_ms=ms + i % 5, cost_micro_inr=cost + i % 2 * 1000
            )
            score = {"trace_id": trace, "score": 1 if arm == "candidate" else i % 2}
            r = await api.post("/api/feedback", json=score, headers=team.headers)
            assert r.status_code == 204
        await add(pool, team.id, tags, status="error", latency_ms=9000)
        await add(pool, team.id, tags, cache="hit", latency_ms=1)
        await add(pool, team.id, tags, status="rate_limited", latency_ms=1)
    report = (await api.get(f"{URL}/{e['id']}")).json()["report"]
    control, candidate = report["arms"]
    assert control["requests"] == 42 and control["errors"] == 1 and control["answered"] == 40
    assert control["p50_ms"] == 102 and candidate["p50_ms"] == 202
    assert control["feedback_score"] == 0.5 and candidate["feedback_score"] == 1
    d = report["differences"]
    assert d["avg_latency_ms"]["diff"] == pytest.approx(100) and d["avg_latency_ms"]["clear"]
    assert not d["avg_cost_inr"]["clear"] and not d["error_rate"]["clear"]
    assert d["feedback_score"]["clear"] and d["feedback_score"]["low"] > 0


async def test_few_samples_give_no_verdict(start, api, pool, team):
    e = await start()
    for arm, ms in (("control", 100), ("candidate", 900)):
        for i in range(5):
            await add(pool, team.id, {"experiment": e["id"], "arm": arm}, latency_ms=ms + i)
    d = (await api.get(f"{URL}/{e['id']}")).json()["report"]["differences"]["avg_latency_ms"]
    assert d["diff"] == pytest.approx(800) and d["low"] is None and not d["clear"]


async def test_feedback_belongs_to_the_team_that_sent_it(start, api, pool, team):
    e = await start()
    trace = await add(pool, team.id, {"experiment": e["id"], "arm": "control"})
    other = await pool.fetchval("INSERT INTO teams (name) VALUES ('other') RETURNING id")
    await pool.execute("INSERT INTO feedback VALUES ($1, $2, 0)", other, trace)
    body = {"trace_id": trace, "score": 0.25}
    assert (await api.post("/api/feedback", json=body)).status_code == 401
    for score in (0.25, 0.75):
        body["score"] = score
        assert (await api.post("/api/feedback", json=body, headers=team.headers)).status_code == 204
    control = (await api.get(f"{URL}/{e['id']}")).json()["report"]["arms"][0]
    assert control["feedback_count"] == 1 and control["feedback_score"] == 0.75


async def test_shadow_report(start, api, pool, redis, team):
    e = await start(kind="shadow", judge_model="small")
    report = (await api.get(f"{URL}/{e['id']}")).json()["report"]
    assert report["copies"] == 0 and report["candidate"]["avg_cost_inr"] is None
    for i in range(40):
        real = await add(pool, team.id, {}, response_preview=f"real {i}")
        tags = {
            "experiment": e["id"], "shadow_of": real, "same": i < 10, "schema_ok": i % 2 == 0,
            "primary": {"model": "mock/small", "ms": 100, "cost_micro_inr": 2000, "tokens": 5},
        }  # fmt: skip
        copy = await add(
            pool, team.id, tags, kind="shadow", model="large", provider_ms=50 + i % 3,
            cost_micro_inr=1000, completion_tokens=7,
        )  # fmt: skip
        if i >= 10:
            verdict = {"verdict": "candidate" if i < 35 else "primary", "reason": "clearer"}
            tags = {"experiment": e["id"], "judges": copy, **verdict}
            await add(pool, team.id, tags, kind="shadow", cost_micro_inr=500)
    failed = {"experiment": e["id"], "shadow_of": "gone", "same": None, "primary": {"ms": 9}}
    await add(pool, team.id, failed, kind="shadow", status="error")
    await redis.hset(f"shadow:{e['id']}", "skipped", 3)

    report = (await api.get(f"{URL}/{e['id']}")).json()["report"]
    assert (report["copies"], report["answered"], report["errors"]) == (41, 40, 1)
    assert report["skipped"] == 3 and report["spend_inr"] == pytest.approx(0.055)
    assert report["same_answer_rate"] == 0.25 and report["schema_ok_rate"] == 0.5
    assert report["judge"] == {"wins": 25, "losses": 5, "ties": 10}
    assert report["primary"]["p50_ms"] == 100 and report["candidate"]["p50_ms"] == 51
    assert report["candidate"]["avg_cost_inr"] == pytest.approx(0.001)
    d = report["differences"]
    assert d["avg_latency_ms"]["clear"] and d["avg_latency_ms"]["high"] < 0
    assert d["judge_lead"]["diff"] == 0.5 and d["judge_lead"]["clear"]
    assert any(p["real_answer"] == "real 39" and p["reason"] == "clearer" for p in report["recent"])


async def test_shadow_spend_is_not_charged_to_the_team(pool, team, redis):
    from tomato.common.budget import read_usage

    await add(pool, team.id, {}, cost_micro_inr=100, total_tokens=10)
    await add(pool, team.id, {}, kind="shadow", cost_micro_inr=9000, total_tokens=900)
    usage = await read_usage(redis, pool, str(team.id), "month", None, None)
    assert usage["tokens"] == 10 and usage["requests"] == 1
