"""Chooses models for a request, and works through them until one answers."""

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import redis.asyncio as aioredis

from tomato.common.breaker import Breaker
from tomato.common.registry import Model, Registry
from tomato.common.settings import Settings

from .errors import GatewayError
from .providers import ProviderClient, ProviderError, build_body
from .teams import Team

log = logging.getLogger("tomato.gateway")

POLICIES = ("cheapest", "fastest", "best")
DEFAULT_OUTPUT_TOKENS = 500
REASONING_NEEDS = 512  # thinking can use up a smaller max_tokens and leave no answer
LATENCY_TTL_S = 900


@dataclass
class Plan:
    route: str
    policy: str
    models: list[Model]
    pinned: bool = False  # the caller named the model


def estimate_tokens(request: dict) -> tuple[int, int]:
    """Rough prompt and output sizes, for ranking by price and reserving budget."""
    chars = len(str(request["messages"])) + len(str(request.get("tools") or ""))
    limit = request.get("max_completion_tokens") or request.get("max_tokens")
    return max(1, chars // 4), min(limit or DEFAULT_OUTPUT_TOKENS, DEFAULT_OUTPUT_TOKENS * 4)


def has_images(request: dict) -> bool:
    return any(
        isinstance(m.get("content"), list)
        and any(p.get("type") == "image_url" for p in m["content"])
        for m in request["messages"]
    )


def fits(model: Model, request: dict, prompt_tokens: int, images: bool) -> bool:
    """Whether this model can take the request at all."""
    return (
        (model.tools or not request.get("tools"))
        and (model.vision or not images)
        and prompt_tokens < model.context
    )


class Router:
    def __init__(self, registry: Registry, redis: aioredis.Redis):
        self.registry, self.redis = registry, redis
        self.latency: dict[str, float] = {}  # measured ms for a typical answer

    def plan(self, team: Team, request: dict) -> Plan:
        name = request["model"]
        pinned = None
        if route := team.routes.get(name):
            listed = [m for m in map(self.registry.find, route.models) if m]
            label, policy, models = route.name, route.policy, listed or self.registry.models
        elif name in POLICIES:
            label, policy, models = name, name, self.registry.models
        else:
            pinned = self.registry.find(name)
            label, policy, models = "default", team.policy, self.registry.models
        ranked = self.rank(policy, models, request)
        if pinned:
            ranked = [pinned] + [m for m in ranked if m != pinned]
        return Plan(label, policy, ranked, pinned is not None)

    def rank(self, policy: str, models: list[Model], request: dict) -> list[Model]:
        prompt, output = estimate_tokens(request)
        limit = request.get("max_completion_tokens") or request.get("max_tokens")
        images = has_images(request)

        def score(m: Model) -> tuple:
            cost = prompt * m.input_usd + output * m.output_usd
            speed = self.latency.get(m.id) or m.ttft_ms + 200 / m.tps * 1000
            order = {
                "cheapest": (cost, -m.quality),
                "fastest": (speed, cost),
                "best": (-m.quality, cost),
            }[policy]
            starved = m.reasoning and limit is not None and limit < REASONING_NEEDS
            return (starved, *order)

        return sorted([m for m in models if fits(m, request, prompt, images)] or models, key=score)

    async def observe(self, model: Model, ttft_ms: float, total_ms: float, tokens: int) -> None:
        """Moving average of the time to a 200-token answer, so long answers don't look slow."""
        per_token = (total_ms - ttft_ms) / tokens if tokens > 1 else 0
        sample = ttft_ms + 200 * per_token if per_token > 0 else total_ms * 200 / max(tokens, 200)
        old = self.latency.get(model.id)
        self.latency[model.id] = value = sample if old is None else 0.8 * old + 0.2 * sample
        await self.redis.set(f"lat:{model.id}", round(value, 1), ex=LATENCY_TTL_S)

    async def refresh_forever(self) -> None:
        """Shares measurements between gateway processes. Old ones expire and the model gets
        another chance at its default score."""
        while True:
            try:
                models = self.registry.models
                if models:
                    values = await self.redis.mget([f"lat:{m.id}" for m in models])
                    self.latency = {
                        m.id: float(v) for m, v in zip(models, values, strict=True) if v
                    }
            except aioredis.RedisError as e:
                log.warning("latency refresh failed: %s", type(e).__name__)
            await asyncio.sleep(5)


@dataclass
class Run:
    """What happened while finding a provider that answers. Fills the trace."""

    chaos: frozenset[str] = frozenset()
    scope: str = "live"
    attempts: list[dict[str, Any]] = field(default_factory=list)
    provider_s: float = 0.0
    model: Model | None = None

    @property
    def fallback(self) -> bool:
        """Another model answered than the one tried first."""
        ids = [f"{a['provider']}/{a['model']}" for a in self.attempts]
        return bool(ids) and self.model is not None and ids[0] != self.model.id


class Executor:
    def __init__(
        self, client: ProviderClient, breaker: Breaker, registry: Registry, settings: Settings
    ):
        self.client, self.breaker, self.registry = client, breaker, registry
        self.settings = settings
        self._background: set[asyncio.Task] = set()

    async def complete(self, plan: Plan, request: dict, run: Run) -> dict:
        async def call(model: Model) -> dict:
            provider = self.registry.providers[model.provider]
            return await self.client.complete(
                provider, build_body(provider, model, request, stream=False)
            )

        return await self._first_success(plan, run, call)

    async def open_stream(
        self, plan: Plan, request: dict, run: Run
    ) -> tuple[list[dict], AsyncIterator[dict]]:
        """Falls back freely until the first real output arrives. After that the client has part
        of an answer, so switching models would garble it."""

        async def call(model: Model) -> tuple[list[dict], AsyncIterator[dict]]:
            provider = self.registry.providers[model.provider]
            chunks = self.client.stream(provider, build_body(provider, model, request, stream=True))
            held = []
            try:
                async for chunk in chunks:
                    held.append(chunk)
                    if _has_output(chunk):
                        return held, chunks
            except BaseException:
                await chunks.aclose()
                raise
            raise ProviderError("error", "the stream was empty", 502)

        return await self._first_success(plan, run, call)

    async def _first_success(self, plan: Plan, run: Run, call: Callable) -> Any:
        deadline = time.monotonic() + self.settings.request_deadline_s
        queue = list(plan.models)
        failed: set[str] = set()
        rejection: ProviderError | None = None
        while queue and time.monotonic() < deadline:
            # Prefer a provider that hasn't failed yet: an outage usually hits all its models.
            model = next((m for m in queue if m.provider not in failed), queue[0])
            queue.remove(model)
            chaos = model.provider in run.chaos
            scope = run.scope if chaos else "live"
            if chaos and model.provider in failed:
                continue  # already shown to fail for this request
            gate = await self._allow(model, scope)
            if gate in ("open", "cooling"):
                self._note(run, model, "breaker_open", 0, error=gate)
                failed.add(model.provider)
                continue
            tries = 1 if gate == "probe" else 1 + self.settings.retries_per_model
            for n in range(tries):
                started = time.monotonic()
                try:
                    if chaos:
                        raise ProviderError("chaos", "failed by the chaos header", 503)
                    result = await call(model)
                except ProviderError as e:
                    ms = self._spent(run, started)
                    self._note(run, model, e.outcome, ms, e.status, str(e))
                    if e.is_client_error:
                        # The provider works, so its breaker stays closed. Another one may accept.
                        await self._record(model, True, scope)
                        rejection = rejection or e
                        failed.add(model.provider)
                        break
                    if e.outcome == "rate_limited":
                        wait = 5.0 if e.retry_after is None else e.retry_after
                        if wait > 1 or n + 1 == tries:
                            await self._cool_down(model, wait)
                            failed.add(model.provider)
                            break
                        await asyncio.sleep(wait)
                        continue
                    state = await self._record(model, False, scope)
                    if state == "open" or e.outcome == "timeout" or n + 1 == tries:
                        failed.add(model.provider)
                        break
                    await asyncio.sleep(random.uniform(0.05, 0.1) * 2**n)
                else:
                    ms = self._spent(run, started)
                    if gate == "probe":  # closes the breaker, so the next request must see it
                        await self._record(model, True, scope)
                    else:
                        self._record_soon(model, scope)
                    self._note(run, model, "ok", ms, 200)
                    run.model = model
                    return result
        if rejection:
            raise GatewayError(
                400 if rejection.status == 422 else rejection.status,
                "provider_rejected_request",
                str(rejection),
            )
        raise GatewayError(
            503,
            "all_providers_failed",
            "Every provider failed or is unavailable. Try again shortly.",
            "server_error",
            headers={"Retry-After": "5"},
        )

    @staticmethod
    def _spent(run: Run, started: float) -> float:
        seconds = time.monotonic() - started
        run.provider_s += seconds
        return round(seconds * 1000, 1)

    @staticmethod
    def _note(run: Run, model: Model, outcome: str, ms: float, status=None, error=None) -> None:
        run.attempts.append(
            {
                "provider": model.provider,
                "model": model.name,
                "outcome": outcome,
                "status": status,
                "ms": ms,
                "error": error,
            }
        )

    async def record_failure(self, model: Model) -> None:
        """For a stream that broke after it had started."""
        await self._record(model, False)

    # Without Redis the breaker can't work, so calls pass and requests keep being served.
    async def _allow(self, model: Model, scope: str) -> str:
        try:
            return await self.breaker.allow(model.provider, model.id, scope)
        except (aioredis.RedisError, OSError):
            return "ok"

    async def _record(self, model: Model, ok: bool, scope: str = "live") -> str:
        try:
            return await self.breaker.record(model.provider, ok, scope)
        except (aioredis.RedisError, OSError):
            return "closed"

    def _record_soon(self, model: Model, scope: str) -> None:
        """Counts a success without making the client wait for it."""
        task = asyncio.create_task(self._record(model, True, scope))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _cool_down(self, model: Model, seconds: float) -> None:
        try:
            await self.breaker.cool_down(model.id, min(max(seconds, 1), 300))
        except (aioredis.RedisError, OSError):
            pass


def _has_output(chunk: dict) -> bool:
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        if choice.get("finish_reason") or any(v for k, v in delta.items() if k != "role"):
            return True
    return False
