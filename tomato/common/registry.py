"""Which providers and models exist, what they cost and what they can do."""

import asyncio
import logging
import math
import os
import re
from dataclasses import dataclass, field, replace
from functools import cache

import aiohttp
import yaml
from aiohttp.helpers import get_env_proxy_for_url
from yarl import URL

from .settings import Settings

log = logging.getLogger("tomato.registry")


@dataclass(frozen=True)
class Model:
    provider: str
    name: str
    input_usd: float = 0.0
    output_usd: float = 0.0
    quality: float = 50
    ttft_ms: float = 500
    tps: float = 100
    context: int = 32_000
    tools: bool = True
    vision: bool = False
    reasoning: bool = False
    json_schema: bool = True

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.name}"


@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str | None
    params: frozenset[str]
    timeout_s: float = 60
    first_token_s: float = 20
    keep_extra_content: bool = False
    schema_with_tools: bool = True
    reasoning_effort: str = "low"  # for reasoning models, when the request does not say
    discover: str | None = None
    model_defaults: dict = field(default_factory=dict)
    models: dict[str, Model] = field(default_factory=dict)


@cache
def proxy_for(base_url: str) -> dict:
    """Request arguments for the proxy that the environment sets for a provider, if any. This is
    looked up once. aiohttp's trust_env does it on every request, and reads ~/.netrc each time."""
    try:
        proxy, auth = get_env_proxy_for_url(URL(base_url))
    except LookupError:
        return {}
    return {"proxy": proxy, "proxy_auth": auth}


def _expand(value: str) -> str:
    return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), value)


class Registry:
    def __init__(self, providers: dict[str, Provider], usd_inr: float):
        self.providers = providers
        self.usd_inr = usd_inr

    @classmethod
    def load(cls, settings: Settings) -> "Registry":
        with open(settings.providers_file) as f:
            config = yaml.safe_load(f)
        providers = {}
        for name, c in config["providers"].items():
            if not os.environ.get(c["enabled_by"]):
                continue
            base_url = (
                os.environ[c["base_url_env"]] if c.get("base_url_env") else _expand(c["base_url"])
            )
            defaults = c.get("model_defaults", {})
            models = {
                m: Model(provider=name, name=m, **{**defaults, **spec})
                for m, spec in (c.get("models") or {}).items()
            }
            listed = os.environ.get(c.get("models_env", ""), "")
            for m in filter(None, (s.strip() for s in listed.split(","))):
                models[m] = Model(provider=name, name=m, **defaults)
            providers[name] = Provider(
                name=name,
                base_url=base_url.rstrip("/"),
                api_key=os.environ.get(c.get("api_key_env", "")) or None,
                params=frozenset(c["params"]),
                timeout_s=c.get("timeout_s", 60),
                first_token_s=c.get("first_token_s", 20),
                keep_extra_content=c.get("keep_extra_content", False),
                schema_with_tools=c.get("schema_with_tools", True),
                reasoning_effort=c.get("reasoning_effort", "low"),
                discover=None if listed else c.get("discover"),
                model_defaults=defaults,
                models=models,
            )
        return cls(providers, settings.usd_inr)

    @property
    def names(self) -> list[str]:
        return list(self.providers)

    @property
    def models(self) -> list[Model]:
        return [m for p in self.providers.values() for m in p.models.values()]

    def find(self, name: str) -> Model | None:
        """Accepts `provider/model` or the bare model name."""
        for m in self.models:
            if name in (m.id, m.name):
                return m
        return None

    def cost_micro_inr(self, model: Model, prompt_tokens: int, completion_tokens: int) -> int:
        # USD per million tokens is micro-USD per token, so this is already micro-rupees.
        usd_micro = prompt_tokens * model.input_usd + completion_tokens * model.output_usd
        return math.ceil(usd_micro * self.usd_inr)

    async def discover(self, session: aiohttp.ClientSession) -> None:
        """Ask providers that list their own models. A failure keeps the last known list."""
        for provider in self.providers.values():
            if provider.discover != "ollama":
                continue
            try:
                provider.models = await _discover_ollama(session, provider)
            except (aiohttp.ClientError, TimeoutError, KeyError, ValueError) as e:
                log.warning("could not list %s models: %s", provider.name, type(e).__name__)

    async def discover_forever(self, session: aiohttp.ClientSession, every_s: float = 60) -> None:
        while True:
            await asyncio.sleep(every_s)
            await self.discover(session)


async def _discover_ollama(session: aiohttp.ClientSession, provider: Provider) -> dict[str, Model]:
    root = provider.base_url.removesuffix("/v1")
    headers = {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}
    options = {
        "headers": headers,
        "timeout": aiohttp.ClientTimeout(total=5),
        **proxy_for(provider.base_url),
    }
    async with session.get(f"{root}/api/tags", **options) as r:
        r.raise_for_status()
        listed = (await r.json())["models"]
    models = {}
    for item in listed:
        name = item["name"]
        if known := provider.models.get(name):
            models[name] = known
            continue
        async with session.post(f"{root}/api/show", json={"model": name}, **options) as r:
            r.raise_for_status()
            can = (await r.json()).get("capabilities") or ["completion", "tools"]
        if "completion" not in can:
            continue  # embedding models
        size = parse_size((item.get("details") or {}).get("parameter_size") or "")
        models[name] = replace(
            Model(provider=provider.name, name=name, **provider.model_defaults),
            tools="tools" in can,
            vision="vision" in can,
            reasoning="thinking" in can,
            # Bigger open models answer better: 1B scores 35, 8B 57, 70B 86.
            quality=round(25 + 10 * math.log2(size + 1)) if size else 45,
        )
    return models


def parse_size(text: str) -> float:
    """'8.0B' -> 8.0, '815M' -> 0.815"""
    m = re.fullmatch(r"([\d.]+)\s*([MB])", text.strip(), re.I)
    if not m:
        return 0.0
    return float(m[1]) / (1000 if m[2].upper() == "M" else 1)
