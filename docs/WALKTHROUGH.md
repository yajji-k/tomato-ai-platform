# Walkthrough answers

Four questions the walkthrough will ask, answered from the code. Each has a short answer to say out loud, then the detail, then something to show. [What was tested](#what-was-tested) says what the answers rest on.

## 1. Where does the hot path end?

**Short answer:** at the last byte sent to the client. Before that byte, a request normally touches only the gateway's memory, Redis and the provider. The budget is settled just before the last byte. The trace only goes into an in-memory queue, so writing it never delays anyone.

In order, all in [`ChatService._serve`](../tomato/gateway/chat.py):

| Step | Touches | Code |
|---|---|---|
| Find the team by API key | Memory. Postgres if the key was not read in the last 10 s | `TeamStore.by_key` in [teams.py](../tomato/gateway/teams.py) |
| Rank the models | Memory | `Router.plan` in [routing.py](../tomato/gateway/routing.py) |
| Check requests per minute and budget, reserve the estimated cost | One Redis script | `Limiter.admit` in [budget.py](../tomato/common/budget.py) |
| Redact personal data | CPU | [pii.py](../tomato/common/pii.py) |
| Check blocked topics, only if the team has any | A model call, unless the topic's own words appear or the message was judged before | `TopicGuard.check` in [guardrails.py](../tomato/gateway/guardrails.py) |
| Look in the semantic cache, 20 ms at most | Redis, CPU for the embedding, Postgres when there are new entries to read | `SemanticCache.find` in [cache.py](../tomato/gateway/cache.py) |
| Call the model, with retries and fallback | Redis for the breaker, then the provider | `Executor._first_success` in [routing.py](../tomato/gateway/routing.py) |
| Swap the reservation for the real cost | One Redis script | `ChatService._finish` in [chat.py](../tomato/gateway/chat.py) |

**What happens off the hot path:**

- **Traces.** `TraceEmitter.emit` puts the event in memory and returns. A background task sends it to a Redis stream, and a separate worker writes it to Postgres in batches ([gateway/traces.py](../tomato/gateway/traces.py), [worker/traces.py](../tomato/worker/traces.py)).
- **Storing an answer in the cache**, the hit counter, and counting a success for the breaker.
- **Shadow calls**, which start from their own short queue.

**If they push:**

- *Can a trace be lost?* Yes, by choice. The memory queue holds 10,000 events per process. If Redis stays down long enough to fill it, new traces are dropped and requests go on. A gateway that crashes loses what was still in memory. Once an event is in Redis, the worker acknowledges it only after its row is committed, and a repeat is ignored.
- *Is anything slow on the hot path?* The blocked-topics check is, because it can cost a model call. Teams without blocked topics don't pay for it.

**Show it:** stop the trace worker (`docker compose stop traces`), send requests, and see them answered as usual. Start it again and the traces appear.

## 2. How does the circuit breaker open and close?

**Short answer:** there is one breaker per provider, shared by all gateway processes through Redis. It opens at 5 failures within 30 seconds, if they are at least half of the calls. After 15 seconds it lets exactly one request through as a probe. If that works, it closes. If not, it stays open twice as long, up to 2 minutes.

| State | What happens | Leaves it when |
|---|---|---|
| Closed | Calls pass and are counted | 5 failures in the window, and at least as many failures as successes → open |
| Open | The provider is skipped at once and the next model is tried | The wait is over → the next request becomes the probe |
| Half-open | Only the probe passes. Everyone else still skips the provider | Probe works → closed, counts cleared. Probe fails → open for 30 s, then 60 s, then 120 s |

Both decisions are Redis scripts, so two gateways can't both send a probe: `_ALLOW` and `_RECORD` in [breaker.py](../tomato/common/breaker.py). The numbers are `BREAKER_MIN_FAILURES`, `BREAKER_WINDOW_S` and `BREAKER_OPEN_S` in [settings.py](../tomato/common/settings.py).

**What counts as a failure:**

| Provider's reply | Counts? | What the gateway does |
|---|---|---|
| 5xx, refused connection, broken stream, 401 or 403 | Yes | Retries once after 50 to 100 ms, then moves on. A stream that breaks after output has started can't be retried |
| Timeout | Yes | Moves on at once |
| 429 | No | Pauses that one model for as long as the provider asks, 5 s if it doesn't say, and moves on. A wait of up to 1 s is waited out and retried once |
| 400, 404, 413, 422 | No, it counts as a success: the provider is up | Tries another provider |

Each try counts, and a request makes two, so **a dead provider is cut off during the third request**.

**If they push:**

- *Is the window sliding?* No. It starts at the first call and resets after 30 s. That is cheaper, and the cost is that failures split across two windows can take longer to open it.
- *Can your chaos header take a provider down for everyone?* No. Failures made with the header count in a separate breaker for that team (`chaos:{team_id}`). The dashboard shows the live breaker only, so look for `breaker_open` in the trace instead.
- *What if every breaker is open?* The request fails quickly with 503 `all_providers_failed` and `Retry-After: 5`.
- *What if a provider hangs instead of failing?* Fallback waits for the timeout. For Ollama that is up to 120 s, or 90 s to the first token of a stream, because loading a model is slow. For Gemini it is 30 s and 20 s ([providers.yaml](../config/providers.yaml)).

**Show it:** send the same chaos request four times, then open the traces in `/admin`.

```sh
for i in 1 2 3 4; do curl -s -o /dev/null -D - localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "X-Tomato-Chaos: fail-provider=ollama" \
  -d "{\"model\": \"auto\", \"messages\": [{\"role\": \"user\", \"content\": \"Hello $i\"}]}" \
  | grep -i x-tomato-; done
```

If the policy tries Ollama first, requests 1 and 2 show two failed tries each and request 3 shows one, which opens the breaker. Request 4 shows `breaker_open` and no try at all. All four are answered by another provider.

## 3. How do you stop the cache from serving a wrong answer?

**Short answer:** similarity alone never decides. Everything except the last user message must match exactly, including the team. Then the two questions must be close in meaning *and* say the same thing word by word. Any difference the code doesn't recognise is a miss, so when in doubt we pay for a model call and don't risk a wrong answer.

**Exact match first.** The key is a hash of the team, system prompt, earlier messages, model or route, policy, sampling settings, output format and A/B arm (`prepare` in [cache.py](../tomato/gateway/cache.py)). Another team can't get the answer. A newly promoted prompt, or a changed route, starts with an empty cache.

**Then similarity.** The embedding must score at least the team's threshold, 0.87 by default. No threshold is enough alone: different questions can score higher than real rewordings.

**Then the words.** `same_question` in [meaning.py](../tomato/gateway/meaning.py) reduces both questions to the words that decide the answer, in order. Politeness, filler and listed synonyms go. What is left must be equal.

| Pair | Similarity | Result |
|---|---|---|
| "Convert USD to INR" / "Convert INR to USD" | 0.97 | Kept apart: other order |
| "Is the restaurant open on saturday?" / "…on sunday?" | 0.93 | Kept apart: other word |
| "Is chocolate safe for dogs?" / "…for cats?" | 0.89 | Kept apart: other word |

**Never cached:** requests with tools, personal data or time words such as "today", and chaos tests. An answer is not stored if it was cut off or came from a fallback model. Entries expire after the team's TTL, one hour by default, and can be flushed at once.

**How well it works.** An earlier version compared only names, numbers and a list of opposites, and it answered the "sunday" question with the "saturday" answer. We found that while checking these docs and replaced it. On 40 near misses, the old check was wrong 15 times and the new one never. The price is fewer hits: it serves 21 of 30 rewordings, where the old one served 25. We wrote these pairs ourselves, so treat them as a check and not as proof. They are in [cache_pairs.py](../tests/cache_pairs.py).

**If they push:**

- *Can it still be wrong?* Yes, if a listed synonym means something else in some context. The list is short for that reason.
- *What does it miss?* Synonyms it doesn't know ("apply a coupon" / "use a coupon") and other sentence shapes ("Do you accept cash?" / "Is cash accepted?"). Those go to a model.
- *What if a wrong answer is really costly?* Turn the cache off for that team or send `X-Tomato-Cache: bypass`. The refund agent does, because each answer depends on one customer's live orders.

**Show it:** ask "Convert USD to INR", then "Convert INR to USD", and look at `X-Tomato-Cache: miss` on the second. Then try "Is chocolate safe for dogs?" and "…cats?".

## 4. What breaks first at 10x traffic?

**Short answer:** the providers, before anything of ours. One Ollama on one machine answers only a few requests at a time, and a free Gemini key has a small quota. In the platform itself, the gateway's CPU goes first. At 500 streams on the same machine nothing failed, but the added delay grew about ten times and the cache almost stopped finding reworded questions.

**Measured on 2026-12-25** with [load_test.py](../scripts/load_test.py): a fake provider, two gateway processes, everything on one 4-core machine, one short run each. The cache's word check was made stricter afterwards, and only the 50-stream burst was measured again: 35 and 44 ms in two runs.

| Delay the gateway adds, p95 | 50 streams | 500 streams |
|---|---|---|
| Start together, cache lookup misses | 46 ms | 451 ms |
| Start together, cache bypassed | 19 ms | 243 ms |
| Spread out, cache lookup misses | 18 ms | 338 ms |
| Spread out, cache bypassed | 6 ms | 130 ms |
| Reworded questions found in the cache, spread out | 250 of 250 | 125 of 1,840 |
| Failed requests | 0 | 0 |

The load generator shares those four cores, so part of the growth is the test itself.

**The order in which things give way:**

1. **Provider capacity.** A 429 pauses the model and traffic falls back. When every model is paused, requests get a 503. *Fix:* paid quotas, more providers, more than one Ollama host.
2. **Gateway CPU.** Each process runs one event loop, which handles every token of every stream. *Fix:* more processes and machines. Limits, budgets and breakers live in Redis, so a gateway can be added without other changes.
3. **Embeddings.** They run on the gateway's CPU, about 1.5 ms each. When a request would wait too long, the lookup is skipped and counts as a miss. So overload costs money and not errors. *Fix:* the same extra processes, or a separate embedding service.
4. **Postgres connections.** Each gateway process may open 10. Postgres allows 100 by default, so about eight or nine processes use them up. *Fix:* a connection pooler. This one is worked out from the settings, not measured.
5. **The traces table.** It has no partitions and nothing deletes old rows, and the dashboard computes percentiles from raw rows. Requests don't notice, but the dashboard slows down. *Fix:* monthly partitions, hourly summaries, or ClickHouse. The trace worker is not the problem yet: after the 500-stream run every trace was stored and the queue was empty.

**What if a part goes down instead?**

| Down | What happens |
|---|---|
| A provider | Fallback, then the breaker skips it |
| Redis | Requests are served without limits, budgets, breakers or cache. Traces wait in memory |
| Postgres | Keys used recently keep working for an hour (`KEY_GRACE_S`), and limits and budgets hold through Redis. A key this gateway has not seen gets a 503 with `Retry-After`. A gateway can't start without Postgres, and one that also loses its Redis connection forgets its keys |
| Control plane, trace worker or eval runner | Requests go on |

## What was tested

| | State on 2026-12-27 |
|---|---|
| Test suite | 284 tests pass, against real Postgres and Redis with fake providers |
| Breaker timing, Redis outage, Postgres outage, near-miss questions, route changes | Checked on a running gateway with fake providers |
| Gemini | Tested with the real API: plain, streamed, tools, JSON schema, fallback and token counts |
| Ollama | Refund agent only, with `qwen3:8b` on a laptop: 123 calls, median 6.3 s, slowest 18.4 s, none failed |
| Refund agent on a real model | 13 of 13 chats in each of three runs on `qwen3:8b`. The fixes were tuned on these same chats, so unseen wording can still fail |
| Evals, shadow and A/B on real models | One small run of each on the live site. [The eval](../README.md#eval-on-real-models) has 8 cases per row, too few to prove a difference |
| Gemini and Groq together | A scripted check of the running platform passed all 28 checks: chat, streaming, tools, each provider made to fail, limits, cache, redaction and one refund |
| Live site | On 1 CPU and 512 MB, in one process, with Gemini and Groq. Checked from outside, see [the README](../README.md#on-the-live-site). The gateway added 57 to 110 ms at p95 in small samples, so the 50 ms target is **not met** there |
| Load test | Fake provider only |
