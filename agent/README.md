# Refund agent

A support agent that settles refunds on a mock orders database. It is an ordinary tenant of the platform: it has its own team key and reaches models only through `POST /v1/chat/completions` on the gateway.

## Run it

1. Start Postgres, Redis, the control plane and the gateway, and run `python -m tomato.common.migrate`.
2. Create a team and a key for it (`$ADMIN_TOKEN` is the one in `.env`):

   ```sh
   curl -X POST localhost:8001/api/admin/teams -H "Authorization: Bearer $ADMIN_TOKEN" \
     -H 'Content-Type: application/json' -d '{"name": "refund-agent", "budget_inr": 200}'
   curl -X POST localhost:8001/api/admin/teams/<team id>/keys -H "Authorization: Bearer $ADMIN_TOKEN" \
     -H 'Content-Type: application/json' -d '{}'
   ```

3. Put the key in `AGENT_API_KEY` and run `uvicorn agent.app:app --port 8002`. Open http://localhost:8002. With Docker, set the key in `.env`, run `docker compose up -d` and open http://localhost:8080/agent. The control plane is then on port 8080 too.
4. `python -m agent.scenarios` runs thirteen whole conversations against the live gateway and checks the refunds that were really made.

The model must support tool calls.

The live prompt is the `production` version of `refund-agent` in the prompt registry. Promoting another version changes the agent within 10 seconds, including its model and settings if that version names them. If the registry is down, the agent keeps the last version it saw, or the copy in `seed/prompts.json`.

## How a refund is decided

The model reads the complaint and proposes a claim: an order, a reason and the affected items. It never proposes an amount. `issue_refund` then loads the order, applies `policy.py` and pays in one transaction.

| What is enforced in code | Where |
|---|---|
| The rules and the amount, worked out again when paying | `policy.py`, `shop.issue_refund` |
| Only the signed-in customer's orders are visible | Customer id comes from the session, never from the model |
| The same claim is never paid twice, and parallel chats cannot slip under a limit | Row lock and unique indexes |
| Replies cannot promise a refund, a handover or an amount that did not happen | `checks.py`, one correction and then a plain reply built from the facts |
| Phone numbers and other PII are not stored | Redacted before saving |

The reply check knows English, Hindi and Hinglish phrasing, and no list of phrases is complete. When a reply is not in English, the agent adds the result in fixed English words. The page also shows refunds straight from the database.

The agent skips the semantic cache (`X-Tomato-Cache: bypass`), because each answer depends on one customer's live orders.

The agent believes a customer who says an item was missing or bad, and the model decides which reason fits their words. A wrong reason can therefore pay a refund that was not due. The limits below cap what a false or misread claim can earn.

## Refund policy (assumed)

The brief gives no refund policy. These rules are a guess for Tomato to confirm, and each number is a constant at the top of `policy.py`.

| Case | Result |
|---|---|
| Missing, wrong or bad item, reported within 24 hours of delivery | What was paid for it, after discounts |
| More than 30 minutes late | 10% of the order |
| More than 60 minutes late | 25% of the order |
| Not delivered and more than 60 minutes late | Full refund, and the order is cancelled |
| Marked delivered, but the customer says it never came | A person decides |
| Cancelled by the restaurant or Tomato | Full refund |
| Cancelled by the customer, or nothing was wrong | No refund |
| More than ₹1000 on one order in total | A person decides |
| Three refunds in the last 30 days | A person decides |

Cash orders are refunded to the Tomato wallet, others to the original payment method.

## Demo data

Picking a customer on the page stands in for signing in. Each chat gets its own fresh copy of that customer's orders, which is deleted after seven days.

`seed/prompts.json` holds the live system prompt, `refund-agent`, and `refund-claim`, a single-shot prompt with two versions for the eval runner. `seed/refund_claims.json` holds 24 labelled complaints in English, Hindi and Hinglish.
