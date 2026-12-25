"""Apply migrations/*.sql in name order: python -m tomato.common.migrate"""

import asyncio

import asyncpg

from .settings import ROOT, get_settings

LOCK_ID = 7466  # any constant; stops two containers migrating at once


async def migrate(directory=ROOT / "migrations") -> list[str]:
    conn = await asyncpg.connect(get_settings().database_url)
    applied = []
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", LOCK_ID)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
        for path in sorted(directory.glob("*.sql")):
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", path.name)
            applied.append(path.name)
    finally:
        await conn.close()
    return applied


if __name__ == "__main__":
    print("applied:", asyncio.run(migrate()) or "nothing new")
