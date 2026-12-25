"""Eval datasets and runs. This file only queues runs; tomato.worker.evals does the work."""

from typing import Annotated, Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from tomato.common.money import to_inr
from tomato.common.scoring import validate_expected
from tomato.worker.evals import POLICY_MODELS

from .deps import require_admin
from .prompts import Name

router = APIRouter(prefix="/api/admin/evals", tags=["evals"], dependencies=[Depends(require_admin)])
MAX_CALLS = 2000


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = ""
    variables: dict[str, Any] = {}
    expected: dict[str, Any]

    @field_validator("expected")
    @classmethod
    def _checks(cls, expected: dict) -> dict:
        validate_expected(expected)
        return expected


class DatasetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Name
    description: str = ""
    cases: list[Case] = Field(min_length=1, max_length=1000)


class CasesIn(BaseModel):
    cases: list[Case] = Field(min_length=1, max_length=1000)


ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: str
    prompt: str
    versions: list[int] = Field(min_length=1, max_length=5)
    models: list[ModelName] = Field(min_length=1, max_length=5)


async def _dataset_id(db: asyncpg.Pool | asyncpg.Connection, name: str) -> UUID:
    dataset_id = await db.fetchval("SELECT id FROM eval_datasets WHERE name = $1", name)
    if dataset_id is None:
        raise HTTPException(404, f"no dataset named {name!r}")
    return dataset_id


async def add_cases(conn: asyncpg.Connection, dataset_id: UUID, cases: list[Case]) -> None:
    """Call inside a transaction."""
    await conn.execute("SELECT 1 FROM eval_datasets WHERE id = $1 FOR UPDATE", dataset_id)
    start = await conn.fetchval(
        "SELECT coalesce(max(position), 0) FROM eval_cases WHERE dataset_id = $1", dataset_id
    )
    await conn.executemany(
        """INSERT INTO eval_cases (dataset_id, position, name, variables, expected)
           VALUES ($1, $2, $3, $4, $5)""",
        [
            (dataset_id, start + i, c.name, c.variables, c.expected)
            for i, c in enumerate(cases, start=1)
        ],
    )


async def create_dataset(conn: asyncpg.Connection, body: DatasetIn) -> UUID:
    dataset_id = await conn.fetchval(
        "INSERT INTO eval_datasets (name, description) VALUES ($1, $2) RETURNING id",
        body.name,
        body.description,
    )
    await add_cases(conn, dataset_id, body.cases)
    return dataset_id


@router.get("/datasets")
async def list_datasets(request: Request) -> dict:
    rows = await request.app.state.pool.fetch(
        """SELECT d.name, d.description, d.created_at, count(c.id) AS cases
           FROM eval_datasets d LEFT JOIN eval_cases c ON c.dataset_id = d.id
           GROUP BY d.id ORDER BY d.name"""
    )
    return {"datasets": [dict(r) for r in rows]}


@router.post("/datasets", status_code=201)
async def post_dataset(request: Request, body: DatasetIn) -> dict:
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        try:
            await create_dataset(conn, body)
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, f"a dataset named {body.name!r} exists") from None
    return {"name": body.name, "cases": len(body.cases)}


@router.get("/datasets/{name}")
async def get_dataset(request: Request, name: str) -> dict:
    pool = request.app.state.pool
    dataset_id = await _dataset_id(pool, name)
    cases = await pool.fetch(
        """SELECT id, position, name, variables, expected FROM eval_cases
           WHERE dataset_id = $1 ORDER BY position""",
        dataset_id,
    )
    return {"name": name, "cases": [dict(c) for c in cases]}


@router.post("/datasets/{name}/cases", status_code=201)
async def post_cases(request: Request, name: str, body: CasesIn) -> dict:
    """Cases can be added but not edited, so the results of past runs keep their meaning."""
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        await add_cases(conn, await _dataset_id(conn, name), body.cases)
    return {"name": name, "added": len(body.cases)}


@router.delete("/datasets/{name}", status_code=204)
async def delete_dataset(request: Request, name: str) -> None:
    pool = request.app.state.pool
    await pool.execute("DELETE FROM eval_datasets WHERE id = $1", await _dataset_id(pool, name))


