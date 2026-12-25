"""The only place the agent talks to a model, and it only knows the gateway's address."""

import time
from dataclasses import dataclass

import aiohttp

from .prompt import NAME, Prompt


class GatewayError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(f"{status} {code}")
        self.status, self.code = status, code


@dataclass(frozen=True)
class Reply:
    message: dict
    step: dict  # what the page shows about this call


class Gateway:
    def __init__(self, http: aiohttp.ClientSession, url: str, api_key: str, model: str):
        self._http = http
        self._url = f"{url.rstrip('/')}/v1/chat/completions"
        self._key = api_key
        self._model = model

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict],
        session_id: str,
        prompt: Prompt,
        fail_provider: str | None = None,
    ) -> Reply:
        headers = {
            "Authorization": f"Bearer {self._key}",
            "X-Tomato-Session": session_id,
            # Every answer depends on one customer's live orders. A similar question from someone
            # else must never be answered from the semantic cache.
            "X-Tomato-Cache": "bypass",
        }
        if prompt.version is not None:
            headers["X-Tomato-Prompt"] = f"{NAME}@{prompt.version}"
        if fail_provider:
            headers["X-Tomato-Chaos"] = f"fail-provider={fail_provider}"
        # A promoted version can change the model and its settings, not what the agent relies on.
        body = {
            "temperature": 0,
            **prompt.params,
            "model": self._model if prompt.model == "auto" else prompt.model,
            "messages": messages,
            "tools": tools,
            "stream": False,
        }
        started = time.monotonic()
        try:
            async with self._http.post(
                self._url, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=200)
            ) as response:
                data = await response.json(content_type=None)
                if response.status != 200:
                    error = data.get("error") if isinstance(data, dict) else None
                    code = error.get("code") if isinstance(error, dict) else None
                    raise GatewayError(response.status, str(code or "unknown"))
                message = data["choices"][0]["message"]
                usage = data.get("usage") or {}
                meta = response.headers
        except (aiohttp.ClientError, TimeoutError) as e:
            raise GatewayError(503, "gateway_unreachable") from e
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise GatewayError(502, "bad_response") from e
        return Reply(
            message,
            {
                "kind": "model",
                "trace_id": meta.get("X-Tomato-Trace-Id"),
                "provider": meta.get("X-Tomato-Provider"),
                "model": meta.get("X-Tomato-Model"),
                "fallback": meta.get("X-Tomato-Fallback") == "true",
                "tokens": usage.get("total_tokens"),
                "ms": round((time.monotonic() - started) * 1000),
                "prompt_version": prompt.version,
            },
        )
