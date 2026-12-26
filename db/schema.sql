CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
  id            BIGSERIAL PRIMARY KEY,
  name          TEXT UNIQUE NOT NULL,
  policy        TEXT NOT NULL DEFAULT 'cheapest' CHECK (policy IN ('cheapest','fastest','best')),
  budget_inr    NUMERIC,                 -- NULL = unlimited
  budget_tokens BIGINT,                  -- NULL = unlimited
  budget_period TEXT NOT NULL DEFAULT 'monthly' CHECK (budget_period IN ('daily','monthly','total')),
  blocked_topics TEXT[] NOT NULL DEFAULT '{}',
  cache_enabled BOOLEAN NOT NULL DEFAULT TRUE,
  cache_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.88 CHECK (cache_threshold BETWEEN 0 AND 1),
  cache_ttl_s   INT NOT NULL DEFAULT 3600 CHECK (cache_ttl_s > 0),
  shadow_model  TEXT,
  shadow_pct    INT NOT NULL DEFAULT 0 CHECK (shadow_pct BETWEEN 0 AND 100),
  is_eval       BOOLEAN NOT NULL DEFAULT FALSE,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
  id         BIGSERIAL PRIMARY KEY,
  team_id    BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  label      TEXT NOT NULL DEFAULT 'default',
  key_hash   TEXT UNIQUE NOT NULL,       -- sha256; the key itself is shown once and never stored
  prefix     TEXT NOT NULL,
  rpm        INT NOT NULL DEFAULT 60 CHECK (rpm >= 0),
  revoked_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Named routes: a client sends {"model": "<route name>"} and gets that route's policy.
