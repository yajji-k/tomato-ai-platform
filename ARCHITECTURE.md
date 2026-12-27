# Architecture

What runs, what it stores, and what we gave up to get there. [CONTRACT.md](CONTRACT.md) has the exact APIs, headers and error codes, and [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md) goes deeper on the hot path, the breaker, the cache and scale.

## Diagram

```mermaid
flowchart LR
  apps["Product apps<br/>(any OpenAI SDK)"]
  agent["Refund agent"]
  people["Admin UI, test hooks,<br/>MCP clients"]

  subgraph data["Data plane"]
    gateway["Gateway<br/>keys, limits, guardrails,<br/>cache, routing"]
  end

  subgraph back["Control plane and background jobs"]
    control["Control plane<br/>teams, budgets, prompts,<br/>dashboard, MCP"]
    traces["Trace worker"]
    evals["Eval runner"]
  end

  redis[("Redis<br/>limits, breakers,<br/>exact cache, trace stream")]
  pg[("Postgres + pgvector<br/>settings, embeddings,<br/>prompts, traces")]
  llm["LLM providers<br/>Ollama, Gemini, Groq"]

  apps --> gateway
  agent --> gateway
  evals --> gateway
  gateway --> llm
  gateway <--> redis
  gateway -. "key or cache miss" .-> pg
  redis -- "traces" --> traces --> pg
  people --> control --> pg
  control -- "settings changed" --> redis
  evals --> pg
```

| Service | Code | Job |
|---|---|---|
| Edge | `deploy/caddy/` | One address: `/v1/*` to the gateway, `/agent*` to the agent, the rest to the control plane |
| Gateway | `tomato/gateway/` | The hot path. Stateless apart from short-lived copies, so more can be added |
| Control plane | `tomato/control/` | Settings, prompt registry, admin UI, dashboard, MCP server and test hooks |
| Trace worker | `tomato/worker/traces.py` | Moves traces from the Redis stream to Postgres in batches |
| Eval runner | `tomato/worker/evals.py` | Runs prompt versions against models, through the gateway like any other caller |
| Refund agent | `agent/` | The reference app. It has an ordinary team key and no other way to reach a model |

`compose.yaml` runs each as its own container, with two gateway processes. `tomato.allinone` runs them all in one process, for a small host. The [live site](https://168-144-117-50.sslip.io) runs that way, on 1 CPU and 512 MB, next to Postgres, Redis and Caddy.

## One request

```mermaid
sequenceDiagram
  participant App
  participant Gateway
  participant Redis
  participant Provider
  participant Worker as Trace worker
  participant PG as Postgres
  App->>Gateway: POST /v1/chat/completions
  Gateway->>Redis: check rate and budget, reserve the cost
  Gateway->>Gateway: redact personal data, check blocked topics
  Gateway->>Redis: look for a cached answer (20 ms at most)
  loop until a model answers
    Gateway->>Redis: may this provider be called?
    Gateway->>Provider: call, retry once
  end
  Provider-->>Gateway: answer
  Gateway->>Redis: replace the reservation with the real cost
  Gateway-->>App: last byte
  Note over App,PG: The hot path ends here
  Gateway->>Redis: trace
  Redis->>Worker: trace
  Worker->>PG: store
```

A streamed answer is passed on as it arrives, so for a stream the first bytes leave before the cost is settled.

## Data model

Postgres holds everything that must last. SQL is in `migrations/`.

```mermaid
erDiagram
  teams ||--o{ api_keys : has
  teams ||--o{ routes : has
  teams ||--o{ semantic_cache : owns
  teams ||--o{ experiments : runs
  teams ||--o{ feedback : sends
  teams ||--o{ traces : "team_id, no foreign key"
  prompts ||--o{ prompt_versions : has
  prompt_versions ||--o{ prompt_labels : "production points to"
  prompts ||--o{ prompt_label_history : "every move"
  eval_datasets ||--o{ eval_cases : has
  eval_datasets ||--o{ eval_runs : "used by"
  prompts ||--o{ eval_runs : "compared in"
  eval_runs ||--o{ eval_results : has
  eval_cases ||--o{ eval_results : "scored in"
```

| Table | Worth knowing |
|---|---|
| `teams` | Policy, ₹ and token budgets, default requests per minute, blocked topics, cache threshold and TTL |
| `api_keys` | Only a SHA-256 hash and a short prefix. The key is shown once |
| `routes` | A model name a team can call, with its own policy and models |
| `semantic_cache` | Redacted question, embedding, answer, expiry. Always filtered by team and exact context before similarity |
| `traces` | One row per request: tokens, cost, timings, every provider attempt, redacted previews. No foreign key, so spend history outlives a deleted team |
| `prompt_versions`, `prompt_labels` | A version is never edited. Promotion moves the `production` label, and `prompt_label_history` keeps each move |
| `eval_results` | Unique per run, case, version and model, so a restarted run skips finished work |
| `experiments`, `feedback` | Shadow and A/B settings, and the scores apps send back |

The agent's mock shop (customers, orders, refunds, escalations, chats) is in its own schema, `shop`.

Money is a whole number of micro-rupees, so sums don't drift.

Redis holds what must be fast and may be lost: rate windows, budget counters (rebuilt from `traces`), breaker state, exact cache entries and the trace stream. [CONTRACT.md](CONTRACT.md#redis-keys) lists the keys.

## Trade-offs

| Choice | What we get | What it costs |
|---|---|---|
| Python and asyncio for the gateway | One language for everything, quick to build | More CPU per request than Go. 50 streams at once need two processes to stay under 50 ms of overhead |
| Postgres for settings, vectors and traces | One database to run and back up | Trace volume breaks it first. At scale, partition the table or move traces to ClickHouse |
| Redis Streams as the queue | No extra system | Less durable than Kafka |
| Traces wait in memory before Redis | A request never waits for its trace | A crash, or a long Redis outage, loses some traces |
| If Redis is down, requests go on without limits | A Redis outage doesn't stop 40 teams | Budgets aren't enforced until it is back |
| Cost is reserved before a call and corrected after | Parallel requests can't overspend together | The estimate can be off, so the last request may go slightly over |
| The cache needs equal words as well as similar embeddings | "Convert USD to INR" never gets the answer for "Convert INR to USD" | Fewer hits: 21 of our 30 test rewordings |
| Small embedding model on the gateway's CPU | No network call, no extra bill | English only, and a sudden burst skips most lookups |
| Breaker state shared in Redis | All gateways agree, and only one probes | A Redis round trip per provider call |
| No provider switch once a stream has output | The answer is never garbled | A stream that breaks midway ends with an error event |
| Redaction by patterns, not a model | Fast and predictable, also for Hindi number words | Names and street addresses are not found |
| Refund rules in code, not in the prompt | The model can't invent an amount | A policy change needs a deploy |
| One admin token and one read-only token | Simple to run | No accounts per person, so changes aren't tied to a name |

[Known limits](README.md#known-limits) in the README has the rest.
