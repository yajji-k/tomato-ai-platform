"""Gateway: uvicorn tomato.gateway.app:app --port 8000"""

import asyncio
import logging
from contextlib import asynccontextmanager

import aiohttp
import orjson
import redis.asyncio as aioredis
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from tomato.common.breaker import Breaker
from tomato.common.budget import Limiter, read_usage
from tomato.common.db import create_pool
from tomato.common.redis import create_blocking_redis, create_redis
from tomato.common.registry import Registry
from tomato.common.settings import get_settings

from .cache import SemanticCache
from .chat import ChatService
from .embeddings import Embedder
from .errors import GatewayError, internal_error
from .guardrails import TopicGuard
from .providers import ProviderClient
from .routing import POLICIES, Executor, Router
from .shadow import Shadow
from .teams import TeamStore
from .traces import TraceEmitter

log = logging.getLogger("tomato.gateway")


def _json(data, status: int = 200) -> Response:
    return Response(orjson.dumps(data), status, media_type="application/json")


async def _purge_forever(cache: SemanticCache) -> None:
    while True:
        await asyncio.sleep(300)
        try:
            await cache.purge_expired()
        except Exception as e:
            log.warning("cache purge failed: %s", type(e).__name__)


async def _warm_up(redis: aioredis.Redis) -> None:
    """Opens connections before the first burst needs them."""
    try:
        await asyncio.gather(*(redis.ping() for _ in range(50)))
    except (aioredis.RedisError, OSError) as e:
        log.warning("Redis is not reachable yet: %s", type(e).__name__)


@asynccontextmanager
async def lifespan(app: Starlette):
    settings = get_settings()
    pool = await create_pool(min_size=min(5, settings.db_pool_max))
    redis, listener = create_redis(), create_blocking_redis()
    await _warm_up(redis)
    registry = Registry.load(settings)
    if not registry.providers:
        log.error("no provider is configured; see .env.example")
    embedder = Embedder.load(settings.embedding_dir)
    if embedder:
        await embedder.embed("warm up")
    else:
        log.warning("no embedding model in %s: the cache matches exactly", settings.embedding_dir)

    connector = aiohttp.TCPConnector(limit=0, keepalive_timeout=60)
    async with aiohttp.ClientSession(connector=connector, read_bufsize=1024 * 1024) as session:
        await registry.discover(session)
        teams = TeamStore(pool)
        router = Router(registry, redis)
        traces = TraceEmitter(redis)
        cache = SemanticCache(redis, pool, embedder)
        client, breaker = ProviderClient(session), Breaker(redis)
        chat = ChatService(
            settings,
            registry,
            teams,
            Limiter(redis, pool),
            cache,
            TopicGuard(embedder),
            router,
            Executor(client, breaker, registry, settings),
            traces,
        )
        shadow = Shadow(chat, client, breaker, redis, pool)
        chat.on_answer = shadow.offer
        app.state.chat, app.state.registry = chat, registry
        app.state.pool, app.state.redis = pool, redis
        jobs = [
            asyncio.create_task(job)
            for job in (
                registry.discover_forever(session),
                router.refresh_forever(),
                teams.listen(listener),
                traces.run(),
                _purge_forever(cache),
                shadow.run(settings.shadow_concurrency),
            )
        ]
        yield
        await chat.drain()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await traces.flush()
    await listener.aclose()
    await redis.aclose()
    await pool.close()


async def chat_completions(request: Request) -> Response:
    return await request.app.state.chat.handle(request)


async def list_models(request: Request) -> Response:
    try:
        team = await request.app.state.chat.authenticate(request)
    except GatewayError as e:
        return e.response({})
    names = [("auto", "tomato"), *((p, "tomato") for p in POLICIES)]
    names += [(r, "tomato") for r in team.routes]
    names += [(m.id, m.provider) for m in request.app.state.registry.models]
    data = [{"id": n, "object": "model", "created": 0, "owned_by": owner} for n, owner in names]
    return _json({"object": "list", "data": data})


async def usage(request: Request) -> Response:
    try:
        team = await request.app.state.chat.authenticate(request)
    except GatewayError as e:
        return e.response({})
    report = await read_usage(
        request.app.state.redis,
        request.app.state.pool,
        team.id,
        team.budget_period,
        team.budget_micro_inr,
        team.budget_tokens,
    )
    stats = await request.app.state.redis.hgetall(f"cachestats:{team.id}")
    hits, misses = int(stats.get("hit", 0)), int(stats.get("miss", 0))
    rate = hits / (hits + misses) if hits + misses else None
    report["cache"] = {"hits": hits, "misses": misses, "hit_rate": rate}
    return _json(report)


async def _unexpected(_: Request, __: Exception) -> Response:
    return internal_error().response({})


async def healthz(_: Request) -> Response:
    return _json({"ok": True})


async def readyz(request: Request) -> Response:
    state = request.app.state
    checks = {"providers": bool(state.registry.models)}
    try:
        checks["redis"] = bool(await state.redis.ping())
    except (aioredis.RedisError, OSError):
        checks["redis"] = False
    try:
        checks["postgres"] = await state.pool.fetchval("SELECT 1") == 1
    except Exception:
        checks["postgres"] = False
    return _json(checks, 200 if all(checks.values()) else 503)


app = Starlette(
    lifespan=lifespan,
    exception_handlers={Exception: _unexpected},
    routes=[
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/models", list_models),
        Route("/v1/usage", usage),
        Route("/healthz", healthz),
        Route("/readyz", readyz),
    ],
)