CREATE TABLE IF NOT EXISTS routes (
  id      BIGSERIAL PRIMARY KEY,
  team_id BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name    TEXT NOT NULL,
  policy  TEXT NOT NULL CHECK (policy IN ('cheapest','fastest','best')),
  models  TEXT[] NOT NULL DEFAULT '{}',  -- empty = every active model
  UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS prompts (
  id           BIGSERIAL PRIMARY KEY,
  name         TEXT UNIQUE NOT NULL,
  live_version INT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS prompt_versions (
  prompt_id  BIGINT NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  version    INT NOT NULL,
  template   TEXT NOT NULL,              -- {{variable}} placeholders; immutable once written
  variables  TEXT[] NOT NULL DEFAULT '{}',
  note       TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (prompt_id, version)
);
CREATE TABLE IF NOT EXISTS prompt_promotions (
  id BIGSERIAL PRIMARY KEY,
  prompt_id BIGINT NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  from_version INT, to_version INT NOT NULL,
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS datasets (
  id BIGSERIAL PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  scorer TEXT NOT NULL DEFAULT 'exact' CHECK (scorer IN ('exact','contains','json','judge')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS dataset_items (
  id BIGSERIAL PRIMARY KEY,
  dataset_id BIGINT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  input TEXT NOT NULL, variables JSONB NOT NULL DEFAULT '{}', expected TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_runs (
  id BIGSERIAL PRIMARY KEY,
  prompt_id BIGINT NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  dataset_id BIGINT NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  versions INT[] NOT NULL, models TEXT[] NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed')),
  error TEXT, heartbeat_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), finished_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS eval_results (
  run_id BIGINT NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
  item_id BIGINT NOT NULL REFERENCES dataset_items(id) ON DELETE CASCADE,
  version INT NOT NULL, model TEXT NOT NULL,
  output TEXT, correct BOOLEAN, latency_ms REAL, tokens INT, cost_inr NUMERIC, trace_id TEXT, error TEXT,
  PRIMARY KEY (run_id, item_id, version, model)
);

-- A/B experiments. Each arm may pin a model, a prompt version, or both.
CREATE TABLE IF NOT EXISTS experiments (
  id BIGSERIAL PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  team_id BIGINT REFERENCES teams(id) ON DELETE CASCADE,
  prompt_name TEXT,
  a_model TEXT, a_version INT, b_model TEXT, b_version INT,
  split_b INT NOT NULL DEFAULT 50 CHECK (split_b BETWEEN 0 AND 100),
  active BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK (team_id IS NOT NULL OR prompt_name IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS traces (
  id TEXT PRIMARY KEY, ts TIMESTAMPTZ NOT NULL,
  team_id BIGINT, key_id BIGINT, session_id TEXT,
  kind TEXT NOT NULL DEFAULT 'chat',       -- chat | shadow | guardrail
  route TEXT, requested_model TEXT, provider TEXT, model TEXT,
  status TEXT NOT NULL, http_status INT, error TEXT,
  stream BOOLEAN NOT NULL DEFAULT FALSE,
  prompt_tokens INT NOT NULL DEFAULT 0, completion_tokens INT NOT NULL DEFAULT 0,
  usage_estimated BOOLEAN NOT NULL DEFAULT FALSE,
  cost_inr NUMERIC NOT NULL DEFAULT 0,
  latency_ms REAL, ttft_ms REAL, overhead_ms REAL,
  cache TEXT, cache_similarity REAL,
  fallback BOOLEAN NOT NULL DEFAULT FALSE, attempts JSONB NOT NULL DEFAULT '[]',
  repaired BOOLEAN NOT NULL DEFAULT FALSE, redactions JSONB NOT NULL DEFAULT '{}',
  prompt_name TEXT, prompt_version INT,
  experiment_id BIGINT, variant TEXT,
  shadow_of TEXT, shadow_similarity REAL,
  input_preview TEXT, output_preview TEXT  -- always redacted before leaving the gateway
);
CREATE INDEX IF NOT EXISTS traces_ts ON traces (ts DESC);
CREATE INDEX IF NOT EXISTS traces_team_ts ON traces (team_id, ts DESC);
CREATE INDEX IF NOT EXISTS traces_session ON traces (session_id, ts) WHERE session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS traces_shadow ON traces (shadow_of) WHERE shadow_of IS NOT NULL;
CREATE INDEX IF NOT EXISTS traces_exp ON traces (experiment_id, variant) WHERE experiment_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS feedback (
  trace_id TEXT PRIMARY KEY, team_id BIGINT NOT NULL, score REAL NOT NULL CHECK (score BETWEEN 0 AND 1),
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Exact scan inside (team, scope) on purpose: the btree narrows to a few hundred rows, and an
-- approximate index filtered afterwards can silently miss matches.
CREATE TABLE IF NOT EXISTS semantic_cache (
  id BIGSERIAL PRIMARY KEY,
  team_id BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  scope TEXT NOT NULL, query TEXT NOT NULL,
  embedding vector(384) NOT NULL, response JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS semantic_cache_scope ON semantic_cache (team_id, scope, expires_at);
CREATE INDEX IF NOT EXISTS semantic_cache_exp ON semantic_cache (expires_at);

-- Mock orders database, used only by the refund agent.
CREATE SCHEMA IF NOT EXISTS shop;
CREATE TABLE IF NOT EXISTS shop.orders (
  id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, customer_name TEXT NOT NULL, phone TEXT NOT NULL,
  restaurant TEXT NOT NULL, items JSONB NOT NULL, total_inr NUMERIC NOT NULL,
  status TEXT NOT NULL, placed_at TIMESTAMPTZ NOT NULL, promised_at TIMESTAMPTZ NOT NULL, delivered_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS shop.refunds (
  id BIGSERIAL PRIMARY KEY, order_id TEXT UNIQUE NOT NULL REFERENCES shop.orders(id),
  amount_inr NUMERIC NOT NULL, reason TEXT NOT NULL, session_id TEXT, at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS shop.escalations (
  id BIGSERIAL PRIMARY KEY, order_id TEXT, summary TEXT NOT NULL, session_id TEXT, at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS shop.sessions (
  id TEXT PRIMARY KEY, customer_id TEXT NOT NULL, messages JSONB NOT NULL DEFAULT '[]',
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
