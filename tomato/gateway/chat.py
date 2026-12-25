"""POST /v1/chat/completions, from the parsed request to the last byte."""

import asyncio
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import orjson
import redis.asyncio as aioredis
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from tomato.common.budget import Admission, Limiter
from tomato.common.pii import Redactor, redact
from tomato.common.registry import Model, Registry
from tomato.common.settings import Settings

from .cache import Lookup, SemanticCache, prepare
from .errors import GatewayError, bad_request, internal_error
from .experiments import Assignment, assign
from .guardrails import OutputSchema, TopicGuard
from .providers import ProviderError, read_usage
from .routing import Executor, Plan, Router, Run, estimate_tokens
from .teams import Team, TeamStore, TeamsUnavailable
from .traces import TraceEmitter

log = logging.getLogger("tomato.gateway")

MAX_BODY = 10 * 1024 * 1024
PREVIEW = 2000
STATUS_OF = {
    "blocked_topic": "blocked",
    "rate_limit_exceeded": "rate_limited",
    "budget_exceeded": "budget_exceeded",
}


@dataclass
class Call:
    """Everything known about one request while it is being served."""

    team: Team
    headers_in: Any
    trace_id: str = field(default_factory=lambda: f"tr_{uuid.uuid4().hex}")
    started: float = field(default_factory=time.monotonic)
    ts: datetime = field(default_factory=lambda: datetime.now(UTC))
    body: dict = field(default_factory=dict)
    run: Run = field(default_factory=Run)
    plan: Plan | None = None
    admission: Admission | None = None
    redactor: Redactor = field(default_factory=Redactor)
    lookup: Lookup | None = None
    cache: str = "off"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_estimated: bool = False
    cost: int = 0
    guard_s: float = 0.0
    ttft_ms: float | None = None
    blocked_topic: str | None = None
    schema_repaired: bool = False
    request_preview: str = ""
    assignment: Assignment | None = None
    tags: dict = field(default_factory=dict)
    settled: bool = False

    @property
    def kind(self) -> str:
        return "eval" if self.headers_in.get("x-tomato-kind", "") == "eval" else "request"

    @property
    def in_experiments(self) -> bool:
        """Evals and chaos tests would distort what an experiment measures."""
        return self.kind == "request" and not self.run.chaos

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.started) * 1000

    def headers(self) -> dict[str, str]:
        h = {
            "X-Tomato-Trace-Id": self.trace_id,
            "X-Tomato-Cache": self.cache,
            "X-Tomato-Fallback": str(self.run.fallback).lower(),
        }
        if self.run.model:
            h["X-Tomato-Provider"] = self.run.model.provider
            h["X-Tomato-Model"] = self.run.model.name
        if self.schema_repaired:
            h["X-Tomato-Schema-Repaired"] = "true"
        if self.assignment:
            h["X-Tomato-Experiment"] = self.assignment.label
        if self.admission:
            h["X-RateLimit-Limit-Requests"] = str(self.team.rpm)
            h["X-RateLimit-Remaining-Requests"] = str(max(0, self.team.rpm - self.admission.used))
        return h


