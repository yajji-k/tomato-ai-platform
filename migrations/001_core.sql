CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE teams (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name             text NOT NULL UNIQUE,
  policy           text NOT NULL DEFAULT 'cheapest'
                   CHECK (policy IN ('cheapest', 'fastest', 'best')),
  budget_period    text NOT NULL DEFAULT 'month' CHECK (budget_period IN ('day', 'month')),
  budget_micro_inr bigint CHECK (budget_micro_inr >= 0),   -- null = no limit
  budget_tokens    bigint CHECK (budget_tokens >= 0),      -- null = no limit
  default_rpm      integer NOT NULL DEFAULT 600 CHECK (default_rpm >= 0),
  blocked_topics   text[] NOT NULL DEFAULT '{}',
  pii_redaction    boolean NOT NULL DEFAULT true,
  cache_enabled    boolean NOT NULL DEFAULT true,
  cache_threshold  real NOT NULL DEFAULT 0.90 CHECK (cache_threshold BETWEEN 0 AND 1),
  cache_ttl_s      integer NOT NULL DEFAULT 3600 CHECK (cache_ttl_s > 0),
  cache_epoch      integer NOT NULL DEFAULT 0,             -- bump to flush the team's cache
  is_eval          boolean NOT NULL DEFAULT false,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name        text NOT NULL DEFAULT 'default',
  key_hash    text NOT NULL UNIQUE,                        -- sha256 hex; the key is never stored
  prefix      text NOT NULL,                               -- first characters, for display
  rpm         integer CHECK (rpm >= 0),                    -- null = the team's default_rpm
  revoked_at  timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX api_keys_team ON api_keys (team_id);

-- A route is a model name a team can call, with its own policy and candidate models.
CREATE TABLE routes (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name        text NOT NULL,
  policy      text NOT NULL CHECK (policy IN ('cheapest', 'fastest', 'best')),
  models      text[] NOT NULL DEFAULT '{}',                -- "provider/model"; empty = all
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (team_id, name)
);

CREATE TABLE semantic_cache (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  context_key text NOT NULL,      -- hash of everything except the last user message
  query       text NOT NULL,      -- last user message, already redacted
  embedding   vector(384) NOT NULL,
  response    jsonb NOT NULL,
  cost_micro_inr bigint NOT NULL DEFAULT 0,
  expires_at  timestamptz NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
-- Team and context are matched exactly first, so few rows are left to compare. An approximate
-- vector index would filter after the search and could miss a team's own rows.
CREATE INDEX semantic_cache_lookup ON semantic_cache (team_id, context_key, expires_at);
CREATE INDEX semantic_cache_expiry ON semantic_cache (expires_at);

CREATE TABLE traces (
  trace_id          text PRIMARY KEY,
  kind              text NOT NULL DEFAULT 'request',
  ts                timestamptz NOT NULL,
  team_id           uuid NOT NULL,
  key_id            uuid,
  route             text NOT NULL,
  policy            text,
  requested_model   text NOT NULL,
  provider          text,
  model             text,
  status            text NOT NULL,
  http_status       integer NOT NULL,
  error_code        text,
  stream            boolean NOT NULL DEFAULT false,
  prompt_tokens     integer NOT NULL DEFAULT 0,
  completion_tokens integer NOT NULL DEFAULT 0,
  total_tokens      integer NOT NULL DEFAULT 0,
  usage_estimated   boolean NOT NULL DEFAULT false,
  cost_micro_inr    bigint NOT NULL DEFAULT 0,
  saved_micro_inr   bigint NOT NULL DEFAULT 0,
  latency_ms        real NOT NULL,
  ttft_ms           real,
  provider_ms       real NOT NULL DEFAULT 0,
  overhead_ms       real NOT NULL DEFAULT 0,
  cache             text NOT NULL DEFAULT 'off',
  cache_similarity  real,
  fallback          boolean NOT NULL DEFAULT false,
  attempts          jsonb NOT NULL DEFAULT '[]',
  pii               jsonb NOT NULL DEFAULT '{}',
  blocked_topic     text,
  schema_repaired   boolean NOT NULL DEFAULT false,
  prompt_name       text,
  prompt_version    integer,
  session_id        text,
  request_preview   text,
  response_preview  text,
  tags              jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX traces_team_ts ON traces (team_id, ts DESC);
CREATE INDEX traces_ts ON traces (ts DESC);
CREATE INDEX traces_session ON traces (session_id) WHERE session_id IS NOT NULL;
