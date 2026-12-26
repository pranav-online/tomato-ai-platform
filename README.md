# Tomato AI Platform

One OpenAI-compatible gateway for every product team, with routing, fallback, budgets, a semantic cache, guardrails, a prompt registry, evals and tracing. A refund agent runs on top of it.

- [How it works, and answers to the walkthrough questions](docs/WALKTHROUGH.md)
- Live deployment: _add your URL_

![Overview dashboard](docs/overview.png)

## Architecture

```mermaid
flowchart LR
  apps[Product teams] --> gw[Gateway]
  agent[Refund agent] --> gw
  gw --> p1[Gemini]
  gw --> p2[Groq]
  gw <--> redis[(Redis: limits, budgets, breakers, exact cache)]
  gw <--> pg[(Postgres + pgvector: config, semantic cache, traces)]
  gw -. after the response .-> q[[Redis Stream]] --> tw[Trace worker] --> pg
  ui[Admin UI and MCP] --> cp[Control plane] --> pg
  cp -. config changed .-> gw
  ew[Eval worker] --> gw
```

| Service | Code | Job |
|---|---|---|
| Gateway | `tomato/gateway` | The hot path |
| Control plane | `tomato/control`, `web` | Admin API, admin UI, MCP server |
| Trace worker | `tomato/workers/traces.py` | Redis Stream to Postgres, in batches |
| Eval worker | `tomato/workers/evals.py` | Prompt version × model comparisons |
| Refund agent | `tomato/agent` | Reference app. Holds no provider keys |

## Run it

**With Docker**

```bash
cp .env.example .env      # add two provider keys and generate the four tokens
docker compose up --build
```

Open http://localhost:8080 and sign in with `ADMIN_TOKEN`. To try it without provider keys, use the built-in fake providers: `MOCK_PROVIDERS=1 docker compose --profile mock up --build`.

**Without Docker** (needs Python 3.13, Node 22, Redis, and Postgres 16 with pgvector)

```bash
pip install -r requirements-dev.txt && python scripts/fetch_model.py
(cd web && npm ci && npm run build)
. scripts/dev_env.sh && python -m tomato.allinone     # http://localhost:8000, token: dev-admin
```

**Deploy.** `render.yaml` is a Render Blueprint that runs everything in one container. Then check the live URL:

```bash
python scripts/smoke.py https://your-app.onrender.com
```

## Use it

```python
from openai import OpenAI
client = OpenAI(base_url="https://your-app/v1", api_key="tmt_...")
client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Hello"}])
```

`model` can be a model name, a policy (`cheapest`, `fastest`, `best`), one of the team's named routes, or anything else, which routes by the team's policy.

| Header or field | Effect |
|---|---|
| `X-Tomato-Chaos: fail-provider=<name>` | Treat that provider as down for this request. Separate several names with commas |
| `X-Tomato-Session` | Groups traces into a conversation and keeps a user in one A/B arm |
| `Cache-Control: no-cache` | Skip the cache |
| `tomato_prompt: {"name", "version"?, "variables"}` in the body | Use a registry prompt as the system message. Without a version, the live one |

Responses carry `x-tomato-trace-id`, `-provider`, `-model`, `-fallback`, `-cache` and, when not streaming, `-cost-inr`. Rate an answer with `POST /v1/feedback {"trace_id", "score"}`.

### Errors

| Status | Code | Meaning |
|---|---|---|
| 400 | `content_policy_violation` | A blocked topic |
| 401 | `invalid_api_key`, `missing_api_key` | |
| 429 | `rate_limit_exceeded` | Over the key's requests per minute. See `Retry-After` |
| 429 | `budget_exceeded` | The team's ₹ or token budget is used up |
| 429 | `budget_reserved` | Requests in flight have reserved what is left |
| 502 | `providers_unavailable` | Every model failed |
| 502 | `schema_validation_failed` | Still invalid JSON after one repair |
| 503 | `limits_unavailable` | Redis is down, so budgets cannot be enforced |

### Test hooks

`POST /api/eval/team` and `GET /api/eval/providers` exist only when `ENABLE_EVAL_HOOKS=1`. The first one creates keys without a login, so each team gets a ₹25 budget by default and creation is capped per hour. Turn the flag off after grading.

## Load test

50 concurrent streams for 60 seconds against fake providers with a 300 ms first token. Every prompt was different, so every request paid for redaction, embedding, a vector search and routing.

| | p50 | p95 |
|---|---|---|
| Overhead measured from outside (time to first token through the gateway minus direct) | 17 ms | **38 ms** |
| Overhead recorded in traces | 13 ms | **33 ms** |

2,811 streams completed, 0 errors, 2,811 of 2,811 traces stored. This was one gateway process on a 2-core machine that also ran Postgres, Redis, the workers, the fake providers and the load generator. Reproduce it with `. scripts/dev_env.sh` and `python loadtest/run.py --secs 60`.

The test earned its keep. The first run showed a p95 of 960 ms. Postgres had cached a query plan that re-parsed the 384-number query vector for every row it scanned, which only happened on a new database. See `_similar` in `tomato/gateway/cache.py`.

## Tests

```bash
pytest -q       # 103 tests; starts the whole platform against a throwaway database
```

They cover the OpenAI SDK, chaos on each provider, breaker states, concurrent budget bursts, cache lookalikes, PII in every message field, schema repair, promotion without a deploy, evals, the agent's rules, shadow traffic, A/B tests and MCP.

## Bonus features

- **MCP server** at `/mcp`, using the admin or viewer token as the bearer token. Ask "which team spent the most yesterday?" It is read-only.
- **A/B routing** between models or prompt versions, with latency, errors, cost and feedback for each arm.
- **PII in Hindi**: Devanagari digits, numbers spoken as words, Hinglish, and names and addresses in sentences like "मेरा नाम … है".

## Configuration

Models, prices and quality scores are in `config/models.yaml`. Prices are paid list prices even on a free tier, because at ₹0 a rupee budget would never trigger. The quality scores are starting guesses: replace them with your own eval results.

## Known limits

- Blocked topics are checked on the input and on complete replies. A streamed reply is not checked, because its text has already been sent.
- If a provider dies after a stream has started, the client gets a `stream_interrupted` error. Switching models mid-sentence would produce a broken answer.
- Hindi questions match the cache only on the same text, because the embedding model is English-first.
- `/agent` has no login so that it can be demoed. It works on mock orders, and its team budget caps the cost.
