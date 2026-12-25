"""Loads prompts and eval datasets from JSON files: python -m tomato.control.seed [directory]

Safe to run on every start: a prompt or dataset whose name exists is left alone, so a promotion
made in the admin UI is never undone.
"""

import asyncio
import json
import sys
from pathlib import Path

from tomato.common.db import create_pool
from tomato.common.settings import ROOT

from .evals import Case, DatasetIn, create_dataset
from .prompts import PromptIn, VersionIn, add_version, create_prompt, move_label

DIRECTORY = ROOT / "agent" / "seed"


async def seed(pool, directory: Path) -> list[str]:
    added = []
    files = [json.loads(p.read_text()) for p in sorted(directory.glob("*.json"))]  # noqa: ASYNC240
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(7467)")
        for content in files:
            for item in content if isinstance(content, list) else [content]:
                if "versions" in item:
                    added += await _prompt(conn, item)
                else:
                    added += await _dataset(conn, item)
    return added


async def _prompt(conn, item: dict) -> list[str]:
    if await conn.fetchval("SELECT true FROM prompts WHERE name = $1", item["name"]):
        return []
    versions = sorted(item["versions"], key=lambda v: v["version"])
    if [v["version"] for v in versions] != list(range(1, len(versions) + 1)):
        raise ValueError(f"{item['name']}: versions must be numbered 1, 2, 3...")
    fields = [
        {k: v[k] for k in ("messages", "model", "params", "note") if v.get(k) is not None}
        for v in versions
    ]
    prompt_id = await create_prompt(
        conn, PromptIn(name=item["name"], description=item.get("description", ""), **fields[0])
    )
    for later in fields[1:]:
        await add_version(conn, prompt_id, VersionIn(**later))
    await move_label(conn, prompt_id, "production", item.get("production", 1))
    return [f"prompt {item['name']}"]


async def _dataset(conn, item: dict) -> list[str]:
    if await conn.fetchval("SELECT true FROM eval_datasets WHERE name = $1", item["name"]):
        return []
    cases = [
        Case(
            name=c.get("name", ""),
            variables=c["variables"],
            expected=c["expected"],
        )
        for c in item["cases"]
    ]
    await create_dataset(
        conn, DatasetIn(name=item["name"], description=item.get("description", ""), cases=cases)
    )
    return [f"dataset {item['name']}"]


async def main() -> None:
    directory = Path(sys.argv[1]) if len(sys.argv) > 1 else DIRECTORY
    pool = await create_pool(max_size=1)
    try:
        print("seeded:", ", ".join(await seed(pool, directory)) or "nothing new")
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
