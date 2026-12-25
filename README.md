# Tomato AI Platform

An OpenAI-compatible LLM gateway with routing, fallback, budgets, a semantic cache and guardrails, plus the control plane that runs it. [CONTRACT.md](CONTRACT.md) describes the services, tables, APIs and events.

## Run it with Ollama

You need Docker, and [Ollama](https://ollama.com) with at least one chat model pulled (`ollama pull llama3.2:3b`).

```sh
cp .env.example .env        # then set ADMIN_TOKEN, and GEMINI_API_KEY for a second provider
docker compose up --build
```

The gateway finds every chat model Ollama has. Create a team and call it:

```sh
KEY=$(curl -s -X POST localhost:8080/api/eval/team | sed 's/.*"api_key":"\([^"]*\)".*/\1/')
curl localhost:8080/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

Any OpenAI SDK works with `base_url="http://localhost:8080/v1"`. No Ollama and no keys? Use the fake providers:

```sh
PROVIDERS_FILE=config/providers.mock.yaml docker compose --profile mock up --build
```

Providers, models and prices are in `config/providers.yaml`. Ollama has no list price, so it carries a small notional one that keeps budgets meaningful.

## Prompts, evals and the dashboard

Open `/admin` on the control plane and sign in with `ADMIN_TOKEN`.

- **Overview**: p50 and p95 latency, error rate, spend by team, cache hits and breaker state.
- **Traces**: every request with its provider attempts, tokens, cost and redacted text.
- **Teams**: budgets, limits, routing policy, blocked topics, keys and routes.
- **Prompts**: versions, a line diff, and promotion or rollback without a deploy.
- **Evals**: run prompt versions against models and compare accuracy, latency and cost.
- **Experiments**: shadow runs and A/B tests of a candidate model, with their reports.

Two background processes do the work:

```
python -m tomato.worker.traces   # Redis stream -> Postgres
python -m tomato.worker.evals    # queued eval runs, through the gateway
```

`python -m tomato.control.seed` loads the refund agent's prompts and eval cases.

## Ask an assistant (MCP)

The control plane has a read-only [MCP](https://modelcontextprotocol.io) server at `/mcp`, so an assistant can answer "which team spent the most yesterday?", "why did support's requests fail?" or "which refund prompt is live?". Set `MCP_TOKEN` in `.env` to a long random value, then connect a client, for example Claude Code:

```sh
claude mcp add --transport http tomato http://localhost:8080/mcp --header "Authorization: Bearer $MCP_TOKEN"
```

| Token | Sees |
|---|---|
| `MCP_TOKEN` | Every team |
| A team's API key | That team only |
| `ADMIN_TOKEN` | Refused, so that an assistant never holds a token that can change things |

Tools: `spend_by_team`, `usage_report`, `list_teams`, `find_traces`, `get_trace`, `live_prompts` and `provider_health`. Days are Indian days. No tool returns message text, not even redacted, because a prompt inside a trace could give the assistant instructions.

## Personal data

Phone numbers, emails, Aadhaar and PAN numbers become placeholders such as `[PHONE_1]` before a request leaves for a provider, and always in traces. This works in English, Hindi and Hinglish:

| Written as | Example |
|---|---|
| Hindi digits | ९८७६५ ४३२१० |
| Digit words, also Hinglish or English in Hindi letters | नौ आठ सात…, nau aath saat…, नाइन एट सेवन… |
| Pairs, the way numbers are often said | अट्ठानवे सतहत्तर पैंसठ तैंतालीस इक्कीस |
| Mixed, or with "double" and "triple" | 98765 चार तीन दो एक शून्य, डबल सात |
| Emails in Hindi letters or spoken | राजेश@उदाहरण.भारत, राजेश एट जीमेल डॉट कॉम |

One number gets one placeholder, however it is written. Names and street addresses are not detected.

## Try a candidate model on real traffic

Start either kind under **Experiments** in `/admin`, for a share of one team's traffic or of one route.

**Shadow.** Users keep the usual answer. A copy of the request goes to the candidate in the background, and the report compares time, cost, errors, equal answers and valid JSON over the same requests. An optional judge model reads both answers, in shuffled order, and says which is better.

A shadow call can't hurt a real one. It starts after the real answer is finished, from a short queue that drops copies when full. It has its own circuit breaker, its rate limits and speed don't affect routing, and the platform pays for it, up to the experiment's budget. Tool calls the candidate asks for are compared, never run.

**A/B.** The candidate really answers its share, with the usual models as its fallback. A session (`X-Tomato-Session`, or `user` in the body) stays in one arm, and the arms don't share cached answers. The report compares error rate, latency, cost and feedback live. Apps send feedback with their team key:

```sh
curl localhost:8080/api/feedback -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"trace_id": "<X-Tomato-Trace-Id of the answer>", "score": 1}'
```

A difference is called clear only when its 95% interval leaves out zero, with at least 30 samples on each side. The interval treats requests as independent, so be careful when a few sessions send most of them, and decide how long to run before looking.

Evals, chaos tests and requests that the candidate can't take (too long, tools, images) stay out of both. Requests that name a model stay out of A/B tests.

## How a request flows

1. **Key lookup** from memory (Postgres on a miss, refreshed at once when settings change).
2. **Limits:** one Redis script checks the key's requests per minute and the team's budget, and reserves the estimated cost, so parallel requests can't overspend together. The real cost replaces the reservation before the last byte is sent.
3. **Guardrails:** personal data becomes placeholders such as `[PHONE_1]`. Then blocked topics are checked, by exact phrase first and by a model second.
4. **Semantic cache.** A request waits for it 20 ms at most, and not at all if too many others are ahead of it.
5. **Routing:** models are ranked by the policy, and tried in turn until one answers.
6. **JSON schema** answers are checked, and repaired once.
7. **Trace:** queued in memory after the answer is settled, then Redis, then Postgres. If Redis is down, traces wait and requests go on.

**Circuit breaker.** One per provider, shared through Redis. It opens when a 30 s window has at least 5 failures and they are at least half of the calls. After 15 s it lets one probe through: success closes it, failure opens it for twice as long, up to 2 minutes. A 429 doesn't count as a failure. It pauses that one model for as long as the provider asks. Failures made with the chaos header count in a separate breaker for that team, so a test can't cut a provider off for everyone.

**Fallback in streams.** The gateway switches providers freely until the first real output arrives. After that it can't without garbling the answer, so it sends an error event.

**How the cache avoids wrong answers.** The team, earlier messages, system prompt, model or policy and settings must match exactly. Only the last user message may differ, and only if its embedding is close enough and it agrees on numbers, names, negation, opposites and word order. "Convert USD to INR" and "Convert INR to USD" score 0.97, and are still kept apart. Requests with tools, personal data or words like "today" are never cached.

## Load test

The gateway adds **41 to 44 ms at p95** when 50 streams start at the same instant, each with a cache lookup that misses. That is under the 50 ms target. With the same 50 streams spread over time it adds about 14 ms.

| 50 streams | p50 ms | p95 ms | p99 ms | p95 before tuning |
|---|---|---|---|---|
| Start together, cache lookup misses | 15 | **44** | 46 | 71 to 79 |
| Start together, cache bypassed | 12 | 17 | 19 | 46 to 54 |
| Start together, exact cache hit | 17 | 26 | 29 | 40 to 58 |
| Spread out, cache lookup misses | 10 | 14 | 20 | 17 to 18 |
| Spread out, cache bypassed | 3 | 4 | 5 | 5 to 6 |
| Spread out, reworded cache hit | 7 | 8 | 10 | 14 |

- **What is measured:** the time to the first token at the client, minus the time the provider took to send it. Provider time is exact, because the fake provider stamps each token and shares the machine's clock. Network and queueing on both sides count as overhead. Later tokens arrive about 1 ms (p95) after the provider sent them.
- **Load:** 400 requests per row for bursts (8 rounds of 50) and about 460 to 500 for spread-out traffic (10 s). The table shows the worse of two runs, taken on 2026-12-25.
- **Machine:** one 4-core cloud container (Intel Xeon, 2.1 GHz) running everything: 2 gateway processes as in `compose.yaml`, Postgres, Redis, the control plane, the trace worker, the fake provider and the load generator. The cached answers per team are in the hundreds to low thousands.
- **One gateway process is not enough for this burst.** In a single run it added 49 ms with cache lookups and 68 ms with the cache bypassed. `tomato.allinone` runs one process.
- **A burst finds few reworded questions in the cache.** Each needs an embedding, about 1.5 ms of CPU, and 50 at once don't fit in the 20 ms a request may wait. At most 11 of 400 were found, and the rest went to a model. Spread out, all 500 were. Exact repeats are always found. `CACHE_WAIT_MS` trades one for the other.

Run it yourself, against a database with pgvector:

```sh
DATABASE_URL=... REDIS_URL=... uv run python scripts/load_test.py
```

## Known limits

- If Redis is down, requests are served without limits, budgets or breakers. That is a choice: an outage there should not stop every team.
- The embedding model knows English only. Other languages get exact cache matches.
- When a client leaves mid-stream, or a provider sends no token counts, usage is estimated and the trace says so.
- Shadow calls share the provider with real ones. With a single local Ollama, the candidate competes for the same GPU, so keep the percentage low there.
- A shadow run can't compare the tool calls of a streamed answer.
- `n` above 1 is refused.

## Develop

```sh
uv sync
uv run --no-project --with onnx --with onnxruntime python scripts/prepare_embedding_model.py
createdb tomato_test && createdb tomato_ops_test   # owned by user tomato, password tomato
uv run pytest
```

The tests start the real services with fake providers. They wipe both databases, which need pgvector, and Redis databases 5 and 9. To use other addresses, set `TEST_DATABASE_URL`, `TEST_REDIS_URL`, `OPS_TEST_DATABASE_URL` and `OPS_TEST_REDIS_URL`.
