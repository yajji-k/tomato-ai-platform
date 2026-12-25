"""Prompt registry. Versions are immutable; promotion moves a label, so no deploy is needed."""

from typing import Annotated, Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from tomato.common.prompts import MissingVariables, find_variables, render

from .deps import require_admin, require_team

Name = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
RESERVED_PARAMS = {"model", "messages", "stream", "stream_options", "n"}

admin = APIRouter(prefix="/api/admin/prompts", dependencies=[Depends(require_admin)])
public = APIRouter(prefix="/api/prompts")


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system", "user", "assistant"]
    content: str


class VersionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[Message] = Field(min_length=1)
    model: str = Field("auto", min_length=1)
    params: dict[str, Any] = {}
    note: str = ""

    @field_validator("params")
    @classmethod
    def _no_reserved(cls, params: dict) -> dict:
        if bad := RESERVED_PARAMS & set(params):
            raise ValueError(f"params cannot set {', '.join(sorted(bad))}")
        return params


class PromptIn(VersionIn):
    name: Name
    description: str = ""


class Promotion(BaseModel):
    version: int
    label: Name = "production"


class RenderIn(BaseModel):
    variables: dict[str, Any] = {}
    label: str = "production"
    version: int | None = None


async def add_version(conn: asyncpg.Connection, prompt_id: UUID, body: VersionIn) -> int:
    """Call inside a transaction: the row lock keeps two writers from taking the same number."""
    await conn.execute("SELECT 1 FROM prompts WHERE id = $1 FOR UPDATE", prompt_id)
    messages = [m.model_dump() for m in body.messages]
    return await conn.fetchval(
        """INSERT INTO prompt_versions
             (prompt_id, version, messages, variables, model, params, note)
           SELECT $1, coalesce(max(version), 0) + 1, $2, $3, $4, $5, $6
           FROM prompt_versions WHERE prompt_id = $1 RETURNING version""",
        prompt_id,
        messages,
        find_variables(messages),
        body.model,
        body.params,
        body.note,
    )


async def create_prompt(conn: asyncpg.Connection, body: PromptIn) -> UUID:
    prompt_id = await conn.fetchval(
        "INSERT INTO prompts (name, description) VALUES ($1, $2) RETURNING id",
        body.name,
        body.description,
    )
    await add_version(conn, prompt_id, body)
    return prompt_id


async def move_label(conn: asyncpg.Connection, prompt_id: UUID, label: str, version: int) -> None:
    """Call inside a transaction."""
    await conn.execute("SELECT 1 FROM prompts WHERE id = $1 FOR UPDATE", prompt_id)
    current = await conn.fetchval(
        "SELECT version FROM prompt_labels WHERE prompt_id = $1 AND label = $2", prompt_id, label
    )
    if current == version:
        return
    await conn.execute(
        """INSERT INTO prompt_labels (prompt_id, label, version) VALUES ($1, $2, $3)
           ON CONFLICT (prompt_id, label)
           DO UPDATE SET version = excluded.version, updated_at = now()""",
        prompt_id,
        label,
        version,
    )
    await conn.execute(
        """INSERT INTO prompt_label_history (prompt_id, label, from_version, to_version)
           VALUES ($1, $2, $3, $4)""",
        prompt_id,
        label,
        current,
        version,
    )


async def _prompt_id(db: asyncpg.Pool | asyncpg.Connection, name: str) -> UUID:
    prompt_id = await db.fetchval("SELECT id FROM prompts WHERE name = $1", name)
    if prompt_id is None:
        raise HTTPException(404, f"no prompt named {name!r}")
    return prompt_id


@admin.get("")
async def list_prompts(request: Request) -> dict:
    rows = await request.app.state.pool.fetch(
        """SELECT p.name, p.description, p.created_at,
                  (SELECT max(version) FROM prompt_versions WHERE prompt_id = p.id) AS latest,
                  (SELECT coalesce(jsonb_object_agg(label, version), '{}') FROM prompt_labels
                   WHERE prompt_id = p.id) AS labels
           FROM prompts p ORDER BY p.name"""
    )
    return {"prompts": [dict(r) for r in rows]}


