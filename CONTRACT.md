# Tomato AI Platform: shared contract

Every part of the platform builds on this file. Change it in the same commit as the code it describes.

## Services

| Service | Module | Port | Owns |
|---|---|---|---|
| Edge | `deploy/caddy/` | 8080 | One public address. `/v1/*` goes to the gateway, `/agent*` to the refund agent, everything else to the control plane |
| Gateway (data plane) | `tomato.gateway.app` | 8000 | The hot path: auth, limits, guardrails, cache, routing, provider calls |
| Control plane | `tomato.control.app` | 8001 | Teams, keys, budgets, routes, test hooks, prompt registry, admin UI, dashboard and the MCP server |
| Trace worker | `tomato.worker.traces` | none | Moves trace events from Redis to Postgres |
| Eval runner | `tomato.worker.evals` | none | Background eval runs. Calls models only through the gateway |
| Refund agent | `agent/` | 8002 | Reference app, all under `/agent`. Calls models only through the gateway |
| Mock LLM | `tomato.mockllm.app` | 9100 | Fake providers for tests. Never enabled in production |

`tomato.allinone` serves the gateway, control plane and refund agent and runs the trace worker and eval runner in one process, for a small host.
Python 3.12+, FastAPI, asyncpg (no ORM), Postgres 16 with pgvector, Redis 7. Settings are environment variables, listed in `.env.example` and read only in `tomato/common/settings.py`.

**Where the hot path ends:** when the last byte is sent. Before that the gateway touches only its own memory, Redis, the provider, and Postgres. It needs Postgres when a key is not in memory, when a semantic cache lookup has new entries to read, and when a budget counter is missing from Redis. A team with blocked topics may also cost a model call. Traces go to an in-memory queue, then the Redis stream, then Postgres.

## Migrations

Plain SQL in `migrations/`, applied in name order by `python -m tomato.common.migrate`. A merged file never changes.
`001`-`099` platform core, `100`-`199` prompts and evals, `200`-`299` refund agent, `300`-`399` experiments.

Core tables (see `001_core.sql`): `teams`, `api_keys`, `routes`, `semantic_cache`, `traces`.

Prompt and eval tables (see `100_prompts_evals.sql`):

- `prompts`, `prompt_versions` (never edited after creation), `prompt_labels` (promotion moves the label `production`), `prompt_label_history` (every move)
- `eval_datasets`, `eval_cases`, `eval_runs`, `eval_results`

Experiment tables (see `300_experiments.sql`): `experiments`, `feedback`.

The refund agent keeps its mock orders, refunds and chats in the Postgres schema `shop`. It reads the `production` version of the prompt `refund-agent`, and its seed prompts and eval cases are in `agent/seed/`.

**Money** is an integer number of micro-rupees (`*_micro_inr`, 1 ₹ = 1,000,000). APIs show rupees as `*_inr` decimals.

## Gateway API

`POST /v1/chat/completions`, `GET /v1/models`, `GET /v1/usage`, `GET /healthz`, `GET /readyz`. Auth: `Authorization: Bearer tmt_...`.

How `model` is read, in order:

1. The name of one of the team's routes: that route's policy and models.
2. `cheapest`, `fastest` or `best`: that policy over all models.
3. A known model (`gemini-3.5-flash-lite` or `gemini/gemini-3.5-flash-lite`): that model first, the rest as fallbacks.
4. Anything else, such as `auto`: the team's policy.

Request headers:

| Header | Meaning |
|---|---|
| `X-Tomato-Chaos: fail-provider=<name>` | Treat that provider as failing for this request. Needs `EVAL_HOOKS_ENABLED` |
| `X-Tomato-Cache: bypass` | Skip the semantic cache |
| `X-Tomato-Session: <id>` | Groups traces, for example one agent run |
| `X-Tomato-Prompt: <name>@<version>` | Records which prompt version was used |
| `X-Tomato-Kind: eval` | Marks an eval call: trace kind `eval`, and no experiments |

