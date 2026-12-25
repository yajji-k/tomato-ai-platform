import redis.asyncio as aioredis

from .settings import get_settings


def create_redis() -> aioredis.Redis:
    return aioredis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
        max_connections=200,
    )


def create_blocking_redis() -> aioredis.Redis:
    """For consumers that block on a read longer than the normal socket timeout."""
    return aioredis.from_url(get_settings().redis_url, decode_responses=True)
