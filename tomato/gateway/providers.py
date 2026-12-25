"""Calls to LLM providers. Every one of them speaks OpenAI's format, with small differences."""

import asyncio
import copy
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import orjson

from tomato.common.registry import Model, Provider, proxy_for

# Google documents this value for history that has no signature, such as calls another model made.
GEMINI_NO_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


class ProviderError(Exception):
    """`outcome` is what the trace records: error, timeout, rate_limited or chaos."""

    def __init__(
        self,
        outcome: str,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.outcome, self.status, self.retry_after = outcome, status, retry_after

    @property
    def is_client_error(self) -> bool:
        """The provider is healthy but rejected this request."""
        return self.status in (400, 404, 413, 422)


def build_body(provider: Provider, model: Model, request: dict, stream: bool) -> dict:
    """The request as this provider wants it. Unknown fields are left out, not passed along."""
    body = {k: request[k] for k in provider.params if request.get(k) is not None}
    limit = request.get("max_completion_tokens") or request.get("max_tokens")
    if limit:
        body["max_tokens"] = limit
    messages = copy.deepcopy(request["messages"])
    if model.reasoning and "reasoning_effort" in provider.params:
        body.setdefault("reasoning_effort", provider.reasoning_effort)
    elif not model.reasoning:
        body.pop("reasoning_effort", None)

    choice = request.get("tool_choice")
    if choice == "none":
        body.pop("tools", None)
        body.pop("tool_choice", None)
    elif "tool_choice" not in provider.params and isinstance(choice, dict) and "tools" in body:
        # This provider can't be told which tool to call, so only offer that one.
        wanted = (choice.get("function") or {}).get("name")
        named = [t for t in body["tools"] if (t.get("function") or {}).get("name") == wanted]
        body["tools"] = named or body["tools"]

    fmt = body.get("response_format")
    if isinstance(fmt, dict) and fmt.get("type") == "json_schema":
        blocked = "tools" in body and not provider.schema_with_tools
        if blocked or not model.json_schema:
            schema = orjson.dumps(fmt["json_schema"].get("schema", {})).decode()
            messages.append(
                {
                    "role": "system",
                    "content": f"Reply only with JSON matching this schema: {schema}",
                }
            )
            body.pop("response_format")
            if not blocked:
                body["response_format"] = {"type": "json_object"}

    for m in messages:
        if m.get("role") == "developer":
            m["role"] = "system"
        if not provider.keep_extra_content:
            m.pop("extra_content", None)  # Gemini signs plain answers too
        for call in m.get("tool_calls") or []:
            if not provider.keep_extra_content:
                call.pop("extra_content", None)
        if provider.keep_extra_content and m.get("tool_calls"):
            m["tool_calls"][0].setdefault("extra_content", GEMINI_NO_SIGNATURE)

    body |= {"model": model.name, "messages": messages, "stream": stream}
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def read_usage(usage: dict | None) -> tuple[int, int] | None:
    """Prompt and completion tokens as billed. Gemini leaves thinking tokens out of
    completion_tokens but counts them in total_tokens, and charges them as output."""
    if not usage or usage.get("prompt_tokens") is None:
        return None
    prompt = usage["prompt_tokens"]
    completion = usage.get("completion_tokens") or 0
    return prompt, max(completion, (usage.get("total_tokens") or 0) - prompt)


class ProviderClient:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    def _post(self, provider: Provider, body: dict, timeout: aiohttp.ClientTimeout):
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        return self.session.post(
            f"{provider.base_url}/chat/completions",
            data=orjson.dumps(body),
            headers=headers,
            timeout=timeout,
            **proxy_for(provider.base_url),
        )

    async def complete(self, provider: Provider, body: dict) -> dict:
        timeout = aiohttp.ClientTimeout(total=provider.timeout_s, connect=5)
        try:
            async with self._post(provider, body, timeout) as r:
                if r.status != 200:
                    raise await _http_error(r)
                answer = orjson.loads(await r.read())
        except TimeoutError:
            raise ProviderError("timeout", f"no answer in {provider.timeout_s} s") from None
        except (aiohttp.ClientError, OSError, orjson.JSONDecodeError) as e:
            raise ProviderError("error", f"connection failed: {type(e).__name__}") from None
        if not isinstance(answer, dict) or not answer.get("choices"):
            raise ProviderError("error", "the answer has no choices", 502)
        return answer

    async def stream(self, provider: Provider, body: dict) -> AsyncIterator[dict[str, Any]]:
        """Yields parsed chunks. Raises ProviderError if the stream breaks or ends early."""
        timeout = aiohttp.ClientTimeout(total=None, connect=5, sock_read=provider.timeout_s)
        waiting = True
        try:
            async with asyncio.timeout(provider.first_token_s) as first_token:
                async with self._post(provider, body, timeout) as r:
                    if r.status != 200:
                        raise await _http_error(r)
                    finished = False
                    async for line in r.content:
                        if not line.startswith(b"data:"):
                            continue
                        data = line[5:].strip()
                        if data == b"[DONE]":
                            return
                        chunk = orjson.loads(data)
                        if chunk.get("error"):
                            raise ProviderError("error", _message(chunk), 502)
                        if waiting:
                            waiting = False
                            first_token.reschedule(None)
                        finished = finished or any(
                            c.get("finish_reason") for c in chunk.get("choices") or []
                        )
                        yield chunk
                    if not finished:
                        raise ProviderError("error", "the stream ended early", 502)
        except TimeoutError:
            raise ProviderError("timeout", "the stream stalled") from None
        except (aiohttp.ClientError, OSError, ValueError) as e:
            raise ProviderError("error", f"the stream broke: {type(e).__name__}") from None


def _message(body: Any) -> str:
    if isinstance(body, list) and body:  # Gemini wraps errors in a list
        body = body[0]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        parts = [error.get("code"), error.get("message")]
        return ": ".join(str(p) for p in parts if p)[:500]
    return str(error or "unknown error")[:500]


async def _http_error(r: aiohttp.ClientResponse) -> ProviderError:
    raw = await r.content.read(20_000)
    try:
        message = _message(orjson.loads(raw))
    except orjson.JSONDecodeError:
        message = "unreadable error body"
    retry_after = None
    try:
        retry_after = float(r.headers.get("Retry-After", ""))
    except ValueError:
        pass
    outcome = "rate_limited" if r.status == 429 else "error"
    return ProviderError(outcome, f"HTTP {r.status}: {message}", r.status, retry_after)
