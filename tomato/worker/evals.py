"""Runs queued evals through the gateway: python -m tomato.worker.evals

A run is the grid of cases x prompt versions x models. Runs are claimed with a row lock and kept
alive by a heartbeat. If a runner dies, another one claims the run and does only what is missing.
"""

import asyncio
import json
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

import aiohttp
import asyncpg

from tomato.common.db import create_pool
from tomato.common.keys import new_key
from tomato.common.prompts import MissingVariables, render
from tomato.common.scoring import score
from tomato.common.settings import get_settings

from .traces import stop_on_signal

log = logging.getLogger("tomato.evals")

TEAM = "platform-evals"
POLICY_MODELS = {"auto", "cheapest", "fastest", "best"}
POLL_S = 2
HEARTBEAT_S = 5
STALE_S = 30
ATTEMPTS = 4
TRACE_WAIT_S = 15


@dataclass(frozen=True)
class Job:
    case_id: UUID
    variables: dict
    expected: dict
    version: int
    model: str
    messages: list
    params: dict


async def create_eval_key(pool: asyncpg.Pool) -> tuple[UUID, str]:
    """The runner is a normal gateway client, with its own team so its spend is visible.

    Only the hash of a key is stored, so each process makes its own and revokes it when it stops.
    """
    team_id = await pool.fetchval(
        """INSERT INTO teams (name, policy, default_rpm, cache_enabled)
           VALUES ($1, 'best', 100000, false)
           ON CONFLICT (name) DO UPDATE SET updated_at = now() RETURNING id""",
        TEAM,
    )
    key, key_hash, prefix = new_key()
    key_id = await pool.fetchval(
        """INSERT INTO api_keys (team_id, name, key_hash, prefix)
           VALUES ($1, 'eval runner', $2, $3) RETURNING id""",
        team_id,
        key_hash,
        prefix,
    )
    return key_id, key


async def claim(pool: asyncpg.Pool) -> asyncpg.Record | None:
    return await pool.fetchrow(
        """UPDATE eval_runs SET status = 'running', heartbeat_at = now(),
                  started_at = coalesce(started_at, now())
           WHERE id = (
             SELECT id FROM eval_runs
             WHERE status = 'queued' OR (status = 'running'
                   AND heartbeat_at < now() - make_interval(secs => $1))
             ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
           RETURNING *""",
        STALE_S,
    )


async def load_jobs(pool: asyncpg.Pool, run: asyncpg.Record) -> list[Job]:
    cases = await pool.fetch(
        "SELECT id, variables, expected FROM eval_cases WHERE dataset_id = $1 ORDER BY position",
        run["dataset_id"],
    )
    versions = await pool.fetch(
        """SELECT version, messages, params FROM prompt_versions
           WHERE prompt_id = $1 AND version = ANY($2) ORDER BY version""",
        run["prompt_id"],
        run["versions"],
    )
    done = {
        (r["case_id"], r["prompt_version"], r["model"])
        for r in await pool.fetch(
            "SELECT case_id, prompt_version, model FROM eval_results WHERE run_id = $1", run["id"]
        )
    }
    total = len(cases) * len(versions) * len(run["models"])
    await pool.execute("UPDATE eval_runs SET total = $2 WHERE id = $1", run["id"], total)
    # All of one model first: a local server then loads each model once.
    return [
        Job(c["id"], c["variables"], c["expected"], v["version"], m, v["messages"], v["params"])
        for m in run["models"]
        for c in cases
        for v in versions
        if (c["id"], v["version"], m) not in done
    ]


def is_requested_model(requested: str, provider: str, model: str) -> bool:
    return requested in POLICY_MODELS or requested in (model, f"{provider}/{model}")


async def call(
    http: aiohttp.ClientSession, key: str, prompt_name: str, job: Job
) -> dict[str, object]:
    """One gateway call. The result is a row for eval_results, holding either output or error."""
    try:
        messages = render(job.messages, job.variables)
    except MissingVariables as exc:
        return {"error": str(exc)}
    body = {**job.params, "model": job.model, "messages": messages}
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Tomato-Kind": "eval",
        "X-Tomato-Cache": "bypass",  # a cached answer would hide the model being measured
        "X-Tomato-Prompt": f"{prompt_name}@{job.version}",
    }
    row: dict[str, object] = {}
    for attempt in range(ATTEMPTS):
        if attempt:
            await asyncio.sleep(row.pop("_wait", None) or 2**attempt)
        started = time.perf_counter()
        try:
            async with http.post("/v1/chat/completions", json=body, headers=headers) as reply:
                text = await reply.text()
                served = [reply.headers.get(f"X-Tomato-{h}", "") for h in ("Provider", "Model")]
                row = {
                    "latency_ms": (time.perf_counter() - started) * 1000,
                    "trace_id": reply.headers.get("X-Tomato-Trace-Id"),
                }
                if reply.status != 200:
                    row["error"] = f"HTTP {reply.status}: {text[:300]}"
                    if reply.status != 429 and reply.status < 500:
                        return row
                    retry_after = reply.headers.get("Retry-After", "")
                    row["_wait"] = min(int(retry_after), 60) if retry_after.isdigit() else None
                    continue
            data = json.loads(text)
            message = data["choices"][0]["message"]
            usage = data.get("usage") or {}
        except (aiohttp.ClientError, TimeoutError) as exc:
            row = {"error": f"gateway unreachable: {type(exc).__name__} {exc}".strip()}
            continue
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            return {**row, "error": f"unreadable answer: {exc!r}"}
        row["served_model"] = "/".join(served)
        row["prompt_tokens"] = usage.get("prompt_tokens") or 0
        row["completion_tokens"] = usage.get("completion_tokens") or 0
        if not is_requested_model(job.model, *served):
            # The gateway fell back. Scoring this answer would credit the wrong model.
            row["error"] = f"answered by {row['served_model']}, not {job.model}"
            continue
        output = message.get("content") or ""
        if not output and message.get("tool_calls"):
            output = json.dumps([c["function"] for c in message["tool_calls"]])
        return {**row, "output": output}
    row.pop("_wait", None)
    return row


