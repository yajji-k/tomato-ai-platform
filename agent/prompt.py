"""The agent's system prompt: the promoted version from the registry, or the built-in copy."""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

log = logging.getLogger(__name__)

NAME = "refund-agent"
CACHE_S = 10
SEED = Path(__file__).parent / "seed" / "prompts.json"


@dataclass(frozen=True)
class Prompt:
    messages: list[dict]
    version: int | None = None  # None: the built-in copy, which the registry does not know
    model: str = "auto"  # "auto" leaves the choice to AGENT_MODEL
    params: dict = field(default_factory=dict)

    def render(self, **variables: str) -> list[dict]:
        def fill(text: str) -> str:
            return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: variables.get(m[1], m[0]), text)

        return [{**m, "content": fill(m["content"])} for m in self.messages]


def built_in() -> Prompt:
    prompt = next(p for p in json.loads(SEED.read_text()) if p["name"] == NAME)
    version = next(v for v in prompt["versions"] if v["version"] == prompt["production"])
    return Prompt(version["messages"])


class PromptSource:
    def __init__(self, http: aiohttp.ClientSession, control_url: str, api_key: str):
        self._http = http
        self._url = f"{control_url.rstrip('/')}/api/prompts/{NAME}"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._current = built_in()
        self._checked = float("-inf")

    async def get(self) -> Prompt:
        """Never fails: a registry outage leaves the last good version in use."""
        if time.monotonic() - self._checked < CACHE_S:
            return self._current
        self._checked = time.monotonic()
        try:
            async with self._http.get(
                self._url,
                params={"label": "production"},
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=2),
            ) as response:
                response.raise_for_status()
                body = await response.json()
            messages = [{"role": m["role"], "content": str(m["content"])} for m in body["messages"]]
            if messages:
                self._current = Prompt(
                    messages,
                    int(body["version"]),
                    str(body.get("model") or "auto"),
                    dict(body.get("params") or {}),
                )
        except (aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError) as e:
            # Not the exception itself: aiohttp puts the request headers, and so the key, in it.
            reason = getattr(e, "status", type(e).__name__)
            log.warning(
                "prompt registry unavailable (%s), keeping version %s",
                reason,
                self._current.version,
            )
        return self._current
