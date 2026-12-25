"""Fake OpenAI-compatible providers: uvicorn tomato.mockllm.app:app --port 9100

/{provider}/v1/chat/completions answers predictably. A test steers it in two ways:

- POST /{provider}/control with {"fail": 503, "times": 2, "retry_after": 1, "delay_s": 0,
  "cut_after": 3, "omit_usage": true} changes how that provider behaves. {"script": [...]} is a
  list of assistant messages to answer with, in order, for a whole conversation.
- Words in the last message pick the answer: `json-bad-once`, `json-bad-always`, `use-tool`,
  `long`. Anything else is echoed back.

GET /{provider}/calls returns the request bodies it received, to check what left the gateway.
"""

import asyncio
import json
import re
from collections import defaultdict

import orjson
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="Mock LLM providers")
control: dict[str, dict] = defaultdict(dict)
calls: dict[str, list] = defaultdict(list)


@app.post("/reset")
async def reset():
    control.clear()
    calls.clear()


@app.post("/{provider}/control")
async def set_control(provider: str, request: Request):
    control[provider] = await request.json()


@app.get("/{provider}/calls")
async def get_calls(provider: str):
    return calls[provider]


def _text(message: dict) -> str:
    content = message.get("content") or ""
    if isinstance(content, list):
        content = " ".join(p.get("text", "") for p in content)
    return content


def _tokens(text: str) -> int:
    return max(1, len(text.split()))


def _sample(schema: dict):
    """The smallest value that fits a simple JSON schema."""
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        return {k: _sample(v) for k, v in schema.get("properties", {}).items()}
    if kind == "array":
        return [_sample(schema.get("items", {}))]
    return {"integer": 1, "number": 1.5, "boolean": True, "null": None}.get(kind, "text")


def _answer(body: dict) -> tuple[str | None, list | None]:
    messages = body["messages"]
    everything = " ".join(_text(m) for m in messages)
    last = _text(messages[-1])
    if "topic-policy-check" in everything:
        blocked = re.search(r"\b(vote|election|party|parliament)\b", last, re.I)
        return json.dumps(
            {"blocked": bool(blocked), "topic": "politics" if blocked else None}
        ), None
    if body.get("tools") and "use-tool" in last:
        name = body["tools"][0]["function"]["name"]
        args = json.dumps({"order_id": "TMT-1001"})
        call = {"id": "call_1", "type": "function", "function": {"name": name, "arguments": args}}
        return None, [call]
    schema = (body.get("response_format") or {}).get("json_schema", {}).get("schema")
    if schema:
        repairing = "did not match the required JSON" in last
        if "json-bad-always" in everything or ("json-bad-once" in everything and not repairing):
            return "Sure! Here you go: {not json", None
        return json.dumps(_sample(schema)), None
    if "long" in last.split():
        return " ".join(f"word{i}" for i in range(200)), None
    return f"echo: {last}", None


@app.post("/{provider}/v1/chat/completions")
async def chat(provider: str, request: Request):
    body = orjson.loads(await request.body())
    calls[provider].append(body)
    del calls[provider][:-200]
    c = control[provider]
    if c.get("delay_s"):
        await asyncio.sleep(c["delay_s"])
    if c.get("fail") and c.get("times", 1) != 0:
        if "times" in c:
            c["times"] -= 1
        headers = {"Retry-After": str(c["retry_after"])} if "retry_after" in c else {}
        error = {"error": {"message": f"{provider} is failing on request"}}
        return JSONResponse(error, c["fail"], headers)

    if c.get("script"):
        scripted = c["script"].pop(0)
        text, tool_calls = scripted.get("content"), scripted.get("tool_calls")
    else:
        text, tool_calls = _answer(body)
    prompt = sum(_tokens(_text(m)) for m in body["messages"])
    completion = _tokens(text or "tool call")
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    base = {"id": "mock-1", "created": 1_700_000_000, "model": body["model"]}
    finish = "tool_calls" if tool_calls else "stop"
    if not body.get("stream"):
        message = {"role": "assistant", "content": text}
        if tool_calls:
            message["tool_calls"] = tool_calls
        choice = {"index": 0, "message": message, "finish_reason": finish}
        full = {**base, "object": "chat.completion", "choices": [choice], "usage": usage}
        if c.get("omit_usage"):
            del full["usage"]
        return full

    async def events():
        def chunk(delta: dict, finish_reason=None, **extra) -> bytes:
            choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
            data = {**base, "object": "chat.completion.chunk", "choices": [choice], **extra}
            return b"data: " + orjson.dumps(data) + b"\n\n"

        yield chunk({"role": "assistant", "content": ""})
        if tool_calls:
            for i, call in enumerate(tool_calls):
                yield chunk({"tool_calls": [{"index": i, **call}]})
        else:
            for i, piece in enumerate(re.findall(r"\s*\S+", text)):
                if i == c.get("cut_after"):
                    raise ConnectionError("cut on request")
                if c.get("token_delay_s"):
                    await asyncio.sleep(c["token_delay_s"])
                yield chunk({"content": piece})
        yield chunk({}, finish)
        if (body.get("stream_options") or {}).get("include_usage") and not c.get("omit_usage"):
            last = {**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}
            yield b"data: " + orjson.dumps(last) + b"\n\n"
        yield b"data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
