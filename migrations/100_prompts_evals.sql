CREATE TABLE prompts (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL UNIQUE,
  description text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- A version is never edited. A change is a new version.
CREATE TABLE prompt_versions (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  prompt_id  uuid NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  version    integer NOT NULL,
  messages   jsonb NOT NULL,
  variables  text[] NOT NULL DEFAULT '{}',
  model      text NOT NULL DEFAULT 'auto',
  params     jsonb NOT NULL DEFAULT '{}',
  note       text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (prompt_id, version)
);

CREATE TABLE prompt_labels (
  prompt_id  uuid NOT NULL,
  label      text NOT NULL,
  version    integer NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (prompt_id, label),
  FOREIGN KEY (prompt_id, version) REFERENCES prompt_versions(prompt_id, version) ON DELETE CASCADE
);

-- Every label move, so "what was live at 3 pm?" has an answer.
CREATE TABLE prompt_label_history (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  prompt_id    uuid NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  label        text NOT NULL,
  from_version integer,
  to_version   integer NOT NULL,
  at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX prompt_label_history_prompt ON prompt_label_history (prompt_id, at DESC);

CREATE TABLE eval_datasets (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL UNIQUE,
  description text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE eval_cases (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dataset_id uuid NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
  position   integer NOT NULL,
  name       text NOT NULL DEFAULT '',
  variables  jsonb NOT NULL DEFAULT '{}',
  expected   jsonb NOT NULL,
  UNIQUE (dataset_id, position)
);

CREATE TABLE eval_runs (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  dataset_id   uuid NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
  prompt_id    uuid NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  versions     integer[] NOT NULL,
  models       text[] NOT NULL,
  status       text NOT NULL DEFAULT 'queued'
               CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
  total        integer NOT NULL,
  error        text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  started_at   timestamptz,
  finished_at  timestamptz,
  heartbeat_at timestamptz
);
CREATE INDEX eval_runs_open ON eval_runs (created_at) WHERE status IN ('queued', 'running');

CREATE TABLE eval_results (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id            uuid NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
  case_id           uuid NOT NULL REFERENCES eval_cases(id) ON DELETE CASCADE,
  prompt_version    integer NOT NULL,
  model             text NOT NULL,                 -- the model asked for
  served_model      text,                          -- "provider/model" that answered
  passed            boolean NOT NULL,
  score             real NOT NULL,
  checks            jsonb NOT NULL DEFAULT '[]',
  output            text,
  error             text,
  latency_ms        real,
  prompt_tokens     integer NOT NULL DEFAULT 0,
  completion_tokens integer NOT NULL DEFAULT 0,
  cost_micro_inr    bigint,                        -- from the trace; null until it lands
  trace_id          text,
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, case_id, prompt_version, model)  -- lets a restarted run skip finished work
);
