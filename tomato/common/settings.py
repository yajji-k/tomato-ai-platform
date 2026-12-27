"""Every environment variable the platform reads."""

import os
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name, "").strip().lower()
    return value in {"1", "true", "yes", "on"} if value else default


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: _env(
            "DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato"
        )
    )
    # Most Postgres connections one pool may open. Lower it for a hosted database with few to give.
    db_pool_max: int = field(default_factory=lambda: int(_env("DB_POOL_MAX", "10")))
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN", ""))
    # Reads everything the admin token can and changes nothing, so it can be given out.
    reviewer_token: str = field(default_factory=lambda: _env("REVIEWER_TOKEN", ""))
    mcp_token: str = field(default_factory=lambda: _env("MCP_TOKEN", ""))
    eval_hooks: bool = field(default_factory=lambda: _flag("EVAL_HOOKS_ENABLED"))
    providers_file: str = field(
        default_factory=lambda: _env("PROVIDERS_FILE", str(ROOT / "config" / "providers.yaml"))
    )
    embedding_dir: str = field(
        default_factory=lambda: _env("EMBEDDING_DIR", str(ROOT / "models" / "all-MiniLM-L6-v2"))
    )
    usd_inr: float = field(default_factory=lambda: float(_env("USD_INR", "92.85")))

    # Limits given to teams made by the public test hook when it does not say otherwise.
    eval_default_rpm: int = field(default_factory=lambda: int(_env("EVAL_DEFAULT_RPM", "600")))
    eval_default_budget_inr: float = field(
        default_factory=lambda: float(_env("EVAL_DEFAULT_BUDGET_INR", "100"))
    )

    # How long known API keys keep working while Postgres can't be reached.
    key_grace_s: float = field(default_factory=lambda: float(_env("KEY_GRACE_S", "3600")))
    # Longest a request waits for the semantic cache. Raise it if Postgres is far from the gateway.
    cache_wait_ms: float = field(default_factory=lambda: float(_env("CACHE_WAIT_MS", "20")))
    request_deadline_s: float = field(
        default_factory=lambda: float(_env("REQUEST_DEADLINE_S", "180"))
    )
    retries_per_model: int = field(default_factory=lambda: int(_env("RETRIES_PER_MODEL", "1")))
    breaker_min_failures: int = field(
        default_factory=lambda: int(_env("BREAKER_MIN_FAILURES", "5"))
    )
    breaker_window_s: float = field(default_factory=lambda: float(_env("BREAKER_WINDOW_S", "30")))
    breaker_open_s: float = field(default_factory=lambda: float(_env("BREAKER_OPEN_S", "15")))

    # Refund agent. It reaches models only through gateway_url, with an ordinary team key.
    agent_api_key: str = field(default_factory=lambda: _env("AGENT_API_KEY", ""))
    agent_model: str = field(default_factory=lambda: _env("AGENT_MODEL", "auto"))
    gateway_url: str = field(default_factory=lambda: _env("GATEWAY_URL", "http://localhost:8000"))
    control_url: str = field(default_factory=lambda: _env("CONTROL_URL", "http://localhost:8001"))

    # Shadow calls in flight per gateway process. Low, because they compete with real requests for
    # the provider, above all for a local Ollama.
    shadow_concurrency: int = field(default_factory=lambda: int(_env("SHADOW_CONCURRENCY", "2")))
    eval_concurrency: int = field(default_factory=lambda: int(_env("EVAL_CONCURRENCY", "1")))


@cache
def get_settings() -> Settings:
    return Settings()
