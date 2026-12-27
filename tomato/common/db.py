import json

import asyncpg

from .settings import get_settings

# What a query raises when Postgres is down, restarting or too slow.
DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError)


async def _setup(conn: asyncpg.Connection) -> None:
    for name in ("json", "jsonb"):
        await conn.set_type_codec(name, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(max_size: int = 10, min_size: int = 1) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        get_settings().database_url,
        min_size=min_size,
        max_size=max(min_size, min(max_size, get_settings().db_pool_max)),
        init=_setup,
        command_timeout=10,
        timeout=5,  # to connect
    )
