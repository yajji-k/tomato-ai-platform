"""Dashboard numbers, computed from the traces table.

Error rate, latency and cache hit rate cover real traffic (kind = 'request'). Spend covers every
kind, because evals, shadow calls and guardrail checks also cost money. Latency covers successful
requests only: a blocked or rate-limited request ends in a few milliseconds and would flatter it.
"""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from tomato.common.money import to_inr

from .deps import require_admin

router = APIRouter(
    prefix="/api/admin/metrics", tags=["metrics"], dependencies=[Depends(require_admin)]
)

RANGES = {  # range: (length, bucket)
    "1h": (timedelta(hours=1), timedelta(minutes=2)),
    "24h": (timedelta(hours=24), timedelta(minutes=30)),
    "7d": (timedelta(days=7), timedelta(hours=4)),
    "30d": (timedelta(days=30), timedelta(days=1)),
}
ORIGIN = datetime(2025, 12, 31, 18, 30, tzinfo=UTC)  # midnight in India, so days are Indian days

STATS = """
count(*) FILTER (WHERE kind = 'request') AS requests,
count(*) FILTER (WHERE kind = 'request' AND status = 'error') AS errors,
count(*) FILTER (WHERE kind = 'request' AND status = 'blocked') AS blocked,
count(*) FILTER (WHERE kind = 'request' AND status = 'rate_limited') AS rate_limited,
count(*) FILTER (WHERE kind = 'request' AND status = 'budget_exceeded') AS budget_exceeded,
count(*) FILTER (WHERE kind = 'request' AND fallback) AS fallbacks,
count(*) FILTER (WHERE kind = 'request' AND cache = 'hit') AS cache_hits,
count(*) FILTER (WHERE kind = 'request' AND cache = 'miss') AS cache_misses,
percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
  FILTER (WHERE kind = 'request' AND status = 'ok') AS p50_ms,
percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
  FILTER (WHERE kind = 'request' AND status = 'ok') AS p95_ms,
percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms)
  FILTER (WHERE kind = 'request' AND status = 'ok') AS overhead_p95_ms,
coalesce(sum(total_tokens), 0)::bigint AS tokens,
coalesce(sum(cost_micro_inr), 0)::bigint AS cost,
coalesce(sum(saved_micro_inr), 0)::bigint AS saved
"""
WHERE = "FROM traces WHERE ts >= $1 AND ts < $2 AND ($3::uuid IS NULL OR team_id = $3)"


def _shown(row) -> dict:
    out = dict(row)
    out["spend_inr"] = to_inr(out.pop("cost"))
    out["saved_inr"] = to_inr(out.pop("saved"))
    looked_up = out["cache_hits"] + out["cache_misses"]
    out["error_rate"] = out["errors"] / out["requests"] if out["requests"] else None
    out["cache_hit_rate"] = out["cache_hits"] / looked_up if looked_up else None
    return out


@router.get("")
async def metrics(
    request: Request,
    range: Literal["1h", "24h", "7d", "30d"] = "24h",
    team_id: UUID | None = None,
) -> dict:
    length, bucket = RANGES[range]
    now = datetime.now(UTC)
    # Whole buckets, so the first point of a chart is not a partial one.
    start = ORIGIN + ((now - length - ORIGIN) // bucket + 1) * bucket
    scope = (start, now, team_id)
    # One snapshot, so the totals, the charts and the tables agree with each other.
    async with (
        request.app.state.pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        totals = await conn.fetchrow(f"SELECT {STATS} {WHERE}", *scope)
        series = await conn.fetch(
            f"SELECT date_bin($4, ts, $5) AS t, {STATS} {WHERE} GROUP BY 1", *scope, bucket, ORIGIN
        )
        teams = await conn.fetch(
            f"""SELECT s.*, coalesce(t.name, 'deleted team') AS team
                FROM (SELECT team_id, {STATS} {WHERE} GROUP BY team_id) s
                LEFT JOIN teams t ON t.id = s.team_id ORDER BY s.cost DESC, s.requests DESC""",
            *scope,
        )
        models = await conn.fetch(
            f"SELECT provider, model, {STATS} {WHERE} AND provider IS NOT NULL "
            "GROUP BY provider, model ORDER BY requests DESC",
            *scope,
        )
        # Counted per attempt: a request that fell back is a success, but its first try was not.
        attempts = await conn.fetch(
            f"""SELECT a->>'provider' AS provider, count(*) AS attempts,
                       count(*) FILTER (WHERE a->>'outcome' <> 'ok') AS failed,
                       count(*) FILTER (WHERE a->>'outcome' = 'breaker_open') AS breaker_open
                FROM (SELECT jsonb_array_elements(attempts) AS a {WHERE}) x
                GROUP BY 1 ORDER BY 1""",
            *scope,
        )
    empty = dict.fromkeys(totals.keys()) | {k: 0 for k in totals.keys() if not k.endswith("_ms")}
    found = {r["t"]: dict(r) for r in series}
    points = []
    t = start
    while t <= now:
        points.append(_shown({**empty, "t": t, **found.get(t, {})}))
        t += bucket
    return {
        "range": range,
        "from": start,
        "to": now,
        "bucket_s": bucket.total_seconds(),
        "totals": _shown(totals),
        "series": points,
        "teams": [_shown(r) for r in teams],
        "models": [_shown(r) for r in models],
        "providers": [dict(r) for r in attempts],
    }
