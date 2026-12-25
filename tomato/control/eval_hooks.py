"""The public hooks that the challenge's automated tests call. Off unless EVAL_HOOKS_ENABLED."""

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError

from tomato.common.money import to_micro
from tomato.common.settings import get_settings

from .teams import MAX_INR, MAX_INT, Topic, insert_key, insert_team


def _enabled() -> None:
    if not get_settings().eval_hooks:
        raise HTTPException(404, "not found")


router = APIRouter(prefix="/api/eval", dependencies=[Depends(_enabled)], tags=["test hooks"])


class EvalTeam(BaseModel):
    rpm: int | None = Field(None, ge=0, le=MAX_INT)
    budget_inr: float | None = Field(None, ge=0, le=MAX_INR)
    blocked_topics: list[Topic] | None = Field(None, max_length=50)


@router.post("/team")
async def create_eval_team(request: Request) -> dict[str, str]:
    # Read by hand so that a missing body, or one sent without a JSON content type, still works.
    try:
        body = EvalTeam.model_validate_json(await request.body() or b"{}")
    except ValidationError as e:
        raise RequestValidationError(e.errors(include_url=False, include_context=False)) from None
    s = get_settings()
    budget = s.eval_default_budget_inr if body.budget_inr is None else body.budget_inr
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        team = await insert_team(
            conn,
            {
                "name": f"eval-{secrets.token_hex(6)}",
                "budget_micro_inr": to_micro(budget),
                "default_rpm": s.eval_default_rpm if body.rpm is None else body.rpm,
                "blocked_topics": body.blocked_topics or [],
                "is_eval": True,
            },
        )
        key, _ = await insert_key(conn, team["id"], "eval", None)
    return {"api_key": key}


@router.get("/providers")
async def list_providers(request: Request) -> dict[str, list[str]]:
    return {"providers": request.app.state.registry.names}
