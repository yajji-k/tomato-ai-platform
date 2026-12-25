"""Measures what the gateway adds to a request, with 50 streams open at once.

Starts the real gateway, control plane and trace worker, plus a fake provider that stamps every
chunk with the time it was sent. All processes share this machine's clock, so provider time can be
taken out of each request exactly:

    overhead = (first token at the client - request sent) - (first token sent by the provider -
               request received by the provider)

It therefore includes the HTTP work on both sides, not only what the gateway can see itself.

    DATABASE_URL=... REDIS_URL=... uv run python scripts/load_test.py

The database needs pgvector. Nothing in it is deleted.
"""

import argparse
import asyncio
import itertools
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import aiohttp
import orjson
import uvloop

ROOT = Path(__file__).resolve().parents[1]
GATEWAY, CONTROL, PROVIDER = 18100, 18101, 19200
FIRST_TOKEN_S, TOKEN_S, TOKENS = 0.3, 0.02, 40

SUBJECTS = (
    "refunds invoices coupons deliveries ratings menus riders kitchens orders payments offers "
    "addresses tips taxes receipts allergies packaging subscriptions vouchers complaints"
).split()
ASKS = (
    "How do customers usually ask about {} in the app",
    "Write a short friendly note about {} for the help page",
    "Summarise the main reasons people contact us about {}",
    "Which problems with {} should a new support agent learn",
    "Give an example of a polite reply about {}",
)


# --- the fake provider ---


