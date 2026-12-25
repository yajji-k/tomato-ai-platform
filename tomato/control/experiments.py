"""Shadow and A/B experiments, their reports, and the user feedback that A/B reports use."""

import math
from typing import Annotated, Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tomato.common.money import to_inr, to_micro

from .deps import require_admin, require_team
from .teams import publish_change

admin = APIRouter(
    prefix="/api/admin/experiments", tags=["experiments"], dependencies=[Depends(require_admin)]
)
apps = APIRouter(prefix="/api", tags=["experiments"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
POLICY_ROUTES = ("default", "cheapest", "fastest", "best")
MIN_SAMPLES = 30  # below this the normal approximation means little
RECENT = 50


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExperimentCreate(Strict):
    team_id: UUID
    name: Name
    kind: Literal["shadow", "ab"]
    candidate: Name
    percent: float = Field(10, gt=0, le=100)
    route: Name | None = None
    judge_model: Name | None = None
    budget_inr: float | None = Field(None, ge=0, le=1e9)


class ExperimentUpdate(Strict):
    percent: float | None = Field(None, gt=0, le=100)
    budget_inr: float | None = Field(None, ge=0, le=1e9)


class Feedback(Strict):
    trace_id: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    score: float = Field(ge=0, le=1)


SELECT = "SELECT e.*, t.name AS team FROM experiments e JOIN teams t ON t.id = e.team_id"


def shown(row: asyncpg.Record) -> dict:
    out = dict(row)
    out["percent"] = round(out["percent"], 4)
    out["budget_inr"] = to_inr(out.pop("budget_micro_inr"))
    out["status"] = "stopped" if out["stopped_at"] else "running"
    return out


async def _one(request: Request, experiment_id: UUID) -> asyncpg.Record:
    row = await request.app.state.pool.fetchrow(f"{SELECT} WHERE e.id = $1", experiment_id)
    if not row:
        raise HTTPException(404, "experiment not found")
    return row


@admin.get("")
async def list_experiments(request: Request, team_id: UUID | None = None):
    rows = await request.app.state.pool.fetch(
        f"{SELECT} WHERE $1::uuid IS NULL OR e.team_id = $1 "
        "ORDER BY e.stopped_at IS NOT NULL, e.created_at DESC LIMIT 500",
        team_id,
    )
    return {"experiments": [shown(r) for r in rows]}


@admin.post("", status_code=201)
async def create_experiment(body: ExperimentCreate, request: Request):
    pool, registry = request.app.state.pool, request.app.state.registry
    team = await pool.fetchrow(
        "SELECT ARRAY(SELECT name FROM routes WHERE team_id = t.id) AS routes FROM teams t "
        "WHERE id = $1",
        body.team_id,
    )
    if not team:
        raise HTTPException(404, "team not found")
    if body.route and body.route not in (*POLICY_ROUTES, *team["routes"]):
        raise HTTPException(422, f"this team has no route named {body.route}")

    def model_id(name: str) -> str:
        if not (model := registry.find(name)):
            raise HTTPException(422, f"unknown model: {name}")
        return model.id

    candidate = model_id(body.candidate)
    judge = model_id(body.judge_model) if body.judge_model else None
    if body.kind == "ab" and (judge or body.budget_inr is not None):
        raise HTTPException(422, "judge_model and budget_inr are for shadow experiments")
    if judge == candidate:
        raise HTTPException(422, "the candidate can't judge its own answers")
    budget = None
    if body.kind == "shadow":
        budget = to_micro(100 if body.budget_inr is None else body.budget_inr)
    try:
        experiment_id = await pool.fetchval(
            "INSERT INTO experiments (team_id, name, kind, route, candidate, percent, "
            "judge_model, budget_micro_inr) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
            body.team_id, body.name, body.kind, body.route, candidate, body.percent, judge, budget,
        )  # fmt: skip
    except asyncpg.UniqueViolationError:
        raise HTTPException(
            409, "an experiment of this kind is already running on this traffic; stop it first"
        ) from None
    await publish_change(request, body.team_id)
    return shown(await _one(request, experiment_id))


@admin.get("/{experiment_id}")
async def get_experiment(experiment_id: UUID, request: Request):
    row = await _one(request, experiment_id)
    report = _shadow_report if row["kind"] == "shadow" else _ab_report
    return {**shown(row), "report": await report(request, str(experiment_id))}


@admin.patch("/{experiment_id}")
async def update_experiment(experiment_id: UUID, body: ExperimentUpdate, request: Request):
    """Changes the share of traffic or the shadow budget, without a restart of the experiment."""
    row = await _one(request, experiment_id)
    if row["stopped_at"]:
        raise HTTPException(409, "this experiment has stopped")
    if body.budget_inr is not None and row["kind"] == "ab":
        raise HTTPException(422, "budget_inr is for shadow experiments")
    await request.app.state.pool.execute(
        "UPDATE experiments SET percent = coalesce($2, percent), "
        "budget_micro_inr = coalesce($3, budget_micro_inr) WHERE id = $1",
        experiment_id, body.percent, None if body.budget_inr is None else to_micro(body.budget_inr),
    )  # fmt: skip
    await publish_change(request, row["team_id"])
    return shown(await _one(request, experiment_id))


@admin.post("/{experiment_id}/stop")
async def stop_experiment(experiment_id: UUID, request: Request):
    """All traffic goes back to the usual routing at once. The report stays."""
    row = await _one(request, experiment_id)
    await request.app.state.pool.execute(
        "UPDATE experiments SET stopped_at = coalesce(stopped_at, now()) WHERE id = $1",
        experiment_id,
    )
    await publish_change(request, row["team_id"])
    return shown(await _one(request, experiment_id))


@admin.delete("/{experiment_id}", status_code=204)
async def delete_experiment(experiment_id: UUID, request: Request):
    row = await _one(request, experiment_id)
    await request.app.state.pool.execute("DELETE FROM experiments WHERE id = $1", experiment_id)
    await publish_change(request, row["team_id"])


@apps.post("/feedback", status_code=204)
async def send_feedback(
    body: Feedback, request: Request, team_id: Annotated[str, Depends(require_team)]
):
    """Scores one answer from 0 to 1. Sending again replaces the score. The trace may still be on
    its way to Postgres, so an unknown id is not an error."""
    await request.app.state.pool.execute(
        "INSERT INTO feedback (team_id, trace_id, score) VALUES ($1, $2, $3) "
        "ON CONFLICT (team_id, trace_id) DO UPDATE SET score = excluded.score, created_at = now()",
        team_id, body.trace_id, body.score,
    )  # fmt: skip


# --- reports ---

MINE = "tags ? 'experiment' AND tags->>'experiment' = $1"

# Blocked and rate-limited requests never reached a model, so they say nothing about an arm. An
# answer from the cache counts as a request, but its latency and cost say nothing either.
AB = f"""
WITH r AS (
  SELECT t.*, tags->>'arm' AS arm, cache = 'hit' AS cached, f.score
  FROM traces t LEFT JOIN feedback f ON f.team_id = t.team_id AND f.trace_id = t.trace_id
  WHERE {MINE} AND t.kind = 'request' AND t.status IN ('ok', 'error', 'cancelled')
)
SELECT arm, count(*) AS requests,
  count(*) FILTER (WHERE status = 'error') AS errors,
  count(*) FILTER (WHERE fallback) AS fallbacks,
  count(*) FILTER (WHERE cached) AS cache_hits,
  count(*) FILTER (WHERE schema_repaired) AS repairs,
  coalesce(sum(cost_micro_inr), 0)::bigint AS cost,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
    FILTER (WHERE status = 'ok' AND NOT cached) AS p50_ms,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
    FILTER (WHERE status = 'ok' AND NOT cached) AS p95_ms,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms)
    FILTER (WHERE status = 'ok' AND NOT cached) AS ttft_p50_ms,
  count(*) FILTER (WHERE status = 'ok' AND NOT cached) AS answered,
  avg(latency_ms::float8) FILTER (WHERE status = 'ok' AND NOT cached) AS latency_avg,
  var_samp(latency_ms::float8) FILTER (WHERE status = 'ok' AND NOT cached) AS latency_var,
  avg(cost_micro_inr::float8) FILTER (WHERE status = 'ok' AND NOT cached) AS cost_avg,
  var_samp(cost_micro_inr::float8) FILTER (WHERE status = 'ok' AND NOT cached) AS cost_var,
  count(score) AS scored, avg(score::float8) AS score_avg, var_samp(score::float8) AS score_var
FROM r GROUP BY arm
"""
AB_MODELS = f"""
SELECT tags->>'arm' AS arm, provider || '/' || model AS model, count(*) AS requests
FROM traces WHERE {MINE} AND kind = 'request' AND provider IS NOT NULL
GROUP BY 1, 2 ORDER BY 1, 3 DESC
"""

SHADOW = f"""
WITH copies AS (
  SELECT *, (tags#>>'{{primary,ms}}')::float8 AS real_ms,
    (tags#>>'{{primary,cost_micro_inr}}')::float8 AS real_cost,
    (tags#>>'{{primary,tokens}}')::float8 AS real_tokens
  FROM traces WHERE {MINE} AND kind = 'shadow' AND tags ? 'shadow_of'
), judged AS (
  SELECT DISTINCT ON (tags->>'judges') tags->>'judges' AS copy_id, tags->>'verdict' AS verdict,
    tags->>'reason' AS reason
  FROM traces WHERE {MINE} AND kind = 'shadow' AND tags ? 'verdict'
), pairs AS (
  -- Equal answers are a tie, and are never sent to the judge.
  SELECT c.*, CASE WHEN c.tags->>'same' = 'true' THEN 'tie' ELSE j.verdict END AS verdict, j.reason
  FROM copies c LEFT JOIN judged j ON j.copy_id = c.trace_id
)
"""
# Latency and cost are compared only over pairs where both models answered.
SHADOW_TOTALS = f"""{SHADOW}
SELECT count(*) AS copies, count(*) FILTER (WHERE status = 'ok') AS answered,
  count(*) FILTER (WHERE tags->>'same' = 'true') AS same,
  count(*) FILTER (WHERE tags->>'same' = 'false') AS different,
  count(*) FILTER (WHERE tags->>'schema_ok' = 'true') AS schema_ok,
  count(*) FILTER (WHERE tags ? 'schema_ok') AS schema_checked,
  count(*) FILTER (WHERE verdict = 'candidate') AS wins,
  count(*) FILTER (WHERE verdict = 'primary') AS losses,
  count(*) FILTER (WHERE verdict = 'tie') AS ties,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY real_ms) FILTER (WHERE status = 'ok') AS real_p50,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY real_ms) FILTER (WHERE status = 'ok') AS real_p95,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY provider_ms) FILTER (WHERE status = 'ok') AS p50,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY provider_ms) FILTER (WHERE status = 'ok') AS p95,
  avg(real_ms) FILTER (WHERE status = 'ok') AS real_ms_avg,
  avg(real_cost) FILTER (WHERE status = 'ok') AS real_cost_avg,
  avg(real_tokens) FILTER (WHERE status = 'ok') AS real_tokens_avg,
  avg(completion_tokens::float8) FILTER (WHERE status = 'ok') AS tokens_avg,
  avg(provider_ms - real_ms) FILTER (WHERE status = 'ok') AS ms_diff,
  var_samp(provider_ms - real_ms) FILTER (WHERE status = 'ok') AS ms_var,
  avg(cost_micro_inr - real_cost) FILTER (WHERE status = 'ok') AS cost_diff,
  var_samp(cost_micro_inr - real_cost) FILTER (WHERE status = 'ok') AS cost_var
FROM pairs
"""
SHADOW_RECENT = f"""{SHADOW}
SELECT p.trace_id, p.ts, p.tags->>'shadow_of' AS real_trace_id, p.status, p.error_code,
  p.tags#>>'{{primary,model}}' AS real_model, p.real_ms, p.provider_ms AS ms,
  p.real_cost::bigint AS real_cost, p.cost_micro_inr AS cost,
  (p.tags->>'same')::boolean AS same, p.verdict, p.reason, p.request_preview,
  real.response_preview AS real_answer, p.response_preview AS answer
FROM pairs p LEFT JOIN traces real ON real.trace_id = p.tags->>'shadow_of'
ORDER BY p.ts DESC LIMIT {RECENT}
"""
SHADOW_MODELS = f"""{SHADOW}
SELECT tags#>>'{{primary,model}}' AS model, count(*) AS requests FROM pairs
GROUP BY 1 ORDER BY 2 DESC
"""
SHADOW_SPEND = f"""
SELECT coalesce(sum(cost_micro_inr), 0)::bigint FROM traces WHERE {MINE} AND kind = 'shadow'
"""


def difference(diff: float | None, variance: float | None, n: int) -> dict:
    """Candidate minus control with its 95% interval. `variance` is that of the difference.

    It is clear only when the interval leaves zero out. Without enough samples there is no interval.
    """
    if diff is None or variance is None or n < MIN_SAMPLES:
        return {"diff": diff, "low": None, "high": None, "clear": False}
    margin = 1.96 * math.sqrt(variance)
    low, high = diff - margin, diff + margin
    return {"diff": diff, "low": low, "high": high, "clear": low > 0 or high < 0}


def _in_inr(d: dict) -> dict:
    return {k: v / 1e6 if k != "clear" and v is not None else v for k, v in d.items()}


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _means(a: dict, b: dict, what: str, count: str) -> dict:
    """Difference between the arms' averages, b minus a."""
    x, y = a[f"{what}_avg"], b[f"{what}_avg"]
    if x is None or y is None:
        return difference(None, None, 0)
    n = min(a[count], b[count])
    spread = [a[f"{what}_var"], b[f"{what}_var"]]
    variance = None if None in spread else spread[0] / a[count] + spread[1] / b[count]
    return difference(y - x, variance, n)


def _error_rates(a: dict, b: dict) -> dict:
    """Agresti-Caffo: adds one success and one failure to each arm, so that zero errors in a small
    sample is not taken as certainty."""
    if not a["requests"] or not b["requests"]:
        return difference(None, None, 0)
    raw = b["errors"] / b["requests"] - a["errors"] / a["requests"]
    rates = [(x["errors"] + 1) / (x["requests"] + 2) for x in (a, b)]
    variance = sum(p * (1 - p) / (x["requests"] + 2) for p, x in zip(rates, (a, b), strict=True))
    centred = difference(rates[1] - rates[0], variance, min(a["requests"], b["requests"]))
    return {**centred, "diff": raw}


async def _ab_report(request: Request, experiment_id: str) -> dict[str, Any]:
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        rows = {r["arm"]: dict(r) for r in await conn.fetch(AB, experiment_id)}
        models = await conn.fetch(AB_MODELS, experiment_id)
    empty = {"requests": 0, "errors": 0, "answered": 0, "scored": 0}
    empty |= {f"{m}_{s}": None for m in ("latency", "cost", "score") for s in ("avg", "var")}
    a, b = ({**empty, **rows.get(arm, {})} for arm in ("control", "candidate"))
    arms = []
    for name, x in (("control", a), ("candidate", b)):
        n = x["requests"]
        arms.append(
            {
                "arm": name,
                "requests": n,
                "errors": x["errors"],
                "error_rate": _rate(x["errors"], n),
                "fallback_rate": _rate(x.get("fallbacks", 0), n),
                "cache_hits": x.get("cache_hits", 0),
                "schema_repairs": x.get("repairs", 0),
                "answered": x["answered"],
                "p50_ms": x.get("p50_ms"),
                "p95_ms": x.get("p95_ms"),
                "ttft_p50_ms": x.get("ttft_p50_ms"),
                "avg_latency_ms": x["latency_avg"],
                "avg_cost_inr": None if x["cost_avg"] is None else x["cost_avg"] / 1e6,
                "spend_inr": to_inr(x.get("cost", 0)),
                "feedback_count": x["scored"],
                "feedback_score": x["score_avg"],
                "models": [
                    {"model": m["model"], "requests": m["requests"]}
                    for m in models
                    if m["arm"] == name
                ],
            }
        )
    return {
        "arms": arms,
        "min_samples": MIN_SAMPLES,
        "differences": {
            "error_rate": _error_rates(a, b),
            "avg_latency_ms": _means(a, b, "latency", "answered"),
            "avg_cost_inr": _in_inr(_means(a, b, "cost", "answered")),
            "feedback_score": _means(a, b, "score", "scored"),
        },
    }


async def _shadow_report(request: Request, experiment_id: str) -> dict[str, Any]:
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        t = await conn.fetchrow(SHADOW_TOTALS, experiment_id)
        recent = await conn.fetch(SHADOW_RECENT, experiment_id)
        models = await conn.fetch(SHADOW_MODELS, experiment_id)
        spent = await conn.fetchval(SHADOW_SPEND, experiment_id)
    skipped = await request.app.state.redis.hget(f"shadow:{experiment_id}", "skipped")
    n = t["answered"]
    judged = t["wins"] + t["losses"] + t["ties"]
    # Each pair scores +1, 0 or -1 for the candidate.
    lead = (t["wins"] - t["losses"]) / judged if judged else None
    lead_var = ((t["wins"] + t["losses"]) / judged - lead**2) / judged if judged else None

    def paired(what: str) -> dict:
        variance = t[f"{what}_var"]
        return difference(t[f"{what}_diff"], None if variance is None else variance / n, n)

    real_cost, cost_diff = t["real_cost_avg"], t["cost_diff"]
    return {
        "copies": t["copies"],
        "answered": n,
        "errors": t["copies"] - n,
        "error_rate": _rate(t["copies"] - n, t["copies"]),
        "skipped": int(skipped or 0),
        "spend_inr": to_inr(spent),
        "min_samples": MIN_SAMPLES,
        "primary_models": [dict(m) for m in models],
        "primary": {
            "p50_ms": t["real_p50"],
            "p95_ms": t["real_p95"],
            "avg_latency_ms": t["real_ms_avg"],
            "avg_cost_inr": None if real_cost is None else real_cost / 1e6,
            "avg_output_tokens": t["real_tokens_avg"],
        },
        "candidate": {
            "p50_ms": t["p50"],
            "p95_ms": t["p95"],
            "avg_latency_ms": None if n == 0 else t["real_ms_avg"] + t["ms_diff"],
            "avg_cost_inr": None if n == 0 else (real_cost + cost_diff) / 1e6,
            "avg_output_tokens": t["tokens_avg"],
        },
        "same_answer_rate": _rate(t["same"], t["same"] + t["different"]),
        "schema_ok_rate": _rate(t["schema_ok"], t["schema_checked"]),
        "judge": {"wins": t["wins"], "losses": t["losses"], "ties": t["ties"]},
        "differences": {
            "avg_latency_ms": paired("ms"),
            "avg_cost_inr": _in_inr(paired("cost")),
            "judge_lead": difference(lead, lead_var, judged),
        },
        "recent": [
            {
                **{k: v for k, v in dict(r).items() if k not in ("real_cost", "cost")},
                "real_cost_inr": to_inr(r["real_cost"]),
                "cost_inr": to_inr(r["cost"]),
            }
            for r in recent
        ],
    }


router = APIRouter()
router.include_router(admin)
router.include_router(apps)
