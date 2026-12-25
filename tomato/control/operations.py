"""Provider health and traces."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request

from tomato.common.breaker import Breaker
from tomato.common.money import to_inr

from .deps import require_admin

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)], tags=["operations"])


@router.get("/providers")
async def providers(request: Request):
    registry = request.app.state.registry
    breaker = Breaker(request.app.state.redis)
    return {
        "usd_inr": registry.usd_inr,
        "providers": [
            {
                "name": p.name,
                "breaker": await breaker.describe(p.name),
                "models": [
                    {
                        "id": m.id,
                        "input_usd_per_mtok": m.input_usd,
                        "output_usd_per_mtok": m.output_usd,
                        "quality": m.quality,
                        "context": m.context,
                        "tools": m.tools,
                        "reasoning": m.reasoning,
                    }
                    for m in p.models.values()
                ],
            }
            for p in registry.providers.values()
        ],
    }


def _trace_json(row) -> dict:
    trace = dict(row)
    trace["cost_inr"] = to_inr(trace["cost_micro_inr"])
    trace["saved_inr"] = to_inr(trace["saved_micro_inr"])
    return trace


@router.get("/traces")
async def list_traces(
    request: Request,
    team_id: UUID | None = None,
    session_id: str | None = None,
    status: str | None = None,
    before: datetime | None = None,
    limit: int = 50,
):
    rows = await request.app.state.pool.fetch(
        "SELECT t.*, teams.name AS team_name FROM traces t LEFT JOIN teams ON teams.id = t.team_id "
        "WHERE ($1::uuid IS NULL OR t.team_id = $1) AND ($2::text IS NULL OR t.session_id = $2) "
        "AND ($3::text IS NULL OR t.status = $3) AND ($4::timestamptz IS NULL OR t.ts < $4) "
        "ORDER BY t.ts DESC LIMIT $5",
        team_id, session_id, status, before, max(1, min(limit, 500)),
    )  # fmt: skip
    return {"traces": [_trace_json(r) for r in rows]}


@router.get("/traces/{trace_id}")
async def get_trace(trace_id: str, request: Request):
    row = await request.app.state.pool.fetchrow(
        "SELECT t.*, teams.name AS team_name FROM traces t LEFT JOIN teams ON teams.id = t.team_id "
        "WHERE t.trace_id = $1",
        trace_id,
    )
    if not row:
        raise HTTPException(404, "trace not found")
    return _trace_json(row)