Response headers: `X-Tomato-Trace-Id`, `X-Tomato-Provider` and `X-Tomato-Model` (not on a cache hit), `X-Tomato-Cache` (`hit`, `miss`, `off`, or `bypass` when asked for or when the request must not be cached), `X-Tomato-Fallback` (`true`, `false`), `X-Tomato-Schema-Repaired`, `X-Tomato-Experiment` (`<id>/control` or `<id>/candidate`, in an A/B test), and `X-RateLimit-Limit-Requests` / `X-RateLimit-Remaining-Requests`.

Errors use OpenAI's shape, `{"error": {"message", "type", "code", "param"}}`:

| HTTP | `code` | When |
|---|---|---|
| 400 | `invalid_request` | Malformed body |
| 400 | `provider_rejected_request` | Every provider tried refused the request as invalid |
| 400 | `blocked_topic` | The team's policy blocks the topic |
| 401 | `invalid_api_key` | Missing, unknown or revoked key |
| 422 | `schema_validation_failed` | Output failed the JSON schema after one repair |
| 429 | `rate_limit_exceeded` | Per-key requests per minute. Has `Retry-After` |
| 429 | `budget_exceeded` | The team's ₹ or token budget is used up |
| 500 | `internal_error` | A fault in the gateway |
| 503 | `all_providers_failed` | Every candidate failed |
| 503 | `key_check_unavailable` | Postgres is down and this gateway has not seen the key lately. Has `Retry-After` |

Use any OpenAI SDK with `base_url=<edge>/v1`.

## Control plane API

Test hooks, only when `EVAL_HOOKS_ENABLED=true`, no auth:

- `POST /api/eval/team`, optional `{"rpm", "budget_inr", "blocked_topics"}` → `{"api_key"}`
- `GET /api/eval/providers` → `{"providers": [...]}`

The front page is `/` and the judge's guide is `/guide`. `GET /api/guide`, no auth → `{"test_hooks", "reviewer_token", "providers"}`. `reviewer_token` is null unless `EVAL_HOOKS_ENABLED=true` and `REVIEWER_TOKEN` is set.

Admin, `Authorization: Bearer $ADMIN_TOKEN`. `REVIEWER_TOKEN` also works for every `GET` here and gets a 403 for anything else:

- `GET|POST /api/admin/teams`, `GET|PATCH|DELETE /api/admin/teams/{id}`
- `GET|POST /api/admin/teams/{id}/keys` (the key is shown once), `PATCH|DELETE /api/admin/keys/{id}`
- `GET /api/admin/teams/{id}/routes`, `PUT|DELETE /api/admin/teams/{id}/routes/{name}`
- `GET /api/admin/teams/{id}/usage`, `GET /api/admin/teams/{id}/cache`, `POST /api/admin/teams/{id}/cache/flush`
- `GET /api/admin/providers` (models, prices, breaker state)
- `GET /api/admin/traces?team_id&session_id&status&limit&before`, `GET /api/admin/traces/{trace_id}`

Prompts (`tomato/control/prompts.py`):

- `GET|POST /api/admin/prompts`, `GET|DELETE /api/admin/prompts/{name}`, `POST /api/admin/prompts/{name}/versions`
- `POST /api/admin/prompts/{name}/promote` with `{"version", "label": "production"}`. Rolling back is promoting the older version
- For apps, with a team key: `GET /api/prompts/{name}?label=production` (or `?version=2`) → `{"name", "version", "label", "messages", "variables", "model", "params"}`, and `POST /api/prompts/{name}/render` with `{"variables", "label", "version"}` for the same with `{{placeholders}}` filled in. Cache the answer for a few seconds and keep a built-in copy, so the control plane being down does not stop the app

Evals (`tomato/control/evals.py`, checks in `tomato/common/scoring.py`):

- `GET|POST /api/admin/evals/datasets`, `GET|DELETE /api/admin/evals/datasets/{name}`, `POST /api/admin/evals/datasets/{name}/cases`
- `GET|POST /api/admin/evals/runs` with `{"dataset", "prompt", "versions": [1, 2], "models": [...]}`, `GET /api/admin/evals/runs/{id}` (the comparison), `POST /api/admin/evals/runs/{id}/cancel`
- A case's `expected` takes `equals`, `contains`, `not_contains` and `json`. A call the gateway answered with another model is an error, not a result

Experiments (`tomato/control/experiments.py`):

