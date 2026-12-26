# Walkthrough

## Where does the hot path end?

At the last byte sent to the client. Before that, a request does only this:

1. Auth, from an in-process cache (10 seconds, cleared at once by an admin change)
2. Rate limit: one Redis script
3. PII redaction: regular expressions
4. Budget check, then blocked topics. Only teams with blocked topics pay for this, and an LLM is asked only when keywords and embeddings cannot decide
5. Cache lookup: Redis, then a local embedding (about 1.3 ms) and one pgvector query, capped at 250 ms
6. Budget reservation, route choice, breaker check
7. The provider call

Off the path: `tracer.emit()` puts the trace on an in-memory queue and returns. A background task ships it to a Redis Stream, and a separate worker writes it to Postgres. If Redis stalls, the queue fills and traces are dropped and counted in `/metrics`. Requests do not wait. Cache writes and shadow calls also run after the response.

The one write that is deliberately on the path is settling the budget. It happens before `[DONE]`, so a client's next request already sees the cost of its last one.

## How does the circuit breaker open and close?

One breaker per model, stored in Redis so that all gateway processes agree. Code: `tomato/gateway/breaker.py`.

- **Closed to open:** 5 failures within 30 seconds that are at least half of the calls. 5xx, timeouts, connection errors and rejected keys count. A 429 does not: that model rests for as long as `Retry-After` says.
- **Open:** requests skip the model at once. After 15 seconds it becomes half-open.
- **Half-open:** exactly one request goes through as a probe. If it succeeds, the breaker closes. If it fails, the breaker reopens for twice as long, up to 2 minutes.

Two decisions worth defending:

- **Chaos failures use their own breaker,** per team and per simulated outage. Otherwise anyone with a key could send the chaos header a few times and switch off a healthy provider for the whole company.
- **An open breaker never causes a failure by itself.** If every other model fails, the skipped ones are tried before giving up. This came from a real bug: failing provider A and then provider B left both breakers open, and the gateway returned a 502 with a healthy provider available. The regression test is `test_chaos_on_each_provider_in_turn_always_succeeds`.

Within one request, a 5xx is retried once on the same model after a short random pause. Then the request moves to another provider. A stream can switch until its first token arrives.

## How do you stop the cache from serving a wrong answer?

A similarity threshold alone cannot do it. These were measured with our embedding model:

| Pair | Similarity | Same question? |
|---|---|---|
| Is it safe / unsafe to eat raw chicken? | 0.984 | No |
| Can I cancel / not cancel my order? | 0.982 | No |
| convert USD to INR / INR to USD | 0.976 | No |
| Refund order 123 / 124 | 0.935 | No |
| How do I reset my password? / What are the steps to reset my password? | 0.926 | Yes |
| What is your refund policy? / Can you explain the refund policy? | 0.888 | Yes |

The wrong pairs score higher than the right ones, so there are four layers:

1. **Scope.** The team, model, system prompt, conversation so far and sampling settings must be identical. Only the last user message is matched by meaning.
2. **Never cached:** tool calls, messages where PII was redacted, time-sensitive questions, and replies that did not finish.
3. **Threshold:** 0.88 by default, set per team, along with the lifetime.
4. **Wording check** (`cache_guard.py`): numbers, IDs, quoted text, negation, word order around "to" and "from", and key words must agree.

When unsure it calls it a miss. That costs a fraction of a rupee, and a wrong answer costs trust. The price is a lower hit rate: "forgot my password, how do I change it" does not match "reset my password".

## What breaks first at 10x traffic?

1. **Provider rate limits.** Free tiers allow only a few requests per minute. Fallback hides this until every provider is limited, and then clients get 429s. Fix: paid tiers, more providers, several keys.
2. **Gateway CPU.** One Python process handled about 45 new streams a second in the load test while sharing 2 cores with everything else. Embedding and relaying chunks use most of it. The gateway keeps no state of its own, so run more copies. Postgres connections (8 per copy) are the next limit, and PgBouncer fixes that.
3. **The cache scan.** Each lookup scans every live entry in its scope, which is exact but grows with entries. At tens of thousands per scope, partition by team and add an HNSW index.
4. **Traces in Postgres.** Dashboard percentiles scan raw rows. Move traces to ClickHouse, or partition by day and pre-aggregate. Only the trace worker and `control/queries.py` would change.

Redis is the shared dependency. If it is down, the gateway returns a clear 503 instead of running without budgets. That is a choice: overspending silently is the problem this platform was built to stop. If Redis restarts empty, budgets are rebuilt from traces.

## How is the budget accurate under a burst?

Each request reserves its estimated cost atomically before the call, then replaces it with the provider's real token count. A request is admitted if the budget is not used up and, when others are running, if its estimate still fits. So a team can overshoot by one request, never by a burst. A reservation left behind by a crash expires after 5 minutes.

Gemini leaves thinking tokens out of `completion_tokens` but includes them in the total. The gateway bills the difference.

## Why can't the agent be talked into a bigger refund?

The rules are in `agent/shop.py`, not in the prompt. The model picks an order and a reason, and code decides the amount. The customer ID comes from the session, never from the model. Each order can be refunded once, enforced by a unique constraint. Anything above ₹1,000 goes to a person.

## A five-minute demo

1. **Refund agent:** choose "Simulate … down" and send "TOM-1001 came very late". The refund still completes, and every step shows the fallback.
2. Click a step to see the trace: gateway time, the failed attempts, then the one that answered.
3. **Evals:** compare versions 1 and 2 of `ticket-classifier` on two models, then make the winner live.
4. **Teams:** set a tiny budget, send two requests and show the 429.
5. **MCP:** ask "which team spent the most yesterday?"