async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    def send(data: bytes) -> None:
        writer.write(b"%x\r\n%s\r\n" % (len(data), data))

    def chunk(delta: dict, finish: str | None = None, **extra) -> bytes:
        choice = {"index": 0, "delta": delta, "finish_reason": finish}
        return b"data: " + orjson.dumps({"id": "x", "choices": [choice], **extra}) + b"\n\n"

    try:
        while True:
            head = await reader.readuntil(b"\r\n\r\n")
            received = time.monotonic()
            length = next(
                int(line.split(b":")[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            await asyncio.sleep(FIRST_TOKEN_S)
            for i in range(TOKENS):
                if i:
                    await asyncio.sleep(TOKEN_S)
                now = time.monotonic()
                mark = f"{now - received:.6f}|{now:.6f} "
                send(chunk({"content": mark}))
            usage = {"prompt_tokens": 20, "completion_tokens": TOKENS, "total_tokens": TOKENS + 20}
            send(chunk({}, "stop", usage=usage) + b"data: [DONE]\n\n")
            writer.write(b"0\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionError):
        writer.close()


async def provide() -> None:
    server = await asyncio.start_server(answer, "127.0.0.1", PROVIDER, backlog=1024)
    await server.serve_forever()


# --- the client ---


class Result:
    __slots__ = ("cache", "first", "relay", "error")

    def __init__(self):
        self.cache, self.first, self.relay, self.error = "", 0.0, [], None


async def one(
    session: aiohttp.ClientSession, url: str, key: str, text: str, bypass: bool
) -> Result:
    result = Result()
    headers = {"Authorization": f"Bearer {key}"}
    if bypass:
        headers["X-Tomato-Cache"] = "bypass"
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": text}]}
    sent = time.monotonic()
    async with session.post(url, json=body, headers=headers) as r:
        if r.status != 200:
            result.error = f"HTTP {r.status}: {(await r.text())[:200]}"
            return result
        result.cache = r.headers.get("X-Tomato-Cache", "")
        done = False
        async for line in r.content:
            now = time.monotonic()
            if line.startswith(b"data: [DONE]"):
                done = True
            elif line.startswith(b"data: {"):
                choices = orjson.loads(line[6:]).get("choices")
                content = choices[0]["delta"].get("content") if choices else None
                if not content:
                    continue
                if result.cache == "hit":
                    result.first = result.first or (now - sent) * 1000
                    continue
                held, at = map(float, content.strip().split("|"))
                if not result.first:
                    result.first = (now - sent - held) * 1000
                else:
                    result.relay.append((now - at) * 1000)
        if not done or not result.first:
            result.error = "the stream ended early"
    return result


def percentile(values: list[float], p: float) -> float:
    ranked = sorted(values)
    return ranked[min(len(ranked) - 1, int(len(ranked) * p))]


def question(i: int) -> str:
    """A new question each time, close to earlier ones, so that every lookup has work to do."""
    a, b = SUBJECTS[i % 20], SUBJECTS[i // 20 % 20]
    return ASKS[i % 5].format(f"{a} and {b}") + f" for case {uuid.uuid4().hex[:6]}?"


async def burst(session, url, key, streams, rounds, texts, bypass) -> list[Result]:
    """Every stream starts at the same instant, then all finish before the next round."""
    results = []
    for _ in range(rounds):
        results += await asyncio.gather(
            *(one(session, url, key, next(texts), bypass) for _ in range(streams))
        )
        await asyncio.sleep(0.3)
    return results


async def steady(session, url, key, streams, seconds, texts, bypass) -> list[Result]:
    """Each stream starts a new request when its last one has ended, and at most one a second."""
    results, end = [], time.monotonic() + seconds

    async def stream(i: int) -> None:
        await asyncio.sleep(i / streams)  # spread out, as independent users are
        while time.monotonic() < end:
            started = time.monotonic()
            results.append(await one(session, url, key, next(texts), bypass))
            await asyncio.sleep(max(0, started + 1 - time.monotonic()))

    await asyncio.gather(*(stream(i) for i in range(streams)))
    return results


def report(name: str, results: list[Result]) -> bool:
    good = [r for r in results if not r.error]
    if errors := [r.error for r in results if r.error]:
        print(f"{name}: {len(errors)} failed, first: {errors[0]}")
    if not good:
        return False
    first = [r.first for r in good]
    relay = [x for r in good for x in r.relay]
    caches = {c: sum(r.cache == c for r in good) for c in {r.cache for r in good}}
    later = f"{percentile(relay, 0.95):.1f}" if relay else "-"
    numbers = " | ".join(f"{percentile(first, p):.1f}" for p in (0.5, 0.95, 0.99))
    seen = ", ".join(f"{k or 'none'} {v}" for k, v in sorted(caches.items()))
    print(f"| {name} | {len(good)} | {numbers} | {later} | {seen} |", flush=True)
    return not errors


async def new_team(session: aiohttp.ClientSession) -> str:
    limits = {"rpm": 1_000_000, "budget_inr": 1_000_000}
    async with session.post(f"http://127.0.0.1:{CONTROL}/api/eval/team", json=limits) as r:
        r.raise_for_status()
        return (await r.json())["api_key"]


async def ready(session: aiohttp.ClientSession, port: int) -> None:
    for _ in range(300):
        try:
            async with session.get(f"http://127.0.0.1:{port}/healthz") as r:
                if r.status == 200:
                    return
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(0.1)
    raise SystemExit(f"nothing answered on port {port}")


async def measure(streams: int, rounds: int, seconds: float) -> bool:
    connector = aiohttp.TCPConnector(
        limit=0, keepalive_timeout=3
    )  # uvicorn closes idle ones at 5 s
    async with aiohttp.ClientSession(connector=connector) as session:
        await ready(session, GATEWAY)
        await ready(session, CONTROL)
        gateway = f"http://127.0.0.1:{GATEWAY}/v1/chat/completions"
        direct = f"http://127.0.0.1:{PROVIDER}/v1/chat/completions"
        key = await new_team(session)
        texts = map(question, itertools.count())

        # Opens connections and puts answers in the cache for later lookups to compare with.
        await burst(session, gateway, key, streams, 2, texts, False)
        await burst(session, direct, key, streams, 1, texts, True)
        await asyncio.sleep(1)

        print("| Traffic | Requests | p50 ms | p95 ms | p99 ms | Later tokens, p95 ms | Cache |")
        print("|---|---|---|---|---|---|---|", flush=True)
        ok = True
        plans = [
            ("No gateway, burst", direct, texts, True),
            ("Burst, cache lookup misses", gateway, texts, False),
            ("Burst, cache bypassed", gateway, texts, True),
        ]
        for name, url, source, bypass in plans:
            ok &= report(name, await burst(session, url, key, streams, rounds, source, bypass))
        same = question(0)
        await one(session, gateway, key, same, False)
        await asyncio.sleep(0.5)
        repeated = itertools.repeat(same)
        ok &= report(
            "Burst, cache hits",
            await burst(session, gateway, key, streams, rounds, repeated, False),
        )
        plans = [
            ("No gateway, steady", direct, texts, True),
            ("Steady, cache lookup misses", gateway, texts, False),
            ("Steady, cache bypassed", gateway, texts, True),
        ]
        for name, url, source, bypass in plans:
            ok &= report(name, await steady(session, url, key, streams, seconds, source, bypass))
        # Stored questions asked again in other words, which only the semantic cache can answer.
        asked = [next(texts) for _ in range(streams * rounds)]
        await burst(session, gateway, key, streams, rounds, iter(asked), False)
        await asyncio.sleep(1)
        reworded = (f"Please, {q[0].lower()}{q[1:]}" for q in asked)
        results = await burst(session, gateway, key, streams, rounds, reworded, False)
        ok &= report("Burst, reworded questions", results)
        reworded = (f"Hi, {q[0].lower()}{q[1:]}" for q in itertools.cycle(asked))
        results = await steady(session, gateway, key, streams, seconds, reworded, False)
        ok &= report("Steady, reworded questions", results)
        return ok


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--streams", type=int, default=50)
    parser.add_argument("--rounds", type=int, default=8, help="bursts per kind of traffic")
    parser.add_argument("--seconds", type=float, default=10, help="length of each steady run")
    parser.add_argument("--workers", type=int, default=2, help="gateway processes")
    parser.add_argument("--provider", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.provider:
        uvloop.run(provide())
        return

    env = {
        **os.environ,
        "ADMIN_TOKEN": uuid.uuid4().hex,
        "EVAL_HOOKS_ENABLED": "true",
        "PROVIDERS_FILE": str(ROOT / "config" / "providers.mock.yaml"),
        "MOCK_LLM_URL": f"http://127.0.0.1:{PROVIDER}",
        "NO_PROXY": "127.0.0.1,localhost",
        "PYTHONPATH": str(ROOT),
    }
    py = sys.executable
    subprocess.run([py, "-m", "tomato.common.migrate"], cwd=ROOT, env=env, check=True)
    serve = [py, "-m", "uvicorn", "--log-level", "warning", "--no-access-log"]
    commands = [
        [py, __file__, "--provider"],
        [*serve, "tomato.gateway.app:app", "--port", str(GATEWAY), "--workers", str(args.workers)],
        [*serve, "tomato.control.app:app", "--port", str(CONTROL)],
        [py, "-m", "tomato.worker.traces"],
    ]
    running = [subprocess.Popen(c, cwd=ROOT, env=env) for c in commands]
    try:
        ok = uvloop.run(measure(args.streams, args.rounds, args.seconds))
    finally:
        for p in running:
            p.terminate()
        for p in running:
            p.wait(15)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