async def save(pool: asyncpg.Pool, run_id: UUID, job: Job, row: dict) -> None:
    value, passed, checks = 0.0, False, []
    if "output" in row:
        value, passed, checks = score(row["output"], job.expected)
    await pool.execute(
        """INSERT INTO eval_results (run_id, case_id, prompt_version, model, served_model, passed,
             score, checks, output, error, latency_ms, prompt_tokens, completion_tokens, trace_id)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14) ON CONFLICT DO NOTHING""",
        run_id,
        job.case_id,
        job.version,
        job.model,
        row.get("served_model"),
        passed,
        value,
        checks,
        row.get("output", "").replace("\x00", "") or None,
        row.get("error"),
        row.get("latency_ms"),
        row.get("prompt_tokens", 0),
        row.get("completion_tokens", 0),
        row.get("trace_id"),
    )


async def fill_costs(pool: asyncpg.Pool, run_id: UUID) -> None:
    """Costs come from the traces, which arrive a moment after each answer."""
    deadline = time.monotonic() + TRACE_WAIT_S
    while True:
        await pool.execute(
            """UPDATE eval_results r SET cost_micro_inr = t.cost_micro_inr FROM traces t
               WHERE r.run_id = $1 AND r.cost_micro_inr IS NULL AND t.trace_id = r.trace_id""",
            run_id,
        )
        waiting = await pool.fetchval(
            """SELECT count(*) FROM eval_results
               WHERE run_id = $1 AND cost_micro_inr IS NULL AND trace_id IS NOT NULL""",
            run_id,
        )
        if not waiting or time.monotonic() > deadline:
            return
        await asyncio.sleep(0.5)


async def execute(
    pool: asyncpg.Pool, http: aiohttp.ClientSession, key: str, run: asyncpg.Record
) -> None:
    name = await pool.fetchval("SELECT name FROM prompts WHERE id = $1", run["prompt_id"])
    lanes: dict[str, list[Job]] = defaultdict(list)
    for job in await load_jobs(pool, run):
        lanes[job.model.split("/")[0] if "/" in job.model else ""].append(job)

    async def worker(jobs: list[Job]) -> None:
        while jobs:
            job = jobs.pop(0)
            await save(pool, run["id"], job, await call(http, key, name, job))

    async with asyncio.TaskGroup() as group:
        for jobs in lanes.values():
            for _ in range(max(1, get_settings().eval_concurrency)):
                group.create_task(worker(jobs))
    await fill_costs(pool, run["id"])


async def _heartbeat(pool: asyncpg.Pool, run_id: UUID) -> None:
    """Returns when the run is no longer ours to do, which is how a cancel arrives."""
    while await pool.fetchval(  # noqa: ASYNC110
        """UPDATE eval_runs SET heartbeat_at = now()
           WHERE id = $1 AND status = 'running' RETURNING true""",
        run_id,
    ):
        await asyncio.sleep(HEARTBEAT_S)


async def process(
    pool: asyncpg.Pool,
    http: aiohttp.ClientSession,
    key: str,
    run: asyncpg.Record,
    stop: asyncio.Event,
) -> None:
    work = asyncio.create_task(execute(pool, http, key, run))
    beat = asyncio.create_task(_heartbeat(pool, run["id"]))
    stopping = asyncio.create_task(stop.wait())
    tasks = (work, beat, stopping)
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        status, error = "done", None
        if work.done():
            if exc := work.exception():
                log.error("eval run %s failed", run["id"], exc_info=exc)
                cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
                status, error = "failed", f"{type(cause).__name__}: {cause}"
        elif stopping.done():
            status = "queued"  # hand the rest to the next runner
        elif beat.exception():
            return  # lost the database; the stale heartbeat lets a runner pick the run up again
        else:
            return  # cancelled
        await pool.execute(
            """UPDATE eval_runs SET status = $2, error = $3,
                      finished_at = CASE WHEN $2 = 'queued' THEN NULL ELSE now() END
               WHERE id = $1 AND status = 'running'""",
            run["id"],
            status,
            error,
        )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run(pool: asyncpg.Pool, stop: asyncio.Event, gateway_url: str | None = None) -> None:
    gateway_url = gateway_url or get_settings().gateway_url
    key_id, key = await create_eval_key(pool)
    timeout = aiohttp.ClientTimeout(total=get_settings().request_deadline_s + 20)
    try:
        async with aiohttp.ClientSession(gateway_url, timeout=timeout) as http:
            while not stop.is_set():
                try:
                    claimed = await claim(pool)
                    if claimed:
                        log.info("eval run %s started", claimed["id"])
                        await process(pool, http, key, claimed, stop)
                        continue
                except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
                    log.exception("eval runner could not reach Postgres, retrying")
                try:
                    await asyncio.wait_for(stop.wait(), POLL_S)
                except TimeoutError:
                    pass
    finally:
        await pool.execute("UPDATE api_keys SET revoked_at = now() WHERE id = $1", key_id)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    stop = stop_on_signal()
    pool = await create_pool(max_size=5)
    try:
        await run(pool, stop)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