@router.post("/runs", status_code=201)
async def post_run(request: Request, body: RunIn) -> dict:
    pool = request.app.state.pool
    dataset_id = await _dataset_id(pool, body.dataset)
    prompt_id = await pool.fetchval("SELECT id FROM prompts WHERE name = $1", body.prompt)
    if prompt_id is None:
        raise HTTPException(404, f"no prompt named {body.prompt!r}")
    registry = request.app.state.registry
    models = []
    for name in dict.fromkeys(body.models):
        found = registry.find(name)
        if not found and name not in POLICY_MODELS:
            raise HTTPException(422, f"unknown model {name!r}")
        models.append(found.id if found else name)
    models = list(dict.fromkeys(models))
    versions = sorted(set(body.versions))
    known = {
        r["version"]: set(r["variables"])
        for r in await pool.fetch(
            "SELECT version, variables FROM prompt_versions WHERE prompt_id = $1", prompt_id
        )
    }
    if unknown := [v for v in versions if v not in known]:
        raise HTTPException(404, f"{body.prompt!r} has no version {unknown[0]}")
    cases = await pool.fetch(
        "SELECT position, variables FROM eval_cases WHERE dataset_id = $1", dataset_id
    )
    needed = set().union(*(known[v] for v in versions))
    for case in cases:
        if missing := needed - set(case["variables"]):
            raise HTTPException(
                422, f"case {case['position']} has no value for {', '.join(sorted(missing))}"
            )
    total = len(cases) * len(versions) * len(models)
    if total > MAX_CALLS:
        raise HTTPException(422, f"this run needs {total} calls; the limit is {MAX_CALLS}")
    run_id = await pool.fetchval(
        """INSERT INTO eval_runs (dataset_id, prompt_id, versions, models, total)
           VALUES ($1, $2, $3, $4, $5) RETURNING id""",
        dataset_id,
        prompt_id,
        versions,
        models,
        total,
    )
    return {"id": run_id, "status": "queued", "total": total}


_RUNS = """
SELECT r.id, r.status, r.versions, r.models, r.total, r.error, r.created_at, r.started_at,
       r.finished_at, d.name AS dataset, p.name AS prompt,
       (SELECT count(*) FROM eval_results WHERE run_id = r.id) AS completed
FROM eval_runs r JOIN eval_datasets d ON d.id = r.dataset_id JOIN prompts p ON p.id = r.prompt_id
"""


@router.get("/runs")
async def list_runs(request: Request, limit: int = 50) -> dict:
    rows = await request.app.state.pool.fetch(
        _RUNS + "ORDER BY r.created_at DESC LIMIT $1", max(1, min(limit, 200))
    )
    return {"runs": [dict(r) for r in rows]}


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: UUID) -> dict:
    """The comparison. Accuracy is over answered cases; calls that got no answer are in `errors`."""
    pool = request.app.state.pool
    run = await pool.fetchrow(_RUNS + "WHERE r.id = $1", run_id)
    if run is None:
        raise HTTPException(404, "no such run")
    summary = await pool.fetch(
        """SELECT prompt_version, model, count(*) AS cases,
                  count(*) FILTER (WHERE error IS NULL) AS answered,
                  count(*) FILTER (WHERE error IS NOT NULL) AS errors,
                  count(*) FILTER (WHERE passed) AS passed,
                  avg(passed::int) FILTER (WHERE error IS NULL)::float AS accuracy,
                  avg(score) FILTER (WHERE error IS NULL) AS avg_score,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
                    FILTER (WHERE error IS NULL) AS p50_ms,
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
                    FILTER (WHERE error IS NULL) AS p95_ms,
                  sum(cost_micro_inr)::bigint AS cost,
                  (avg(cost_micro_inr) FILTER (WHERE error IS NULL))::float AS avg_cost,
                  sum(prompt_tokens + completion_tokens) AS tokens
           FROM eval_results WHERE run_id = $1
           GROUP BY prompt_version, model ORDER BY model, prompt_version""",
        run_id,
    )
    results = await pool.fetch(
        """SELECT c.position, c.name, c.variables, c.expected, r.prompt_version, r.model,
                  r.served_model, r.passed, r.score, r.checks, r.output, r.error, r.latency_ms,
                  r.cost_micro_inr, r.trace_id
           FROM eval_results r JOIN eval_cases c ON c.id = r.case_id
           WHERE r.run_id = $1 ORDER BY c.position, r.model, r.prompt_version""",
        run_id,
    )

    def shown(row: asyncpg.Record) -> dict:
        out = dict(row)
        out["cost_inr"] = to_inr(out.pop("cost"))
        out["avg_cost_inr"] = to_inr(out.pop("avg_cost"))
        return out

    return {
        **run,
        "summary": [shown(r) for r in summary],
        "results": [
            {k: v for k, v in r.items() if k != "cost_micro_inr"}
            | {"cost_inr": to_inr(r["cost_micro_inr"])}
            for r in results
        ],
    }


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: UUID) -> dict:
    cancelled = await request.app.state.pool.fetchval(
        """UPDATE eval_runs SET status = 'cancelled', finished_at = now()
           WHERE id = $1 AND status IN ('queued', 'running') RETURNING true""",
        run_id,
    )
    if not cancelled:
        raise HTTPException(409, "the run does not exist or has already finished")
    return {"id": run_id, "status": "cancelled"}
