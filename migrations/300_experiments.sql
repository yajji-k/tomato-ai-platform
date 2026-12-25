-- An experiment tries a candidate model on part of a team's traffic.
--   shadow: users keep getting the usual answer; the candidate answers a copy in the background.
--   ab:     the candidate really answers its share of requests.
CREATE TABLE experiments (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id          uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name             text NOT NULL,
  kind             text NOT NULL CHECK (kind IN ('shadow', 'ab')),
  route            text,                                   -- null = all of the team's traffic
  candidate        text NOT NULL,                          -- "provider/model"
  percent          real NOT NULL CHECK (percent > 0 AND percent <= 100),
  judge_model      text,                                   -- shadow only; null = no judging
  budget_micro_inr bigint CHECK (budget_micro_inr >= 0),   -- shadow only; the platform pays
  created_at       timestamptz NOT NULL DEFAULT now(),
  stopped_at       timestamptz,
  CHECK (kind = 'ab' OR budget_micro_inr IS NOT NULL),
  CHECK (kind = 'shadow' OR (judge_model IS NULL AND budget_micro_inr IS NULL))
);
-- Two running experiments of one kind on the same traffic would muddle each other's numbers.
CREATE UNIQUE INDEX experiments_running ON experiments (team_id, kind, coalesce(route, ''))
  WHERE stopped_at IS NULL;

CREATE INDEX traces_experiment ON traces ((tags->>'experiment'), ts) WHERE tags ? 'experiment';

-- What users thought of an answer, sent by the app that showed it.
CREATE TABLE feedback (
  team_id    uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  trace_id   text NOT NULL,
  score      real NOT NULL CHECK (score BETWEEN 0 AND 1),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (team_id, trace_id)
);