@admin.post("", status_code=201)
async def post_prompt(request: Request, body: PromptIn) -> dict:
    """Version 1 goes live at once, because nothing else could be."""
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        try:
            prompt_id = await create_prompt(conn, body)
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, f"a prompt named {body.name!r} exists") from None
        await move_label(conn, prompt_id, "production", 1)
    return {"name": body.name, "version": 1}


@admin.get("/{name}")
async def get_prompt(request: Request, name: str) -> dict:
    pool = request.app.state.pool
    prompt = await pool.fetchrow("SELECT * FROM prompts WHERE name = $1", name)
    if prompt is None:
        raise HTTPException(404, f"no prompt named {name!r}")
    versions = await pool.fetch(
        """SELECT version, messages, variables, model, params, note, created_at
           FROM prompt_versions WHERE prompt_id = $1 ORDER BY version DESC""",
        prompt["id"],
    )
    labels = await pool.fetch(
        "SELECT label, version, updated_at FROM prompt_labels WHERE prompt_id = $1 ORDER BY label",
        prompt["id"],
    )
    history = await pool.fetch(
        """SELECT label, from_version, to_version, at FROM prompt_label_history
           WHERE prompt_id = $1 ORDER BY id DESC LIMIT 50""",
        prompt["id"],
    )
    return {
        "name": prompt["name"],
        "description": prompt["description"],
        "created_at": prompt["created_at"],
        "versions": [dict(r) for r in versions],
        "labels": [dict(r) for r in labels],
        "history": [dict(r) for r in history],
    }


@admin.delete("/{name}", status_code=204)
async def delete_prompt(request: Request, name: str) -> None:
    pool = request.app.state.pool
    await pool.execute("DELETE FROM prompts WHERE id = $1", await _prompt_id(pool, name))


@admin.post("/{name}/versions", status_code=201)
async def post_version(request: Request, name: str, body: VersionIn) -> dict:
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        version = await add_version(conn, await _prompt_id(conn, name), body)
    return {"name": name, "version": version}


@admin.post("/{name}/promote")
async def promote(request: Request, name: str, body: Promotion) -> dict:
    """Points a label at a version. Rolling back is promoting the older version."""
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        prompt_id = await _prompt_id(conn, name)
        try:
            await move_label(conn, prompt_id, body.label, body.version)
        except (asyncpg.ForeignKeyViolationError, asyncpg.DataError):
            raise HTTPException(404, f"{name!r} has no version {body.version}") from None
    return {"name": name, "label": body.label, "version": body.version}


async def _resolve(pool: asyncpg.Pool, name: str, label: str, version: int | None) -> dict:
    row = await pool.fetchrow(
        """SELECT p.name, v.version, v.messages, v.variables, v.model, v.params
           FROM prompts p JOIN prompt_versions v ON v.prompt_id = p.id
           WHERE p.name = $1 AND v.version = coalesce($3::int,
             (SELECT version FROM prompt_labels WHERE prompt_id = p.id AND label = $2))""",
        name,
        label,
        version,
    )
    if row is None:
        wanted = f"version {version}" if version is not None else f"label {label!r}"
        raise HTTPException(404, f"no prompt named {name!r} with {wanted}")
    return {**row, "label": label if version is None else None}


@public.get("/{name}", dependencies=[Depends(require_team)])
async def live_prompt(
    request: Request, name: str, label: str = "production", version: int | None = None
) -> dict:
    """What apps call to get the live version. Any team's key works: prompts are shared."""
    return await _resolve(request.app.state.pool, name, label, version)


@public.post("/{name}/render", dependencies=[Depends(require_team)])
async def render_prompt(request: Request, name: str, body: RenderIn) -> dict:
    prompt = await _resolve(request.app.state.pool, name, body.label, body.version)
    try:
        return {**prompt, "messages": render(prompt["messages"], body.variables)}
    except MissingVariables as exc:
        raise HTTPException(422, str(exc)) from None


router = APIRouter(tags=["prompts"])
router.include_router(admin)
router.include_router(public)