class ChatService:
    def __init__(
        self,
        settings: Settings,
        registry: Registry,
        teams: TeamStore,
        limiter: Limiter,
        cache: SemanticCache,
        guard: TopicGuard,
        router: Router,
        executor: Executor,
        traces: TraceEmitter,
    ):
        self.settings, self.registry, self.teams = settings, registry, teams
        self.limiter, self.cache, self.guard = limiter, cache, guard
        self.router, self.executor, self.traces = router, executor, traces
        self._background: set[asyncio.Task] = set()
        # Told about every request a model answered. Must return at once. See shadow.py.
        self.on_answer: Callable[[Call, dict], None] | None = None

    # --- entry point ---

    async def handle(self, request: Request) -> Response:
        try:
            team = await self.authenticate(request)
        except GatewayError as e:
            return e.response({})
        call = Call(team, request.headers)
        try:
            return await self._serve(call, await request.body())
        except GatewayError as e:
            await self._finish(call, STATUS_OF.get(e.code, "error"), e.status, e.code)
            return e.response(call.headers())
        except Exception as e:
            log.exception("request %s failed", call.trace_id)
            await self._finish(call, "error", 500, type(e).__name__)
            return internal_error().response(call.headers())

    async def authenticate(self, request: Request) -> Team:
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        try:
            known = scheme.lower() == "bearer" and key
            team = await self.teams.by_key(key.strip()) if known else None
        except TeamsUnavailable:
            raise GatewayError(
                503,
                "key_check_unavailable",
                "The API key can't be checked right now. Try again shortly.",
                "server_error",
                headers={"Retry-After": "5"},
            ) from None
        if not team:
            raise GatewayError(
                401,
                "invalid_api_key",
                "Missing, unknown or revoked API key. Send it as 'Authorization: Bearer <key>'.",
                "authentication_error",
            )
        return team

    async def _serve(self, call: Call, raw: bytes) -> Response:
        body = call.body = parse(raw)
        team = call.team
        schema = OutputSchema.of(body)
        self._read_chaos(call)
        call.plan = self.router.plan(team, body)
        if call.in_experiments:
            self._assign(call)
        if not call.plan.models:
            raise GatewayError(
                503, "all_providers_failed", "No model is available right now.", "server_error"
            )
        await self._admit(call)

        clean = call.redactor.messages(body["messages"])
        call.request_preview = preview(clean)
        if team.pii_redaction:
            body["messages"] = clean

        if team.blocked_topics:
            await self._check_topics(call, clean)

        if await self._from_cache(call):
            return self._respond_cached(call)
        if schema:
            answer = await self._complete_json(call, schema)
        elif body.get("stream"):
            return await self._stream(call)
        else:
            answer = await self._complete(call, call.plan, body)
        return await self._respond(call, answer)

    # --- before the provider ---

    def _read_chaos(self, call: Call) -> None:
        header = call.headers_in.get("x-tomato-chaos", "")
        if not header or not self.settings.eval_hooks:
            return
        names = re.findall(r"fail-provider\s*=\s*([^;]+)", header, re.I)
        wanted = {n.strip().strip("\"'<>").casefold() for part in names for n in part.split(",")}
        call.run.chaos = frozenset(n for n in self.registry.names if n.casefold() in wanted)
        call.run.scope = f"chaos:{call.team.id}"

    def _assign(self, call: Call) -> None:
        user = call.body.get("user")
        unit = call.headers_in.get("x-tomato-session") or user or call.trace_id
        call.plan, call.assignment = assign(call.team, call.plan, call.body, unit, self.registry)
        if call.assignment:
            call.tags |= call.assignment.tags

    async def _admit(self, call: Call) -> None:
        team = call.team
        prompt, output = estimate_tokens(call.body)
        try:
            admission = await self.limiter.admit(
                call.trace_id,
                team.id,
                team.key_id,
                team.rpm,
                team.budget_period,
                team.budget_micro_inr,
                team.budget_tokens,
                self.registry.cost_micro_inr(call.plan.models[0], prompt, output),
                prompt + output,
            )
        except (aioredis.RedisError, OSError) as e:
            # Limits need Redis. An outage there should not take every team down with it.
            log.error("limits unavailable, letting the request through: %s", type(e).__name__)
            return
        call.admission = admission
        if admission.outcome == "rate_limited":
            wait = max(1, -(-admission.retry_after_ms // 1000))
            raise GatewayError(
                429,
                "rate_limit_exceeded",
                f"Rate limit of {team.rpm} requests per minute reached. Try again in {wait} s.",
                "rate_limit_error",
                headers={"Retry-After": str(wait)},
            )
        if admission.outcome == "budget_exceeded":
            raise GatewayError(
                429,
                "budget_exceeded",
                f"Team '{team.name}' has used up its budget for this {team.budget_period}.",
                "insufficient_quota",
            )

    async def _check_topics(self, call: Call, messages: list[dict]) -> None:
        texts = [text_of(m) for m in messages if m.get("role") == "user"]

        async def judge(prompt: list[dict]) -> str | None:
            return await self._ask_judge(call, prompt)

        topic = await self.guard.check(texts, call.team.blocked_topics, judge)
        if topic:
            call.blocked_topic = topic
            raise GatewayError(
                400,
                "blocked_topic",
                f"This request is about '{topic}', which your team's policy blocks.",
                "policy_violation",
            )

    async def _ask_judge(self, call: Call, messages: list[dict]) -> str | None:
        """Uses the best model available. The platform pays for this, not the team."""
        body = {
            "model": "best",
            "messages": messages,
            "temperature": 0,
            "max_tokens": 1024,
            "response_format": {"type": "json_object"},
        }
        ranked = self.router.rank("best", self.registry.models, body)
        judge = Call(call.team, {}, body=body, plan=Plan("guardrail", "best", ranked))
        judge.run = Run(chaos=call.run.chaos, scope=call.run.scope)
        judge.request_preview = preview(messages[1:])
        text = None
        try:
            answer = await self._complete(judge, judge.plan, body)
            text = text_of(answer["choices"][0]["message"])
            self._emit(judge, "ok", 200, None, text, kind="guardrail")
        except GatewayError as e:
            self._emit(judge, "error", e.status, e.code, None, kind="guardrail")
        call.guard_s += judge.run.provider_s
        return text

    async def _from_cache(self, call: Call) -> bool:
        if not call.team.cache_enabled:
            return False
        # A chaos test wants to see the fallback path, not a stored answer.
        if call.headers_in.get("x-tomato-cache", "").lower() == "bypass" or call.run.chaos:
            call.cache = "bypass"
            return False
        variant = call.assignment.label if call.assignment else ""
        call.lookup = prepare(call.team, call.body, bool(call.redactor.counts), variant)
        if not call.lookup:
            call.cache = "bypass"
            return False
        hit = await self.cache.find(call.team, call.lookup)
        call.cache = "hit" if hit else "miss"
        return hit

    # --- calling models ---

    async def _complete(self, call: Call, plan: Plan, body: dict) -> dict:
        before = time.monotonic()
        answer = await self.executor.complete(plan, body, call.run)
        ms = (time.monotonic() - before) * 1000
        text = text_of(answer["choices"][0].get("message") or {})
        tokens = self._charge(call, call.run.model, answer.get("usage"), text)
        await self._observe(call.run.model, ms, ms, tokens)
        return answer

    async def _complete_json(self, call: Call, schema: OutputSchema) -> dict:
        """Checks the answer against the schema, and asks once for a corrected one."""
        body = {**call.body, "stream": False}
        answer = await self._complete(call, call.plan, body)
        for attempt in (1, 2):
            message = answer["choices"][0]["message"]
            if message.get("tool_calls"):
                return answer
            text, problem = schema.check(text_of(message))
            if problem is None:
                message["content"] = text
                call.schema_repaired = attempt == 2
                return answer
            if attempt == 1:
                retry = {
                    **body,
                    "messages": body["messages"] + schema.repair_messages(text, problem),
                }
                same_first = [call.run.model] + [m for m in call.plan.models if m != call.run.model]
                plan = Plan(call.plan.route, call.plan.policy, same_first)
                answer = await self._complete(call, plan, retry)
        raise GatewayError(
            422,
            "schema_validation_failed",
            f"The model's answer did not match the schema, even after one repair: {problem}",
            "invalid_response_error",
        )

    def _charge(self, call: Call, model: Model, usage: dict | None, text: str) -> int:
        tokens = read_usage(usage)
        if tokens is None:
            call.usage_estimated = True
            tokens = estimate_tokens(call.body)[0], max(1, len(text) // 4)
        call.prompt_tokens += tokens[0]
        call.completion_tokens += tokens[1]
        call.cost += self.registry.cost_micro_inr(model, *tokens)
        return tokens[1]

    async def _observe(self, model: Model, ttft: float, total: float, tokens: int) -> None:
        try:
            await self.router.observe(model, ttft, total, tokens)
        except (aioredis.RedisError, OSError):
            pass

    # --- answering ---

    async def _respond(self, call: Call, answer: dict) -> Response:
        choice = answer["choices"][0]
        message = choice.setdefault("message", {})
        message.setdefault("role", "assistant")
        message.setdefault("content", None)
        if message.get("tool_calls") and choice.get("finish_reason") in (None, "stop"):
            choice["finish_reason"] = "tool_calls"
        text = text_of(message)
        result = {
            **answer,
            "id": f"chatcmpl-{call.trace_id[3:]}",
            "object": "chat.completion",
            "created": int(call.ts.timestamp()),
            "model": call.run.model.name,
            "usage": usage_json(call),
        }
        await self._finish(call, "ok", 200, None, text or _tool_text(message))
        self._remember(call, choice, text)
        self._answered(call, message)
        if call.body.get("stream"):
            return self._replay(call, message, choice.get("finish_reason") or "stop")
        return Response(orjson.dumps(result), 200, call.headers(), "application/json")

    def _respond_cached(self, call: Call) -> Response:
        """Usage describes the stored answer. The team is charged nothing for it."""
        stored = call.lookup.response
        message = {"role": "assistant", "content": stored["content"]}
        self._spawn(self._finish(call, "ok", 200, None, stored["content"]))
        if call.body.get("stream"):
            return self._replay(call, message, stored["finish_reason"], stored)
        result = {
            "id": f"chatcmpl-{call.trace_id[3:]}",
            "object": "chat.completion",
            "created": int(call.ts.timestamp()),
            "model": stored["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": stored["finish_reason"]}],
            "usage": stored["usage"],
        }
        return Response(orjson.dumps(result), 200, call.headers(), "application/json")

    def _remember(self, call: Call, choice: dict, text: str) -> None:
        # An answer from a fallback model may be worse than what this route promises.
        if (
            call.cache == "miss"
            and text
            and choice.get("finish_reason") == "stop"
            and not (choice.get("message") or {}).get("tool_calls")
            and not call.run.fallback
        ):
            stored = {
                "content": text,
                "finish_reason": "stop",
                "model": call.run.model.name,
                "usage": usage_json(call),
            }
            self._spawn(self.cache.store(call.team, call.lookup, stored, call.cost))

    async def _stream(self, call: Call) -> Response:
        held, chunks = await self.executor.open_stream(call.plan, call.body, call.run)
        call.ttft_ms = call.elapsed_ms()
        return sse(call, self._relay(call, held, chunks))

    async def _relay(
        self, call: Call, held: list[dict], chunks: AsyncIterator[dict]
    ) -> AsyncIterator[bytes]:
        frame = Frame(call, call.run.model.name)
        opened = time.monotonic()
        first_ms = call.run.attempts[-1]["ms"]
        text: list[str] = []
        usage, finish, has_tools = None, None, False
        try:
            try:
                for chunk in held:
                    usage = chunk.get("usage") or usage
                    out, finish, has_tools = frame.convert(chunk, text, finish, has_tools)
                    if out:
                        yield out
                while True:
                    waiting = time.monotonic()
                    chunk = await anext(chunks, None)
                    call.run.provider_s += time.monotonic() - waiting
                    if chunk is None:
                        break
                    usage = chunk.get("usage") or usage
                    out, finish, has_tools = frame.convert(chunk, text, finish, has_tools)
                    if out:
                        yield out
            except ProviderError as e:
                # Part of the answer is out, so another model can't take over. Say so clearly.
                call.run.attempts[-1] |= {"outcome": e.outcome, "error": str(e)}
                await self.executor.record_failure(call.run.model)
                self._charge(call, call.run.model, usage, "".join(text))
                await self._finish(call, "error", 502, "stream_interrupted", "".join(text))
                error = GatewayError(
                    502, "stream_interrupted", "The provider's stream broke off.", "server_error"
                )
                yield b"data: " + orjson.dumps(error.body) + b"\n\n"
                return

            tokens = self._charge(call, call.run.model, usage, "".join(text))
            total_ms = first_ms + (time.monotonic() - opened) * 1000
            await self._observe(call.run.model, first_ms, total_ms, tokens)
            # Settled before the last byte, so the next request sees the right budget.
            await self._finish(call, "ok", 200, None, "".join(text) or "(tool call)")
            choice = {"finish_reason": finish, "message": {"tool_calls": has_tools}}
            self._remember(call, choice, "".join(text))
            if wants_usage(call.body):
                yield frame.usage(usage_json(call))
            yield b"data: [DONE]\n\n"
            self._answered(call, {"content": "".join(text), "tool_calls": has_tools})
        finally:
            if not call.settled:  # the client went away
                self._charge(call, call.run.model, usage, "".join(text))
                self._spawn(self._finish(call, "cancelled", 499, None, "".join(text)))
            self._spawn(chunks.aclose())

    def _replay(
        self, call: Call, message: dict, finish: str, stored: dict | None = None
    ) -> Response:
        """Sends a finished answer to a client that asked for a stream."""
        frame = Frame(call, stored["model"] if stored else call.run.model.name)
        usage = stored["usage"] if stored else usage_json(call)

        async def events() -> AsyncIterator[bytes]:
            yield frame.delta({"role": "assistant", "content": ""})
            if message.get("tool_calls"):
                calls = [{"index": i, **c} for i, c in enumerate(message["tool_calls"])]
                yield frame.delta({"tool_calls": calls})
            for piece in re.findall(r".{1,60}(?:\s|$)|.{1,60}", message.get("content") or "", re.S):
                yield frame.delta({"content": piece})
            yield frame.delta({}, finish)
            if wants_usage(call.body):
                yield frame.usage(usage)
            yield b"data: [DONE]\n\n"

        return sse(call, events())

    # --- after the answer ---

    async def _finish(
        self, call: Call, status: str, http_status: int, code: str | None, text: str | None = None
    ) -> None:
        """Settles the budget and emits the trace. Safe to call twice."""
        if call.settled:
            return
        call.settled = True
        if call.admission and call.admission.outcome == "ok":
            tokens = call.prompt_tokens + call.completion_tokens
            try:
                await self.limiter.settle(call.admission, call.cost, tokens)
            except (aioredis.RedisError, OSError) as e:
                log.error("could not settle %s: %s", call.trace_id, type(e).__name__)
        self._emit(call, status, http_status, code, text)

    def _answered(self, call: Call, message: dict) -> None:
        if not self.on_answer:
            return
        try:
            self.on_answer(call, message)
        except Exception:
            log.exception("could not hand over %s", call.trace_id)

    def _emit(
        self,
        call: Call,
        status: str,
        http_status: int,
        code: str | None,
        text: str | None,
        kind: str | None = None,
    ) -> None:
        latency = call.elapsed_ms()
        waited = (call.run.provider_s + call.guard_s) * 1000
        if call.ttft_ms is None:
            overhead = latency - waited
        else:
            overhead = call.ttft_ms - call.guard_s * 1000 - sum(a["ms"] for a in call.run.attempts)
        prompt = re.fullmatch(
            r"([\w.\-]{1,100})@v?(\d{1,9})", call.headers_in.get("x-tomato-prompt", "").strip()
        )
        session = call.headers_in.get("x-tomato-session")
        self.traces.emit(
            {
                "trace_id": call.trace_id,
                "kind": kind or call.kind,
                "ts": call.ts.isoformat(),
                "team_id": call.team.id,
                "key_id": call.team.key_id,
                "route": call.plan.route if call.plan else "none",
                "policy": call.plan.policy if call.plan else None,
                "requested_model": redact(str(call.body.get("model", "")))[:200],
                "provider": call.run.model.provider if call.run.model else None,
                "model": call.run.model.name if call.run.model else None,
                "status": status,
                "http_status": http_status,
                "error_code": code,
                "stream": bool(call.body.get("stream")),
                "prompt_tokens": call.prompt_tokens,
                "completion_tokens": call.completion_tokens,
                "total_tokens": call.prompt_tokens + call.completion_tokens,
                "usage_estimated": call.usage_estimated,
                "cost_micro_inr": call.cost,
                "saved_micro_inr": call.lookup.saved_micro_inr if call.cache == "hit" else 0,
                "latency_ms": round(latency, 2),
                "ttft_ms": round(call.ttft_ms, 2) if call.ttft_ms is not None else None,
                "provider_ms": round(waited, 2),
                "overhead_ms": round(max(0.0, overhead), 2),
                "cache": call.cache,
                "cache_similarity": call.lookup.similarity if call.lookup else None,
                "fallback": call.run.fallback,
                "attempts": call.run.attempts,
                "pii": call.redactor.found,
                "blocked_topic": call.blocked_topic,
                "schema_repaired": call.schema_repaired,
                "prompt_name": prompt[1] if prompt else None,
                "prompt_version": int(prompt[2]) if prompt and int(prompt[2]) < 2**31 else None,
                "session_id": redact(session)[:200] if session else None,
                "request_preview": call.request_preview,
                "response_preview": redact(text)[:PREVIEW] if text else None,
                "tags": call.tags,
            }
        )

    def _spawn(self, work) -> None:
        task = asyncio.ensure_future(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def drain(self) -> None:
        if self._background:
            await asyncio.wait(self._background, timeout=5)


class Frame:
    """Builds the chunks a client sees."""

    def __init__(self, call: Call, model: str):
        self.base = {
            "id": f"chatcmpl-{call.trace_id[3:]}",
            "object": "chat.completion.chunk",
            "created": int(call.ts.timestamp()),
            "model": model,
        }
        self._null_usage = {"usage": None} if wants_usage(call.body) else {}

    def _encode(self, data: dict) -> bytes:
        return b"data: " + orjson.dumps({**self.base, **data}) + b"\n\n"

    def delta(self, delta: dict, finish: str | None = None) -> bytes:
        choice = {"index": 0, "delta": delta, "finish_reason": finish}
        return self._encode({"choices": [choice], **self._null_usage})

    def usage(self, usage: dict) -> bytes:
        return self._encode({"choices": [], "usage": usage})

    def convert(
        self, chunk: dict, text: list[str], finish: str | None, has_tools: bool
    ) -> tuple[bytes | None, str | None, bool]:
        choices = chunk.get("choices") or []
        if not choices:
            return None, finish, has_tools
        choice = choices[0]
        delta = choice.get("delta") or {}
        if isinstance(delta.get("content"), str):
            text.append(delta["content"])
        if delta.get("tool_calls"):
            has_tools = True
            for i, c in enumerate(delta["tool_calls"]):
                c.setdefault("index", i)
        reason = choice.get("finish_reason")
        if reason == "stop" and has_tools:  # OpenAI clients look for tool_calls here
            reason = "tool_calls"
        return self.delta(delta, reason), reason or finish, has_tools


# --- helpers ---


def sse(call: Call, events: AsyncIterator[bytes]) -> StreamingResponse:
    headers = {**call.headers(), "Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(events, 200, headers, "text/event-stream")


def parse(raw: bytes) -> dict:
    if len(raw) > MAX_BODY:
        raise GatewayError(413, "request_too_large", "The request body is over 10 MB.")
    try:
        body = orjson.loads(raw)
    except orjson.JSONDecodeError:
        raise bad_request("The body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise bad_request("The body must be a JSON object.")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise bad_request("messages must be a non-empty array.", "messages")
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or not isinstance(m.get("role"), str):
            raise bad_request(f"messages[{i}] needs a role.", "messages")
        content = m.get("content")
        parts_ok = isinstance(content, list) and all(isinstance(p, dict) for p in content)
        if not (content is None or isinstance(content, str) or parts_ok):
            raise bad_request(f"messages[{i}].content is not text or parts.", "messages")
        calls = m.get("tool_calls")
        if calls is not None and not (
            isinstance(calls, list)
            and all(isinstance(c, dict) and isinstance(c.get("function"), dict) for c in calls)
        ):
            raise bad_request(f"messages[{i}].tool_calls is malformed.", "messages")
    body["model"] = body.get("model") or "auto"
    if not isinstance(body["model"], str):
        raise bad_request("model must be a string.", "model")
    tools = body.get("tools")
    if tools is not None and not (
        isinstance(tools, list) and all(isinstance(t, dict) for t in tools)
    ):
        raise bad_request("tools must be an array of objects.", "tools")
    if not tools:
        body.pop("tools", None)
        body.pop("tool_choice", None)
    for name in ("max_tokens", "max_completion_tokens"):
        value = body.get(name)
        if value is not None and (not isinstance(value, int) or value < 1):
            raise bad_request(f"{name} must be a positive integer.", name)
    if body.get("n") not in (None, 1):
        raise bad_request("Only n = 1 is supported.", "n")
    return body


def text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "\n".join(p["text"] for p in content if isinstance(p.get("text"), str))
    return content or ""


def preview(messages: list[dict], limit: int = PREVIEW) -> str:
    """The end of the conversation, which is what someone reading a trace needs."""
    lines = [f"{m['role']}: {text_of(m) or _tool_text(m)}" for m in messages]
    return "\n".join(lines)[-limit:]


def _tool_text(message: dict) -> str:
    calls = [c.get("function") or {} for c in message.get("tool_calls") or []]
    return ", ".join(f"{f.get('name')}({redact(str(f.get('arguments', '')))})" for f in calls)


def usage_json(call: Call) -> dict:
    return {
        "prompt_tokens": call.prompt_tokens,
        "completion_tokens": call.completion_tokens,
        "total_tokens": call.prompt_tokens + call.completion_tokens,
    }


def wants_usage(body: dict) -> bool:
    return bool((body.get("stream_options") or {}).get("include_usage"))
