# Tomato AI Platform

An OpenAI-compatible LLM gateway with routing, fallback, budgets, a semantic cache and guardrails, plus the control plane that runs it. [CONTRACT.md](CONTRACT.md) describes the services, tables, APIs and events.

Work in progress. The gateway comes first, then the prompt registry, evals, dashboard and a refund agent.

## Prompts, evals and the dashboard

Open `/admin` on the control plane and sign in with `ADMIN_TOKEN`.

- **Overview**: p50 and p95 latency, error rate, spend by team, cache hits and breaker state.
- **Traces**: every request with its provider attempts, tokens, cost and redacted text.
- **Teams**: budgets, limits, routing policy, blocked topics, keys and routes.
- **Prompts**: versions, a line diff, and promotion or rollback without a deploy.
- **Evals**: run prompt versions against models and compare accuracy, latency and cost.

Two background processes do the work:

```
python -m tomato.worker.traces   # Redis stream -> Postgres
python -m tomato.worker.evals    # queued eval runs, through the gateway
```

`python -m tomato.control.seed` loads the refund agent's prompts and eval cases.
