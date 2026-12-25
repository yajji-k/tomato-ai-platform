import asyncio
import json
from datetime import UTC, datetime

import aiohttp
import pytest
from aiohttp import web

from tomato.worker import evals


class FakeGateway:
    """Answers with the case's own text on v2 and nonsense on v1. Writes traces like the worker."""

    def __init__(self, pool):
        self.pool, self.calls, self.plan, self.gate = pool, [], [], None

    async def handle(self, request):
        body = await request.json()
        n = len(self.calls)
        self.calls.append((dict(request.headers), body))
        if self.gate:
            await self.gate.wait()
        step = self.plan.pop(0) if self.plan else {}
        if status := step.get("status"):
            return web.json_response({"error": {}}, status=status, headers=step.get("headers", {}))
        provider, _, model = body["model"].partition("/")
        await self.pool.execute(
            """INSERT INTO traces (trace_id, ts, team_id, route, requested_model, status,
                 http_status, latency_ms, cost_micro_inr, kind)
               VALUES ($1, $2, gen_random_uuid(), 'x', 'x', 'ok', 200, 5, 2000000, 'eval')""",
            f"t{n}", datetime.now(UTC),
        )  # fmt: skip
        good = body["messages"][0]["content"].removeprefix("Echo: ")
        text = good if request.headers["X-Tomato-Prompt"].endswith("@2") else "no idea"
        return web.json_response(
            {
                "choices": [{"message": {"content": text}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            },
            headers={
                "X-Tomato-Trace-Id": f"t{n}",
                "X-Tomato-Provider": provider,
                "X-Tomato-Model": step.get("model", model),
            },
        )


@pytest.fixture
async def gateway(pool, monkeypatch):
    fake = FakeGateway(pool)
    app = web.Application()
    app.router.add_post("/v1/chat/completions", fake.handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)  # some tests leave a call hanging
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    real_sleep = asyncio.sleep
    monkeypatch.setattr(evals.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))
    yield fake
    await runner.cleanup()


async def queue(api, models=("mock/small", "large"), cases=("red", "blue")):
    prompt = {"messages": [{"role": "user", "content": "Say {{word}}"}]}
    await api.post("/api/admin/prompts", json={"name": "echo", **prompt})
    prompt["messages"][0]["content"] = "Echo: {{word}}"
    await api.post("/api/admin/prompts/echo/versions", json=prompt)
    body = {
        "name": "words",
        "cases": [{"variables": {"word": w}, "expected": {"equals": w}} for w in cases],
    }
    await api.post("/api/admin/evals/datasets", json=body)
    run = {"dataset": "words", "prompt": "echo", "versions": [1, 2], "models": list(models)}
    r = await api.post("/api/admin/evals/runs", json=run)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def work(pool, gateway, stop=None):
    run = await evals.claim(pool)
    async with aiohttp.ClientSession(gateway.url) as http:
        await evals.process(pool, http, "key", run, stop or asyncio.Event())


async def test_compares_versions_and_models(api, pool, gateway):
    run_id = await queue(api)
    await work(pool, gateway)
    run = (await api.get(f"/api/admin/evals/runs/{run_id}")).json()
    assert (run["status"], run["completed"], run["total"]) == ("done", 8, 8)
    got = {(s["prompt_version"], s["model"]): s for s in run["summary"]}
    assert set(got) == {(v, m) for v in (1, 2) for m in ("mock/small", "mock/large")}
    assert got[2, "mock/small"]["accuracy"] == 1 and got[1, "mock/large"]["accuracy"] == 0
    assert got[1, "mock/small"]["avg_cost_inr"] == 2 and got[1, "mock/small"]["cost_inr"] == 4
    headers, _ = gateway.calls[0]
    assert headers["X-Tomato-Kind"] == "eval" and headers["X-Tomato-Cache"] == "bypass"


async def test_retries_then_reports_a_model_that_never_answered(api, pool, gateway):
    run_id = await queue(api, models=["mock/small"], cases=["red"])
    limited = {"status": 429, "headers": {"Retry-After": "1"}}
    gateway.plan = [limited, {}] + [{"model": "other"}] * evals.ATTEMPTS
    await work(pool, gateway)
    run = (await api.get(f"/api/admin/evals/runs/{run_id}")).json()
    first, second = run["summary"]
    assert (first["errors"], first["accuracy"]) == (0, 0)
    assert (second["errors"], second["accuracy"]) == (1, None)
    assert "answered by mock/other" in run["results"][1]["error"]


async def test_stop_hands_over_and_resume_skips_finished_work(api, pool, gateway):
    run_id = await queue(api, models=["mock/small"])
    await pool.execute(
        """INSERT INTO eval_results (run_id, case_id, prompt_version, model, passed, score)
           SELECT $1, id, 1, 'mock/small', true, 1 FROM eval_cases""",
        run_id,
    )
    gateway.gate = asyncio.Event()
    stop = asyncio.Event()
    task = asyncio.create_task(work(pool, gateway, stop))
    while not gateway.calls:
        await asyncio.sleep(0)
    stop.set()
    await task
    assert await pool.fetchval("SELECT status FROM eval_runs") == "queued"
    gateway.gate.set()
    before = len(gateway.calls)
    await work(pool, gateway)
    assert len(gateway.calls) - before == 2
    assert await pool.fetchval("SELECT status FROM eval_runs") == "done"


async def test_cancel_stops_the_run(api, pool, gateway):
    run_id = await queue(api)
    gateway.gate = asyncio.Event()
    task = asyncio.create_task(work(pool, gateway))
    while not gateway.calls:
        await asyncio.sleep(0)
    assert (await api.post(f"/api/admin/evals/runs/{run_id}/cancel")).status_code == 200
    async with asyncio.timeout(5):
        await task
    assert await pool.fetchval("SELECT status FROM eval_runs") == "cancelled"
    assert (await api.post(f"/api/admin/evals/runs/{run_id}/cancel")).status_code == 409


async def test_claims_only_stale_running_runs(api, pool):
    await queue(api)
    assert await evals.claim(pool)
    assert await evals.claim(pool) is None
    await pool.execute("UPDATE eval_runs SET heartbeat_at = now() - interval '1 minute'")
    assert await evals.claim(pool)


async def test_bad_runs_are_refused(api, pool):
    await queue(api)
    good = {"dataset": "words", "prompt": "echo", "versions": [1], "models": ["auto"]}
    url = "/api/admin/evals/runs"
    assert (await api.post(url, json=good)).status_code == 201
    assert (await api.post(url, json={**good, "versions": [7]})).status_code == 404
    assert (await api.post(url, json={**good, "models": ["nope"]})).status_code == 422
    await api.post("/api/admin/evals/datasets/words/cases",
                   json={"cases": [{"variables": {}, "expected": {"equals": "x"}}]})  # fmt: skip
    assert "word" in (await api.post(url, json=good)).json()["detail"]


async def test_runner_makes_its_own_key_and_revokes_it(pool, monkeypatch):
    stop = asyncio.Event()
    task = asyncio.create_task(evals.run(pool, stop))
    while not await pool.fetchval("SELECT count(*) FROM api_keys"):
        await asyncio.sleep(0.01)
    stop.set()
    await task
    assert await pool.fetchval("SELECT revoked_at IS NOT NULL FROM api_keys")
    assert json.dumps(await pool.fetchval("SELECT name FROM teams")) == '"platform-evals"'