- `GET|POST /api/admin/experiments` with `{"team_id", "name", "kind": "shadow"|"ab", "candidate", "percent", "route"}`, and for shadow also `"judge_model"` and `"budget_inr"` (default 100). `route` is a route name, a policy, `default` (requests such as `auto`), or null for all traffic. One running experiment per kind, team and route; the more specific one applies
- `GET /api/admin/experiments/{id}` (with the report), `PATCH` with `{"percent", "budget_inr"}`, `POST .../{id}/stop`, `DELETE`
- For apps, with a team key: `POST /api/feedback` with `{"trace_id", "score"}`, 0 to 1. Sending again replaces the score

Dashboard: `GET /api/admin/metrics?range=1h|24h|7d|30d&team_id`. The UI is at `/admin`.

`python -m tomato.control.seed [directory]` loads prompts and datasets from JSON files, by default `agent/seed/`. It never changes a name that exists.

MCP: `/mcp`, streamable HTTP, stateless, read only (`tomato/control/mcp.py`). `Authorization: Bearer` takes `MCP_TOKEN` or `REVIEWER_TOKEN`, which see every team, or a team key, which sees that team only. `ADMIN_TOKEN` is refused. Tools: `spend_by_team`, `usage_report`, `list_teams`, `find_traces`, `get_trace`, `live_prompts`, `provider_health`. None returns message text or a provider's error text.

`/agent` belongs to the refund agent. Add a new API as a FastAPI router in its own file under `tomato/control/` and include it in `tomato/control/app.py`.

A config write publishes the team id on the Redis channel `tomato:config`, so gateways drop their cached copy at once.

## Trace events

Redis stream `tomato:traces`, consumer group `store`. Each entry has one field, `e`, holding JSON whose keys are the columns of the `traces` table, plus `"v": 1`. `ts` is ISO 8601 UTC. The worker inserts with `ON CONFLICT DO NOTHING`, so delivering an event twice is safe. It deletes an entry from the stream once stored, and moves one Postgres can't accept to `tomato:traces:dead`.

- `kind`: `request`, `eval`, `shadow`, `guardrail` (the gateway's own topic check). The team's budget is not charged for `shadow` and `guardrail`
- `status`: `ok`, `error`, `blocked`, `rate_limited`, `budget_exceeded`, `cancelled`
- `attempts`: `[{"provider", "model", "outcome", "status", "ms", "error"}]`, with `outcome` one of `ok`, `error`, `timeout`, `rate_limited`, `chaos`, `breaker_open`
- `overhead_ms`: time the gateway itself added. Total time minus time waiting on providers; for a stream, counted up to the first byte sent
- `request_preview` and `response_preview` are redacted and cut to 2,000 characters. No other field holds message text, except a judge's redacted `reason` in `tags`.
- `tags`: for an A/B request `{"experiment", "arm"}`. For a shadow copy `{"experiment", "shadow_of", "same", "schema_ok", "primary": {"model", "ms", "cost_micro_inr", "tokens"}}`. For a judge's call `{"experiment", "judges", "verdict": "candidate"|"primary"|"tie", "reason"}`

Error rate is `status = 'error'` over `kind = 'request'`. Latency percentiles cover `status = 'ok'`. Spend by team is the sum of `cost_micro_inr` over every kind.

## Redis keys

| Key | Holds |
|---|---|
| `rpm:{key_id}` | Sorted set, the last 60 s of requests |
| `budget:{team_id}:{period}` | Hash `cost`, `tokens`, `requests`. Rebuilt from `traces` if lost |
| `resv:{team_id}` | Sorted set of budget reservations for requests in flight |
| `breaker:{scope}:{provider}` | Circuit breaker state. Scopes: `live`, `chaos:{team_id}`, `shadow` |
| `cool:{provider}/{model}` | Rate-limited by the provider until it expires |
| `lat:{provider}/{model}` | Moving average latency, for `fastest` |
| `cache:{team_id}:{epoch}:{hash}` | Exact-match cache entry |
| `cachectx:{team_id}:{context}` | Counts answers stored for the semantic cache to compare with, so gateways know when to read new ones |
| `cachestats:{team_id}` | Hash `hit`, `miss` |
| `shadow:{experiment_id}` | Hash `cost` (rebuilt from `traces` if lost), `skipped` |
