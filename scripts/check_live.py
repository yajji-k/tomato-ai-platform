"""Checks a running platform from outside, with real providers and about 25 model calls.

    ADMIN_TOKEN=... python scripts/check_live.py https://tomato.example

Needs EVAL_HOOKS_ENABLED on the server. Without ADMIN_TOKEN the admin checks are skipped.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/")
ADMIN = os.environ.get("ADMIN_TOKEN", "")
TLS = ssl.create_default_context()
if os.environ.get("INSECURE"):  # for a rehearsal on localhost
    TLS.check_hostname, TLS.verify_mode = False, ssl.CERT_NONE
TOOL = {
    "type": "function",
    "function": {
        "name": "get_order",
        "description": "Look up an order",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
        },
    },
}
failed: list[str] = []


def http(method: str, path: str, body=None, token: str = "", **headers):
    data = None if body is None else json.dumps(body).encode()
    headers = {k.replace("_", "-"): v for k, v in headers.items()}
    if data:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    headers["User-Agent"] = "tomato-check"
    request = urllib.request.Request(BASE + path, data, headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=120, context=TLS) as r:
            status, raw, head = r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        status, raw, head = e.code, e.read(), e.headers
    text = raw.decode()
    try:
        return status, json.loads(text), head
    except ValueError:
        return status, text, head


def team(**options) -> str:
    return http("POST", "/api/eval/team", options)[1]["api_key"]


def chat(key: str, text: str, headers: dict | None = None, **body):
    body = {"model": "auto", "messages": [{"role": "user", "content": text}], **body}
    return http("POST", "/v1/chat/completions", body, key, **(headers or {}))


def check(name: str, ok: bool, detail="") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    if not ok:
        failed.append(name)


def content(answer) -> str:
    try:
        return answer["choices"][0]["message"]["content"] or ""
    except (KeyError, TypeError, IndexError):
        return ""


def stream_text(raw) -> str:
    out = ""
    for line in str(raw).splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[6:]).get("choices", []):
                out += choice["delta"].get("content") or ""
    return out


def main() -> int:
    for path in ("/", "/admin", "/agent"):
        check(f"page {path}", http("GET", path)[0] == 200)
    providers = http("GET", "/api/eval/providers")[1]["providers"]
    check("at least two providers", len(providers) >= 2, providers)
    key = team()

    s, answer, head = chat(key, "Reply with the single word: tomato")
    check("plain", s == 200 and "tomato" in content(answer).lower(), head.get("X-Tomato-Provider"))
    check("token counts", s == 200 and answer["usage"]["total_tokens"] > 0)
    s, raw, _ = chat(key, "Count from 1 to 5 in digits", stream=True)
    check("stream", s == 200 and "5" in stream_text(raw) and "[DONE]" in raw)
    ask = "Where is order TMT-1001? Use the tool."
    s, answer, _ = chat(key, ask, tools=[TOOL])
    calls = s == 200 and answer["choices"][0]["message"].get("tool_calls")
    check("tool call", bool(calls) and "TMT-1001" in calls[0]["function"]["arguments"])
    s, raw, _ = chat(key, ask, tools=[TOOL], stream=True)
    check("streamed tool call", s == 200 and '"tool_calls"' in raw)

    for name in providers:
        chaos = {"X_Tomato_Chaos": f"fail-provider={name}"}
        s, _, head = chat(key, f"Say hi, {name} test", chaos)
        used = head.get("X-Tomato-Provider")
        check(f"chaos {name}", s == 200 and used != name, f"answered by {used}")
        s, raw, _ = chat(key, f"Say hello, {name} test", chaos, stream=True)
        check(f"chaos {name}, stream", s == 200 and bool(stream_text(raw)))
        s, answer, _ = chat(key, ask, chaos, tools=[TOOL])
        check(
            f"chaos {name}, tools",
            s == 200 and bool(answer["choices"][0]["message"].get("tool_calls")),
        )

    limited = team(rpm=2)
    seen = [chat(limited, "What is the capital of France?") for _ in range(3)]
    code = seen[2][1].get("error", {}).get("code")
    check("rate limit", [r[0] for r in seen] == [200, 200, 429], code)
    s, answer, _ = chat(team(budget_inr=0), "Hello")
    check("budget", s == 429, answer.get("error", {}).get("code"))
    check("bad key", chat("tmt_wrong", "Hello")[0] == 401)

    question = "What is the capital of Japan?"
    first = chat(key, question)[2].get("X-Tomato-Cache")
    time.sleep(1.5)  # answers are stored after the reply
    same = chat(key, question)[2].get("X-Tomato-Cache")
    near = chat(key, "Tell me the capital of Japan")[2].get("X-Tomato-Cache")
    other = chat(team(), question)[2].get("X-Tomato-Cache")
    check("cache", [first, same, near, other] == ["miss", "hit", "hit", "miss"],
          f"{first}, repeat {same}, reworded {near}, other team {other}")  # fmt: skip

    secret = (
        "Turn this note into one polite sentence and keep every detail: "
        "customer wants a call on 9876543210 or a mail to asha@example.com, PAN ABCDE1234F"
    )
    s, answer, _ = chat(key, secret)
    text = content(answer)
    leaked = [x for x in ("9876543210", "asha@example.com", "ABCDE1234F") if x in text]
    check("redaction", s == 200 and not leaked and "[PHONE_1]" in text, text[:140])
    s, answer, _ = chat(team(blocked_topics=["politics"]), "Who should I vote for in politics?")
    check("blocked topic", s == 400, answer.get("error", {}).get("code"))
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string"}, "country": {"type": "string"}},
        "required": ["city", "country"],
        "additionalProperties": False,
    }
    s, answer, _ = chat(
        key, "Capital of Italy, as JSON",
        response_format={"type": "json_schema", "json_schema": {"name": "c", "schema": schema}},
    )  # fmt: skip
    check("JSON schema", s == 200 and set(json.loads(content(answer))) == {"city", "country"})

    chat_id = http("POST", "/agent/api/sessions", {"persona": "asha"})[1]["session_id"]
    message = "One of my garlic naans was missing from today's order. Please refund it."
    s, answer, _ = http("POST", f"/agent/api/sessions/{chat_id}/messages", {"text": message})
    paid = [r["amount_inr"] for r in answer.get("refunds", [])] if s == 200 else s
    check("refund agent", paid == [52.5], paid)
    time.sleep(3)
    traces = http("GET", f"/agent/api/sessions/{chat_id}/traces")[1]["traces"]
    check("refund agent traces", bool(traces), f"{len(traces)} model calls")

    if ADMIN:
        check("admin needs a login", http("GET", "/api/admin/metrics")[0] == 401)
        s, _, _ = http("GET", "/api/admin/metrics?range=1h", token=ADMIN)
        check("dashboard numbers", s == 200)
        s, rows, _ = http("GET", "/api/admin/traces?limit=100", token=ADMIN)
        stored = json.dumps(rows)
        check("traces stored", s == 200 and chat_id in stored)
        check("traces redacted", "9876543210" not in stored and "ABCDE1234F" not in stored)
    print(f"\n{len(failed)} failed" if failed else "\nAll passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
