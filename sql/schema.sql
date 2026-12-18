-- Mnemosyne canonical PostgreSQL schema.
-- Source: Mnemosyne-v2-Build-Blueprint.md, Part VI section 29 and Appendix A.

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS vector;

-- Store-wide schema version: only moves upward; an older release refuses a newer
-- store (postgres_engine.POSTGRES_SCHEMA_VERSION).
CREATE TABLE IF NOT EXISTS mnemosyne_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
INSERT INTO mnemosyne_meta(key, value) VALUES ('schema_version', '1')
  ON CONFLICT (key) DO UPDATE SET value = excluded.value
  WHERE (CASE WHEN mnemosyne_meta.value ~ '^[0-9]+$' THEN mnemosyne_meta.value::int END) < excluded.value::int;

CREATE TABLE IF NOT EXISTS tenants (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name TEXT NOT NULL UNIQUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS branches (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  name TEXT NOT NULL DEFAULT 'main',
  from_branch TEXT,
  kind TEXT NOT NULL DEFAULT 'scratch',
  head BYTEA,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, name)
);

CREATE TABLE IF NOT EXISTS evidence (
  cid BYTEA NOT NULL,
  branch TEXT NOT NULL DEFAULT 'main',
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  user_id UUID NOT NULL,
  session_id UUID,
  actor TEXT NOT NULL CHECK (actor IN ('user', 'assistant', 'tool', 'system', 'external')),
  source_type TEXT NOT NULL,
  source_identity TEXT,
  document_segment_id TEXT,
  retired_at TIMESTAMPTZ,
  content TEXT,
  content_pointer TEXT,
  modality TEXT NOT NULL DEFAULT 'text',
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  trust_tier SMALLINT NOT NULL DEFAULT 0,
  capability_tags TEXT[] NOT NULL DEFAULT '{}',
  sensitivity SMALLINT NOT NULL DEFAULT 0,
  signed_provenance JSONB,
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  embedding VECTOR(1024),
  embedding_partition TEXT NOT NULL DEFAULT 'none' CHECK (embedding_partition IN ('public', 'private', 'none')),
  lexeme TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', left(coalesce(content, ''), 300000))) STORED,
  temporal_lexeme TSVECTOR,
  anchor_version INTEGER NOT NULL DEFAULT 0,
  erased BOOLEAN NOT NULL DEFAULT false,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- Index a stable value instead of metadata. Recording a read can then
  -- reuse the existing vector and text index entries on this page.
  learning_prefix TEXT GENERATED ALWAYS AS (CASE
    WHEN branch = 'main' AND source_type = 'learning_turn' AND NOT erased AND retired_at IS NULL
      AND actor = 'user' AND length(metadata->>'prefix_hash') = 64
    THEN metadata->>'prefix_hash' END) STORED,
  PRIMARY KEY (tenant_id, branch, cid),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
) WITH (fillfactor = 80);

-- Additive migration: legacy evidence keeps its original content identity.
ALTER TABLE evidence ADD COLUMN IF NOT EXISTS document_segment_id TEXT;
ALTER TABLE evidence ADD COLUMN IF NOT EXISTS retired_at TIMESTAMPTZ;

-- Mutable source manifests are control records, never retrieval evidence.
CREATE TABLE IF NOT EXISTS documents (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL,
  owner_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  revision BIGINT NOT NULL CHECK (revision > 0),
  record JSONB NOT NULL CHECK (jsonb_typeof(record) = 'object'),
  PRIMARY KEY (tenant_id, branch, owner_id, document_id),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name) ON DELETE CASCADE
);

-- Preserve tool vectors for explicit history searches without inserting raw
-- output into the graph for ordinary recall. Existing broader indexes work too.
CREATE INDEX IF NOT EXISTS evidence_embedding_public_hnsw ON evidence USING hnsw (embedding vector_cosine_ops) WHERE embedding_partition = 'public'
  AND source_type NOT IN ('learning_tool_result', 'learning_host_amendment');
CREATE INDEX IF NOT EXISTS evidence_embedding_private_hnsw ON evidence USING hnsw (embedding vector_cosine_ops) WHERE embedding_partition = 'private'
  AND source_type NOT IN ('learning_tool_result', 'learning_host_amendment');
CREATE INDEX IF NOT EXISTS evidence_embedding_none_btree ON evidence (tenant_id, branch, created_at DESC, cid) WHERE embedding_partition = 'none';
CREATE INDEX IF NOT EXISTS evidence_null_embedding_fallback_idx ON evidence (tenant_id, branch, created_at DESC, cid) WHERE embedding IS NULL AND embedding_partition <> 'none' AND erased = false;
-- Every append probes erased rows to refuse replay; without this it scans the whole tenant.
CREATE INDEX IF NOT EXISTS evidence_erased_idx ON evidence (tenant_id, branch) WHERE erased;
-- 73 characters cover the learning turn's address before workspace and restatement suffixes.
CREATE INDEX IF NOT EXISTS evidence_erased_source ON evidence
  (tenant_id, branch, source_type, (left(coalesce(document_segment_id, ''), 73))) WHERE erased;
CREATE INDEX IF NOT EXISTS evidence_owner_lookup ON evidence (tenant_id, user_id, created_at, cid);
-- The generation budget reads across owners and vector partitions in this exact order.
CREATE INDEX IF NOT EXISTS evidence_branch_recent ON evidence (tenant_id, branch, created_at DESC, cid) WHERE NOT erased;
CREATE INDEX IF NOT EXISTS evidence_learning_session ON evidence
  (tenant_id, user_id, session_id, actor, trust_tier, created_at DESC)
  WHERE branch = 'main' AND source_type = 'learning_turn' AND NOT erased AND retired_at IS NULL;
-- Adding a stored column rewrites a populated table. Leave existing stores in place.
DO $$
BEGIN
  IF EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'evidence'::regclass
             AND attname = 'learning_prefix' AND attgenerated = 's' AND NOT attisdropped) THEN
    CREATE INDEX IF NOT EXISTS evidence_learning_prefix ON evidence
      (tenant_id, user_id, learning_prefix, session_id)
      WHERE learning_prefix IS NOT NULL;
  ELSE
    CREATE INDEX IF NOT EXISTS evidence_learning_prefix ON evidence
      (tenant_id, user_id, (metadata->>'prefix_hash'), session_id)
      WHERE branch = 'main' AND source_type = 'learning_turn' AND NOT erased AND retired_at IS NULL
        AND actor = 'user' AND length(metadata->>'prefix_hash') = 64;
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS assertions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  user_id UUID,
  branch TEXT NOT NULL DEFAULT 'main',
  subject TEXT NOT NULL,
  predicate TEXT NOT NULL,
  object TEXT NOT NULL,
  scope JSONB NOT NULL DEFAULT '{}'::jsonb,
  confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
  calibration JSONB NOT NULL DEFAULT '{}'::jsonb,
  calibrated_confidence REAL CHECK (calibrated_confidence IS NULL OR (calibrated_confidence >= 0 AND calibrated_confidence <= 1)),
  salience REAL NOT NULL DEFAULT 0.5,
  valid_from TIMESTAMPTZ NOT NULL DEFAULT now(),
  valid_to TIMESTAMPTZ,
  transaction_time TIMESTAMPTZ NOT NULL DEFAULT now(),
  recorded_time TIMESTAMPTZ NOT NULL DEFAULT now(),
  expired_at TIMESTAMPTZ,
  justification_id UUID,
  source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN ('candidate', 'active', 'superseded', 'contested', 'quarantined', 'retracted')),
  version INT NOT NULL DEFAULT 1,
  superseded_by UUID,
  trust_tier SMALLINT NOT NULL DEFAULT 0,
  sensitivity SMALLINT NOT NULL DEFAULT 0,
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  embedding VECTOR(1024),
  embedding_partition TEXT NOT NULL DEFAULT 'none' CHECK (embedding_partition IN ('public', 'private', 'none')),
  lexeme TSVECTOR,
  last_accessed TIMESTAMPTZ,
  access_count INT NOT NULL DEFAULT 0,
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name),
  CHECK (valid_to IS NULL OR valid_to > valid_from)
);

CREATE INDEX IF NOT EXISTS assertions_embedding_public_hnsw ON assertions USING hnsw (embedding vector_cosine_ops) WHERE embedding_partition = 'public';
CREATE INDEX IF NOT EXISTS assertions_embedding_private_hnsw ON assertions USING hnsw (embedding vector_cosine_ops) WHERE embedding_partition = 'private';
CREATE INDEX IF NOT EXISTS assertions_embedding_none_btree ON assertions (tenant_id, branch, status, valid_from DESC, id) WHERE embedding_partition = 'none';
-- Only out-of-policy rows need a vector repair on the next write.
-- Match the predicates in postgres_engine._vector_repair, including opt-outs.
CREATE INDEX IF NOT EXISTS evidence_vector_repair_idx ON evidence (tenant_id)
    WHERE embedding_partition IS NULL OR embedding_partition NOT IN ('public', 'private', 'none')
        OR (embedding_partition <> 'none' AND (erased OR sensitivity >= 4 OR access_policy ? 'unknown'
        OR access_policy->'restricted' = 'true'::jsonb OR access_policy->'hold' = 'true'::jsonb
        OR access_policy->'embed_ok' = 'false'::jsonb
        OR access_policy ? 'redact_fields' OR access_policy ? 'min_role_for_raw'))
        OR (embedding_partition = 'public' AND (sensitivity >= 2 OR COALESCE(access_policy->>'data_class', '') NOT IN ('', 'standard')))
        OR (embedding_partition = 'none' AND embedding IS NOT NULL);
CREATE INDEX IF NOT EXISTS assertions_vector_repair_idx ON assertions (tenant_id)
    WHERE embedding_partition IS NULL OR embedding_partition NOT IN ('public', 'private', 'none')
        OR (embedding_partition <> 'none' AND (status NOT IN ('active', 'candidate', 'contested') OR sensitivity >= 4 OR access_policy ? 'unknown'
        OR access_policy->'restricted' = 'true'::jsonb OR access_policy->'hold' = 'true'::jsonb
        OR access_policy->'embed_ok' = 'false'::jsonb
        OR access_policy ? 'redact_fields' OR access_policy ? 'min_role_for_raw'))
        OR (embedding_partition = 'public' AND (sensitivity >= 2 OR COALESCE(access_policy->>'data_class', '') NOT IN ('', 'standard')))
        OR (embedding_partition = 'none' AND embedding IS NOT NULL);
CREATE INDEX IF NOT EXISTS assertions_lexeme_gin ON assertions USING gin (lexeme);
CREATE INDEX IF NOT EXISTS assertions_redaction_lookup ON assertions (tenant_id, branch)
    WHERE access_policy ? 'redact_fields';
CREATE INDEX IF NOT EXISTS assertions_current ON assertions (tenant_id, subject, predicate, branch, status, valid_from DESC);
CREATE INDEX IF NOT EXISTS assertions_owner_entities ON assertions (tenant_id, branch, user_id, id)
    WHERE status IN ('active', 'superseded') AND calibration->>'epistemic_class' = 'direct_user'
    AND (predicate = 'entity_alias' OR calibration ? 'entity_mentions');
CREATE INDEX IF NOT EXISTS assertions_owner_commitments ON assertions (tenant_id, branch, user_id, id)
    WHERE predicate = 'commitment_state';
-- Citations on a result page. These expressions remain indexable for the tenant-scoped role.
CREATE INDEX IF NOT EXISTS assertions_source_first ON assertions (tenant_id, branch, (source_evidence_cids[1]))
  WHERE source_evidence_cids[1] IS NOT NULL;
CREATE INDEX IF NOT EXISTS assertions_source_second ON assertions (tenant_id, branch, (source_evidence_cids[2]))
  WHERE source_evidence_cids[2] IS NOT NULL;
CREATE INDEX IF NOT EXISTS assertions_source_tail ON assertions (tenant_id, branch, (source_evidence_cids[3]));

CREATE TABLE IF NOT EXISTS justifications (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  assertion_id UUID REFERENCES assertions(id) ON DELETE CASCADE,
  evidence_cids BYTEA[] NOT NULL DEFAULT '{}',
  rule TEXT,
  dependency_ids UUID[] NOT NULL DEFAULT '{}',
  kind TEXT NOT NULL DEFAULT 'support',
  label JSONB NOT NULL DEFAULT '{}'::jsonb,
  hypothesis_prob REAL CHECK (hypothesis_prob IS NULL OR (hypothesis_prob >= 0 AND hypothesis_prob <= 1))
);

CREATE TABLE IF NOT EXISTS entities (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  canonical TEXT NOT NULL,
  type TEXT NOT NULL DEFAULT 'unknown',
  summary TEXT,
  salience REAL NOT NULL DEFAULT 0.5,
  embedding VECTOR(1024),
  source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}',
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE entities ADD COLUMN IF NOT EXISTS source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}';
ALTER TABLE entities ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
CREATE UNIQUE INDEX IF NOT EXISTS entities_tenant_canonical_unique ON entities (tenant_id, canonical);

CREATE TABLE IF NOT EXISTS entity_aliases (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  alias TEXT NOT NULL,
  entity_id UUID NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  PRIMARY KEY (tenant_id, alias)
);

CREATE TABLE IF NOT EXISTS relations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL DEFAULT 'main',
  source TEXT NOT NULL,
  predicate TEXT NOT NULL,
  target TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0.7 CHECK (confidence >= 0 AND confidence <= 1),
  weight REAL NOT NULL DEFAULT 1.0,
  valid_from TIMESTAMPTZ NOT NULL DEFAULT now(),
  valid_to TIMESTAMPTZ,
  recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expired_at TIMESTAMPTZ,
  justification_id UUID,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'retracted')),
  source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}',
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name),
  CHECK (valid_to IS NULL OR valid_to > valid_from)
);

CREATE TABLE IF NOT EXISTS graph_ppr_cache (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL DEFAULT 'main',
  seed_hash TEXT NOT NULL,
  as_of_key TEXT NOT NULL,
  as_of TIMESTAMPTZ,
  relation_fingerprint TEXT NOT NULL,
  cache_depth INTEGER NOT NULL DEFAULT 0 CHECK (cache_depth >= 0),
  hits JSONB NOT NULL DEFAULT '[]'::jsonb,
  refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, branch, seed_hash, as_of_key),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
);

CREATE TABLE IF NOT EXISTS contradictions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  a UUID NOT NULL REFERENCES assertions(id) ON DELETE CASCADE,
  b UUID NOT NULL REFERENCES assertions(id) ON DELETE CASCADE,
  detected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  status TEXT NOT NULL DEFAULT 'open',
  resolution TEXT
);

CREATE INDEX IF NOT EXISTS contradictions_open ON contradictions (tenant_id, a, b) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS procedures (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  body TEXT NOT NULL,
  signature JSONB NOT NULL DEFAULT '{}'::jsonb,
  embedding VECTOR(1024),
  status TEXT NOT NULL DEFAULT 'candidate',
  version INT NOT NULL DEFAULT 1,
  superseded_by UUID,
  success_rate REAL,
  n_trials INT NOT NULL DEFAULT 0,
  validated_by UUID,
  source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS lessons (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  user_id UUID,
  lesson_type TEXT NOT NULL,
  failure_signature TEXT,
  content TEXT NOT NULL,
  votes INT NOT NULL DEFAULT 2,
  status TEXT NOT NULL DEFAULT 'candidate',
  source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}',
  embedding VECTOR(1024)
);

CREATE TABLE IF NOT EXISTS preferences (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  user_id UUID NOT NULL,
  category TEXT NOT NULL CHECK (category IN ('format', 'tone', 'workflow', 'tooling', 'domain', 'constraint')),
  statement TEXT NOT NULL,
  scope JSONB NOT NULL DEFAULT '{}'::jsonb,
  confidence REAL NOT NULL DEFAULT 0.7 CHECK (confidence >= 0 AND confidence <= 1),
  explicit BOOLEAN NOT NULL DEFAULT false,
  exceptions JSONB NOT NULL DEFAULT '{}'::jsonb,
  source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}',
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  valid_from TIMESTAMPTZ NOT NULL DEFAULT now(),
  valid_to TIMESTAMPTZ,
  status TEXT NOT NULL DEFAULT 'active',
  superseded_by UUID
);

CREATE INDEX IF NOT EXISTS preferences_replay ON preferences USING hash (statement) WHERE status = 'active';
-- The application role must be able to use this index under tenant RLS.
-- Python checks the full candidate text, including the Unicode fallback bucket.
ALTER TABLE preferences ADD COLUMN IF NOT EXISTS statement_prefix TEXT COLLATE "C"
    GENERATED ALWAYS AS (CASE WHEN statement COLLATE "C" ~ '[^ -~]' THEN ''
        ELSE lower(left(btrim(statement), 32) COLLATE "C") END) STORED;
CREATE INDEX IF NOT EXISTS preferences_normalized ON preferences (tenant_id, user_id, statement_prefix)
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS user_latent (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  user_id UUID NOT NULL,
  embedding VECTOR(1024),
  summary TEXT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE IF NOT EXISTS trajectories (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  user_id UUID,
  session_id UUID,
  task TEXT NOT NULL,
  steps JSONB NOT NULL DEFAULT '[]'::jsonb,
  outcome TEXT,
  reward REAL,
  memory_version BYTEA,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS self_model (
  id BIGSERIAL PRIMARY KEY,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  metric TEXT NOT NULL,
  policy_version TEXT NOT NULL,
  value REAL NOT NULL,
  metric_window TSTZRANGE NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_cases (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  origin TEXT NOT NULL,
  signature TEXT NOT NULL,
  query TEXT NOT NULL,
  expected JSONB NOT NULL,
  tier TEXT NOT NULL DEFAULT 'smoke',
  protected BOOLEAN NOT NULL DEFAULT false,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS resources (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  uri TEXT NOT NULL,
  version INT NOT NULL DEFAULT 1,
  content_hash BYTEA,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS merges (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  frm TEXT NOT NULL,
  into_ TEXT NOT NULL,
  report JSONB NOT NULL,
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS deletion_log (
  id BIGSERIAL PRIMARY KEY,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  evidence_cid BYTEA NOT NULL,
  requested_by TEXT NOT NULL,
  propagated JSONB NOT NULL,
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS conformal_calibration (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  memory_type TEXT NOT NULL,
  scores DOUBLE PRECISION[] NOT NULL DEFAULT '{}',
  target_coverage DOUBLE PRECISION NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, memory_type)
);

-- Preserve the decimal scores returned by older clients. Widening REAL
-- directly can change the quantile index for a coverage such as 0.9.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_attribute
             WHERE attrelid = 'conformal_calibration'::regclass
             AND attname = 'scores' AND atttypid = 'real[]'::regtype) THEN
    ALTER TABLE conformal_calibration
      ALTER COLUMN scores TYPE DOUBLE PRECISION[] USING scores::text::double precision[],
      ALTER COLUMN target_coverage TYPE DOUBLE PRECISION USING target_coverage::text::double precision;
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS isotonic_calibrators (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  memory_type TEXT NOT NULL,
  knots_x DOUBLE PRECISION[] NOT NULL,
  knots_y DOUBLE PRECISION[] NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, memory_type)
);

CREATE TABLE IF NOT EXISTS audit_log (
  id BIGSERIAL PRIMARY KEY,
  event_id TEXT,
  tenant_id UUID,
  actor TEXT,
  op TEXT NOT NULL,
  target_id UUID,
  trust_tier SMALLINT,
  capability_tags TEXT[] NOT NULL DEFAULT '{}',
  diff JSONB NOT NULL DEFAULT '{}'::jsonb,
  at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS event_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS audit_log_tenant_event_unique
  ON audit_log(tenant_id, event_id)
  WHERE event_id IS NOT NULL;

CREATE OR REPLACE FUNCTION mnemosyne_audit_log_append_only()
RETURNS trigger AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    -- erasure may blank a source-derived diff; every other column must stay identical
    IF NEW.diff = '{"source_payload_erased": true}'::jsonb
       AND to_jsonb(NEW) - 'diff' = to_jsonb(OLD) - 'diff' THEN
      RETURN NEW;
    END IF;
  END IF;
  RAISE EXCEPTION 'audit_log is append-only; % is not allowed', TG_OP
    USING ERRCODE = '42501';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only
  BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION mnemosyne_audit_log_append_only();

CREATE TABLE IF NOT EXISTS runtime_jobs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'retry', 'complete', 'dead')),
  attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts INT NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
  last_error TEXT,
  result JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS runtime_jobs_tenant_status_kind_idx
  ON runtime_jobs(tenant_id, status, kind, created_at);
-- Explicit JSON null must not fall through to score. Keep parity with _job_priority.
CREATE OR REPLACE FUNCTION mnemosyne_job_priority(body JSONB) RETURNS DOUBLE PRECISION
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog AS $$
DECLARE
  v JSONB := COALESCE(body #> '{write_priority,effective_score}', body #> '{write_priority,score}');
  s TEXT := v #>> '{}';
  score DOUBLE PRECISION;
BEGIN
  IF v = 'true'::jsonb THEN RETURN 1; END IF;
  IF s IS NULL OR s ~* '^[[:space:]]*[+-]?0[xob]' THEN RETURN 0; END IF;
  IF NOT pg_input_is_valid(s, 'double precision') THEN
    IF NOT pg_input_is_valid(s, 'numeric') THEN RETURN 0; END IF;
    s := GREATEST(0, LEAST(1, s::numeric))::text;
    IF NOT pg_input_is_valid(s, 'double precision') THEN RETURN 0; END IF;
  END IF;
  score := s::double precision;
  RETURN CASE WHEN score = 'NaN'::float8 THEN 0 ELSE GREATEST(0, LEAST(1, score)) END;
END;
$$;
CREATE INDEX IF NOT EXISTS runtime_jobs_priority
  ON runtime_jobs(tenant_id, mnemosyne_job_priority(payload) DESC, created_at, id) WHERE status IN ('queued','retry');
CREATE INDEX IF NOT EXISTS runtime_jobs_kind_priority
  ON runtime_jobs(tenant_id, kind, mnemosyne_job_priority(payload) DESC, created_at, id) WHERE status IN ('queued','retry');

-- Advisory question/answer views never enter the evidence or assertion plane.
CREATE TABLE IF NOT EXISTS mental_models (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL,
  model_id TEXT NOT NULL,
  version BIGINT NOT NULL CHECK (version > 0),
  record JSONB NOT NULL,
  PRIMARY KEY (tenant_id, branch, model_id),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name) ON DELETE CASCADE
);

-- Direct column equality lets the tenant-scoped role use the index under RLS.
-- A hash index also accepts long external owner identifiers.
ALTER TABLE mental_models ADD COLUMN IF NOT EXISTS model_owner TEXT COLLATE "C"
    GENERATED ALWAYS AS (record->>'owner_id') STORED;
CREATE INDEX IF NOT EXISTS mental_model_owner ON mental_models USING hash (model_owner);

CREATE TABLE IF NOT EXISTS runtime_state (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, key)
);

-- Working memory is transient, but it is still durable enough to survive a
-- request boundary. External ids remain lossless while tenant/session/item is
-- the composite identity used by the engine. Provenance is checked by the
-- write/read paths against evidence; no implicit promotion foreign key exists.
CREATE TABLE IF NOT EXISTS working_memory (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  session_id UUID NOT NULL,
  external_session_id TEXT NOT NULL,
  item_id TEXT NOT NULL,
  user_id UUID NOT NULL,
  external_user_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  task_id TEXT NOT NULL,
  content TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  trust_tier SMALLINT NOT NULL DEFAULT 0,
  capability_tags TEXT[] NOT NULL DEFAULT '{}',
  sensitivity SMALLINT NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired')),
  expired_at TIMESTAMPTZ,
  evidence_ids BYTEA[] NOT NULL DEFAULT '{}',
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  salience REAL NOT NULL DEFAULT 0.5,
  access_count INTEGER NOT NULL DEFAULT 0,
  last_accessed_at TIMESTAMPTZ,
  superseded_by TEXT,
  PRIMARY KEY (tenant_id, session_id, item_id),
  CHECK (expires_at > created_at),
  CHECK (expires_at <= created_at + interval '24 hours'),
  CHECK (
    (status = 'active' AND expired_at IS NULL AND cardinality(evidence_ids) > 0)
    OR (status = 'expired' AND expired_at IS NOT NULL)
  ),
  CHECK (jsonb_typeof(access_policy) = 'object'),
  CHECK (jsonb_typeof(metadata) = 'object'),
  CHECK (trust_tier BETWEEN 0 AND 5),
  CHECK (sensitivity >= 0),
  CHECK (salience >= 0.0 AND salience <= 1.0),
  CHECK (access_count >= 0),
  CHECK (last_accessed_at IS NULL OR (last_accessed_at >= created_at AND last_accessed_at <= expires_at))
);

CREATE INDEX IF NOT EXISTS working_memory_scope_created_idx
  ON working_memory(tenant_id, session_id, status, created_at DESC, item_id);
CREATE INDEX IF NOT EXISTS working_memory_expiry_idx
  ON working_memory(tenant_id, status, expires_at, external_session_id, item_id)
  WHERE status = 'active';
CREATE INDEX IF NOT EXISTS working_memory_eviction_idx
  ON working_memory(tenant_id, session_id, status, salience, created_at)
  WHERE status = 'active';

CREATE OR REPLACE FUNCTION mnemosyne_current_tenant()
RETURNS UUID
LANGUAGE sql
STABLE
AS $$
  SELECT nullif(current_setting('mnemosyne.tenant_id', true), '')::uuid
$$;

ALTER TABLE branches ENABLE ROW LEVEL SECURITY;
ALTER TABLE branches FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS branches_tenant_isolation ON branches;
CREATE POLICY branches_tenant_isolation ON branches
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE evidence FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS evidence_tenant_isolation ON evidence;
CREATE POLICY evidence_tenant_isolation ON evidence
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE assertions ENABLE ROW LEVEL SECURITY;
ALTER TABLE assertions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS assertions_tenant_isolation ON assertions;
CREATE POLICY assertions_tenant_isolation ON assertions
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE justifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE justifications FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS justifications_tenant_isolation ON justifications;
CREATE POLICY justifications_tenant_isolation ON justifications
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE entities ENABLE ROW LEVEL SECURITY;
ALTER TABLE entities FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS entities_tenant_isolation ON entities;
CREATE POLICY entities_tenant_isolation ON entities
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE entity_aliases ENABLE ROW LEVEL SECURITY;
ALTER TABLE entity_aliases FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS entity_aliases_tenant_isolation ON entity_aliases;
CREATE POLICY entity_aliases_tenant_isolation ON entity_aliases
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE relations ENABLE ROW LEVEL SECURITY;
ALTER TABLE relations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS relations_tenant_isolation ON relations;
CREATE POLICY relations_tenant_isolation ON relations
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE graph_ppr_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_ppr_cache FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS graph_ppr_cache_tenant_isolation ON graph_ppr_cache;
CREATE POLICY graph_ppr_cache_tenant_isolation ON graph_ppr_cache
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE contradictions ENABLE ROW LEVEL SECURITY;
ALTER TABLE contradictions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS contradictions_tenant_isolation ON contradictions;
CREATE POLICY contradictions_tenant_isolation ON contradictions
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE procedures ENABLE ROW LEVEL SECURITY;
ALTER TABLE procedures FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS procedures_tenant_isolation ON procedures;
CREATE POLICY procedures_tenant_isolation ON procedures
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE lessons ENABLE ROW LEVEL SECURITY;
ALTER TABLE lessons FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS lessons_tenant_isolation ON lessons;
CREATE POLICY lessons_tenant_isolation ON lessons
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE preferences FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS preferences_tenant_isolation ON preferences;
CREATE POLICY preferences_tenant_isolation ON preferences
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE user_latent ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_latent FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS user_latent_tenant_isolation ON user_latent;
CREATE POLICY user_latent_tenant_isolation ON user_latent
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE trajectories ENABLE ROW LEVEL SECURITY;
ALTER TABLE trajectories FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS trajectories_tenant_isolation ON trajectories;
CREATE POLICY trajectories_tenant_isolation ON trajectories
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE self_model ENABLE ROW LEVEL SECURITY;
ALTER TABLE self_model FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS self_model_tenant_isolation ON self_model;
CREATE POLICY self_model_tenant_isolation ON self_model
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE eval_cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE eval_cases FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS eval_cases_tenant_isolation ON eval_cases;
CREATE POLICY eval_cases_tenant_isolation ON eval_cases
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE resources ENABLE ROW LEVEL SECURITY;
ALTER TABLE resources FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS resources_tenant_isolation ON resources;
CREATE POLICY resources_tenant_isolation ON resources
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE merges ENABLE ROW LEVEL SECURITY;
ALTER TABLE merges FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS merges_tenant_isolation ON merges;
CREATE POLICY merges_tenant_isolation ON merges
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE deletion_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE deletion_log FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS deletion_log_tenant_isolation ON deletion_log;
CREATE POLICY deletion_log_tenant_isolation ON deletion_log
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE conformal_calibration ENABLE ROW LEVEL SECURITY;
ALTER TABLE conformal_calibration FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS conformal_calibration_tenant_isolation ON conformal_calibration;
CREATE POLICY conformal_calibration_tenant_isolation ON conformal_calibration
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE isotonic_calibrators ENABLE ROW LEVEL SECURITY;
ALTER TABLE isotonic_calibrators FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS isotonic_calibrators_tenant_isolation ON isotonic_calibrators;
CREATE POLICY isotonic_calibrators_tenant_isolation ON isotonic_calibrators
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS audit_log_tenant_isolation ON audit_log;
CREATE POLICY audit_log_tenant_isolation ON audit_log
  USING (tenant_id IS NULL OR tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id IS NULL OR tenant_id = mnemosyne_current_tenant());

ALTER TABLE runtime_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE runtime_jobs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS runtime_jobs_tenant_isolation ON runtime_jobs;
CREATE POLICY runtime_jobs_tenant_isolation ON runtime_jobs
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE runtime_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE runtime_state FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS runtime_state_tenant_isolation ON runtime_state;
CREATE POLICY runtime_state_tenant_isolation ON runtime_state
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE mental_models ENABLE ROW LEVEL SECURITY;
ALTER TABLE mental_models FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mental_models_tenant_isolation ON mental_models;
CREATE POLICY mental_models_tenant_isolation ON mental_models
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS documents_tenant_isolation ON documents;
CREATE POLICY documents_tenant_isolation ON documents
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

-- Prospective-memory intentions (W3 Phase 2). Tenant-scoped and RLS-isolated.
CREATE TABLE IF NOT EXISTS intentions (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  intention_id TEXT NOT NULL,
  user_id UUID NOT NULL,
  external_user_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  trigger_type TEXT NOT NULL CHECK (trigger_type IN ('exact_time', 'time_window', 'event', 'condition', 'dependency_completion')),
  trigger_expression JSONB NOT NULL,
  action JSONB NOT NULL DEFAULT '{}'::jsonb,
  due_at TIMESTAMPTZ NOT NULL,
  status TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'cancelled', 'fired')),
  priority TEXT NOT NULL DEFAULT 'normal',
  dependencies TEXT[] NOT NULL DEFAULT '{}',
  reschedule_history JSONB NOT NULL DEFAULT '[]'::jsonb,
  cancellation_state JSONB,
  evidence_ids BYTEA[] NOT NULL DEFAULT '{}',
  session_id TEXT,
  recurrence_policy JSONB NOT NULL DEFAULT '{"type":"none"}'::jsonb,
  recurrence_state JSONB NOT NULL DEFAULT '{"occurrence":0}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, intention_id)
);

DROP INDEX IF EXISTS intentions_fired_unique;

CREATE INDEX IF NOT EXISTS intentions_tenant_due_idx
  ON intentions (tenant_id, due_at, intention_id)
  WHERE status = 'scheduled';

ALTER TABLE intentions ENABLE ROW LEVEL SECURITY;
ALTER TABLE intentions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS intentions_tenant_isolation ON intentions;
CREATE POLICY intentions_tenant_isolation ON intentions
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

-- Durable, clock-independent idempotency receipts.  The operation is part of
-- the key so retries of the same logical transition have one winner without
-- relying on evaluation timestamps or audit-log timing.
CREATE TABLE IF NOT EXISTS intention_firing_receipts (
  tenant_id UUID NOT NULL,
  intention_id TEXT NOT NULL,
  operation TEXT NOT NULL CHECK (operation = 'fire'),
  canonical_event_id TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, intention_id, operation)
);

-- Receipts outlive intention erasure and are immutable idempotency evidence.
-- The named constraint is PostgreSQL's deterministic name for the historical
-- inline composite foreign key; dropping it is idempotent for upgraded stores.
ALTER TABLE intention_firing_receipts
  DROP CONSTRAINT IF EXISTS intention_firing_receipts_tenant_id_intention_id_fkey;

CREATE UNIQUE INDEX IF NOT EXISTS intention_firing_receipts_event_id_unique
  ON intention_firing_receipts (canonical_event_id);

CREATE OR REPLACE FUNCTION mnemosyne_intention_receipts_append_only()
RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'intention_firing_receipts is append-only; % is not allowed', TG_OP
    USING ERRCODE = '42501';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS intention_firing_receipts_append_only
  ON intention_firing_receipts;
CREATE TRIGGER intention_firing_receipts_append_only
  BEFORE UPDATE OR DELETE ON intention_firing_receipts
  FOR EACH ROW EXECUTE FUNCTION mnemosyne_intention_receipts_append_only();

ALTER TABLE intention_firing_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE intention_firing_receipts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS intention_firing_receipts_tenant_isolation
  ON intention_firing_receipts;
CREATE POLICY intention_firing_receipts_tenant_isolation
  ON intention_firing_receipts
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

-- Occurrence-aware receipts are additive: the legacy table, primary key, and
-- rows above remain untouched for upgraded deployments.
CREATE TABLE IF NOT EXISTS intention_firing_receipts_v2 (
  tenant_id UUID NOT NULL,
  intention_id TEXT NOT NULL,
  operation TEXT NOT NULL CHECK (operation = 'fire'),
  occurrence INTEGER NOT NULL CHECK (occurrence >= 0),
  canonical_event_id TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, intention_id, operation, occurrence)
);

CREATE UNIQUE INDEX IF NOT EXISTS intention_firing_receipts_v2_event_id_unique
  ON intention_firing_receipts_v2 (canonical_event_id);

CREATE OR REPLACE FUNCTION mnemosyne_intention_receipts_v2_append_only()
RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'intention_firing_receipts_v2 is append-only; % is not allowed', TG_OP
    USING ERRCODE = '42501';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS intention_firing_receipts_v2_append_only
  ON intention_firing_receipts_v2;
CREATE TRIGGER intention_firing_receipts_v2_append_only
  BEFORE UPDATE OR DELETE ON intention_firing_receipts_v2
  FOR EACH ROW EXECUTE FUNCTION mnemosyne_intention_receipts_v2_append_only();

ALTER TABLE intention_firing_receipts_v2 ENABLE ROW LEVEL SECURITY;
ALTER TABLE intention_firing_receipts_v2 FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS intention_firing_receipts_v2_tenant_isolation
  ON intention_firing_receipts_v2;
CREATE POLICY intention_firing_receipts_v2_tenant_isolation
  ON intention_firing_receipts_v2
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE working_memory ENABLE ROW LEVEL SECURITY;
ALTER TABLE working_memory FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS working_memory_tenant_isolation ON working_memory;
CREATE POLICY working_memory_tenant_isolation ON working_memory
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

-- ===========================================================================
-- Additive blueprint-parity columns (idempotent migration).
-- These are declared inline in the CREATE TABLE statements above for fresh
-- loads; the ADD COLUMN IF NOT EXISTS statements below bring pre-existing
-- deployments up to the canonical structure without a full reload. They are
-- additive-only (nullable or defaulted), so existing rows and the engine's
-- row->model converters (which read columns explicitly) are unaffected.
-- Rollback is a corresponding DROP COLUMN; no data is destroyed by adding.
-- ===========================================================================

-- assertions: I4 activation salience, I8 calibrated confidence, explicit recorded (transaction) time.
ALTER TABLE assertions ADD COLUMN IF NOT EXISTS salience REAL NOT NULL DEFAULT 0.5;
ALTER TABLE assertions ADD COLUMN IF NOT EXISTS calibrated_confidence REAL
  CHECK (calibrated_confidence IS NULL OR (calibrated_confidence >= 0 AND calibrated_confidence <= 1));
ALTER TABLE assertions ADD COLUMN IF NOT EXISTS recorded_time TIMESTAMPTZ NOT NULL DEFAULT now();

-- relations: edge weight, bitemporal recorded/expired time, belief-core link, lifecycle status.
ALTER TABLE relations ADD COLUMN IF NOT EXISTS weight REAL NOT NULL DEFAULT 1.0;
ALTER TABLE relations ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMPTZ NOT NULL DEFAULT now();
-- Insertion order (Local and SQLite iterate relations in it): rows one transaction writes share recorded_at.
ALTER TABLE relations ADD COLUMN IF NOT EXISTS insert_seq BIGINT GENERATED BY DEFAULT AS IDENTITY;
ALTER TABLE relations ADD COLUMN IF NOT EXISTS expired_at TIMESTAMPTZ;
ALTER TABLE relations ADD COLUMN IF NOT EXISTS justification_id UUID;
ALTER TABLE relations ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active'
  CHECK (status IN ('active', 'superseded', 'retracted'));

CREATE TABLE IF NOT EXISTS graph_ppr_cache (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL DEFAULT 'main',
  seed_hash TEXT NOT NULL,
  as_of_key TEXT NOT NULL,
  as_of TIMESTAMPTZ,
  relation_fingerprint TEXT NOT NULL,
  cache_depth INTEGER NOT NULL DEFAULT 0 CHECK (cache_depth >= 0),
  hits JSONB NOT NULL DEFAULT '[]'::jsonb,
  refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, branch, seed_hash, as_of_key),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
);

-- preferences: supersession pointer for revised preferences.
ALTER TABLE preferences ADD COLUMN IF NOT EXISTS superseded_by UUID;

-- The vector space (provider:model@dims) each item vector was written in; NULL predates stamps.
-- Evidence keeps it in metadata.embedding_space, knowledge pages in maintenance.embedding_space.
ALTER TABLE assertions ADD COLUMN IF NOT EXISTS embedding_space TEXT;
ALTER TABLE preferences ADD COLUMN IF NOT EXISTS embedding_space TEXT;

-- Branch copies record the row branch() copied them from, so merge finds a copy's original by
-- index instead of hashing every target row. Branches made before this are resolved on their
-- first merge (copy_origins_recorded stays false until then).
ALTER TABLE assertions ADD COLUMN IF NOT EXISTS branch_origin_id UUID;
ALTER TABLE branches ADD COLUMN IF NOT EXISTS copy_origins_recorded BOOLEAN NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS assertions_branch_origin ON assertions (tenant_id, branch, branch_origin_id)
  WHERE branch_origin_id IS NOT NULL;

-- Keep caller-facing owners even when an assertion or preference has no evidence.
-- Existing UUIDs remain authoritative. Readers can recover older labels from evidence.
ALTER TABLE assertions ADD COLUMN IF NOT EXISTS external_user_id TEXT;
ALTER TABLE preferences ADD COLUMN IF NOT EXISTS external_user_id TEXT;

-- intentions: retain the caller-facing user identifier alongside the stable
-- UUID used for relational ownership checks. Existing deployments predate the
-- external identifier; preserve their usable identity with the UUID text.
ALTER TABLE intentions ADD COLUMN IF NOT EXISTS external_user_id TEXT;
ALTER TABLE intentions ADD COLUMN IF NOT EXISTS session_id TEXT;
ALTER TABLE intentions ADD COLUMN IF NOT EXISTS recurrence_policy JSONB NOT NULL DEFAULT '{"type":"none"}'::jsonb;
ALTER TABLE intentions ADD COLUMN IF NOT EXISTS recurrence_state JSONB NOT NULL DEFAULT '{"occurrence":0}'::jsonb;
UPDATE intentions
SET external_user_id = user_id::text
WHERE external_user_id IS NULL;
ALTER TABLE intentions ALTER COLUMN external_user_id SET NOT NULL;

-- evidence: stored lexical tsvector (mirrors assertions.lexeme) + GIN index so
-- full-text search stops recomputing to_tsvector('english', content) per row
-- at query time. GENERATED ALWAYS pins the column to exactly the prior
-- query-time expression, keeping ranking inputs byte-identical; the engine
-- also applies this idempotently at runtime (_ensure_evidence_lexeme_schema).
-- The indexed text is capped so a large paste stays under the 1 MB tsvector
-- limit; a column generated by the older uncapped expression is rebuilt.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_attrdef d
    JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
    WHERE a.attrelid = to_regclass('evidence') AND a.attname = 'lexeme'
      AND position('300000' in pg_get_expr(d.adbin, d.adrelid)) = 0
  ) THEN
    ALTER TABLE evidence DROP COLUMN lexeme;
  END IF;
END $$;
ALTER TABLE evidence ADD COLUMN IF NOT EXISTS lexeme TSVECTOR
  GENERATED ALWAYS AS (to_tsvector('english', left(coalesce(content, ''), 300000))) STORED;
CREATE INDEX IF NOT EXISTS evidence_lexeme_gin ON evidence USING gin (lexeme);
CREATE INDEX IF NOT EXISTS evidence_redaction_lookup ON evidence (tenant_id, branch)
    WHERE access_policy ? 'redact_fields';
ALTER TABLE evidence ADD COLUMN IF NOT EXISTS temporal_lexeme TSVECTOR;
CREATE INDEX IF NOT EXISTS evidence_temporal_lexeme_gin ON evidence USING gin (temporal_lexeme);
-- Per-row temporal resolver version; rows an older release wrote stay 0 and are re-derived.
ALTER TABLE evidence ADD COLUMN IF NOT EXISTS anchor_version INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS evidence_anchor_version_idx ON evidence (tenant_id, anchor_version);

-- working_memory: salience, access_count, last_accessed_at, superseded_by
ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS salience REAL NOT NULL DEFAULT 0.5;
ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS access_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS last_accessed_at TIMESTAMPTZ;
ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS superseded_by TEXT;
CREATE INDEX IF NOT EXISTS working_memory_eviction_idx
  ON working_memory(tenant_id, session_id, status, salience, created_at)
  WHERE status = 'active';

-- ===========================================================================
-- Observations: First-class evolving observations with proof quotes and Zero-DELETE
-- ===========================================================================
CREATE TABLE IF NOT EXISTS observations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  observation_id TEXT NOT NULL,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL DEFAULT 'main',
  user_id TEXT NOT NULL,
  subject TEXT NOT NULL,
  topic TEXT NOT NULL,
  content TEXT NOT NULL,
  proof_quotes JSONB NOT NULL DEFAULT '[]'::jsonb,
  source_evidence_cids TEXT[] NOT NULL DEFAULT '{}',
  independent_source_count INT NOT NULL DEFAULT 1 CHECK (independent_source_count >= 0),
  corroboration_velocity REAL NOT NULL DEFAULT 0.0,
  contradiction_history JSONB NOT NULL DEFAULT '[]'::jsonb,
  freshness_watermark TIMESTAMPTZ,
  standing REAL NOT NULL DEFAULT 0.51 CHECK (standing >= 0.0 AND standing <= 1.0),
  salience REAL NOT NULL DEFAULT 0.5 CHECK (salience >= 0.0 AND salience <= 1.0),
  access_velocity REAL NOT NULL DEFAULT 0.0,
  access_count INT NOT NULL DEFAULT 0 CHECK (access_count >= 0),
  last_accessed_at TIMESTAMPTZ,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'retracted', 'quarantined', 'contested')),
  superseded_by TEXT,
  version INT NOT NULL DEFAULT 1 CHECK (version > 0),
  trust_tier SMALLINT NOT NULL DEFAULT 0,
  sensitivity SMALLINT NOT NULL DEFAULT 0,
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
);

CREATE UNIQUE INDEX IF NOT EXISTS observations_tenant_branch_obs_id_unique
  ON observations (tenant_id, branch, observation_id);
CREATE INDEX IF NOT EXISTS observations_tenant_subject_idx
  ON observations (tenant_id, branch, subject, status);
CREATE INDEX IF NOT EXISTS observations_tenant_topic_idx
  ON observations (tenant_id, branch, topic, status);
CREATE INDEX IF NOT EXISTS observations_by_time
  ON observations (tenant_id, branch, status, created_at, observation_id);

-- ===========================================================================
-- Knowledge Pages: Living wiki-style projections with markdown and inline citations
-- ===========================================================================
CREATE TABLE IF NOT EXISTS knowledge_pages (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  page_id TEXT NOT NULL,
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  branch TEXT NOT NULL DEFAULT 'main',
  user_id TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL,
  title TEXT NOT NULL,
  content_markdown TEXT NOT NULL,
  source_observation_ids TEXT[] NOT NULL DEFAULT '{}',
  source_assertion_ids TEXT[] NOT NULL DEFAULT '{}',
  source_evidence_cids TEXT[] NOT NULL DEFAULT '{}',
  tags JSONB NOT NULL DEFAULT '[]'::jsonb,
  version INT NOT NULL DEFAULT 1 CHECK (version > 0),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'stale', 'retired', 'archived', 'draft')),
  trust_tier SMALLINT NOT NULL DEFAULT 0,
  sensitivity SMALLINT NOT NULL DEFAULT 0,
  access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
);

ALTER TABLE knowledge_pages ADD COLUMN IF NOT EXISTS maintenance JSONB NOT NULL DEFAULT '{}'::jsonb;
-- Item vectors the runtime writes in any dimension (hence untyped VECTOR) with their vector space;
-- a least-privilege runtime role cannot add them on demand, so the privileged schema does.
ALTER TABLE preferences ADD COLUMN IF NOT EXISTS embedding VECTOR;
ALTER TABLE observations ADD COLUMN IF NOT EXISTS embedding VECTOR;
ALTER TABLE observations ADD COLUMN IF NOT EXISTS embedding_space TEXT;
ALTER TABLE knowledge_pages ADD COLUMN IF NOT EXISTS embedding VECTOR;
-- Hand-made page paths are unique per owner, not tenant-wide.
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_pages_tenant_branch_user_path_unique
  ON knowledge_pages (tenant_id, branch, user_id, path) WHERE status != 'retired' AND status != 'archived';
DROP INDEX IF EXISTS knowledge_pages_tenant_branch_path_unique;
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_pages_tenant_branch_page_id_unique
  ON knowledge_pages (tenant_id, branch, page_id);
CREATE INDEX IF NOT EXISTS knowledge_pages_by_path
  ON knowledge_pages (tenant_id, branch, status, path COLLATE "C", page_id);

-- Zero-DELETE Enforcement Triggers
CREATE OR REPLACE FUNCTION mnemosyne_observations_zero_delete()
RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'observations table enforces Zero-DELETE; records must be retracted or superseded via UPDATE, not deleted'
    USING ERRCODE = '42501';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS observations_zero_delete ON observations;
CREATE TRIGGER observations_zero_delete
  BEFORE DELETE ON observations
  FOR EACH ROW EXECUTE FUNCTION mnemosyne_observations_zero_delete();

CREATE OR REPLACE FUNCTION mnemosyne_knowledge_pages_zero_delete()
RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'knowledge_pages table enforces Zero-DELETE; records must be archived or retracted via UPDATE, not deleted'
    USING ERRCODE = '42501';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS knowledge_pages_zero_delete ON knowledge_pages;
CREATE TRIGGER knowledge_pages_zero_delete
  BEFORE DELETE ON knowledge_pages
  FOR EACH ROW EXECUTE FUNCTION mnemosyne_knowledge_pages_zero_delete();

-- RLS Enforcement
ALTER TABLE observations ENABLE ROW LEVEL SECURITY;
ALTER TABLE observations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS observations_tenant_isolation ON observations;
CREATE POLICY observations_tenant_isolation ON observations
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

ALTER TABLE knowledge_pages ENABLE ROW LEVEL SECURITY;
ALTER TABLE knowledge_pages FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS knowledge_pages_tenant_isolation ON knowledge_pages;
CREATE POLICY knowledge_pages_tenant_isolation ON knowledge_pages
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());


-- Engine-native experience records.
CREATE TABLE IF NOT EXISTS learning_receipts (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_receipts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_receipts_tenant_isolation ON learning_receipts;
CREATE POLICY learning_receipts_tenant_isolation ON learning_receipts
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());
CREATE TABLE IF NOT EXISTS learning_episodes (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_episodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_episodes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_episodes_tenant_isolation ON learning_episodes;
CREATE POLICY learning_episodes_tenant_isolation ON learning_episodes
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());
CREATE TABLE IF NOT EXISTS learning_credit (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_credit ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_credit FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_credit_tenant_isolation ON learning_credit;
CREATE POLICY learning_credit_tenant_isolation ON learning_credit
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());
CREATE TABLE IF NOT EXISTS learning_stats (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_stats ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_stats FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_stats_tenant_isolation ON learning_stats;
CREATE POLICY learning_stats_tenant_isolation ON learning_stats
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());
CREATE TABLE IF NOT EXISTS learning_artifacts (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_artifacts FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_artifacts_tenant_isolation ON learning_artifacts;
CREATE POLICY learning_artifacts_tenant_isolation ON learning_artifacts
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());
CREATE TABLE IF NOT EXISTS learning_defects (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_defects ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_defects FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_defects_tenant_isolation ON learning_defects;
CREATE POLICY learning_defects_tenant_isolation ON learning_defects
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());
CREATE TABLE IF NOT EXISTS learning_policy_state (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_key TEXT NOT NULL,
  payload JSONB NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (tenant_id, record_key)
);
ALTER TABLE learning_policy_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_policy_state FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_policy_state_tenant_isolation ON learning_policy_state;
CREATE POLICY learning_policy_state_tenant_isolation ON learning_policy_state
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

-- Per-row learning change log (keys only): a cached learning snapshot patches
-- the rows other connections changed instead of reloading every row.
CREATE TABLE IF NOT EXISTS learning_revisions (
  tenant_id UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
  revision BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_changes (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  record_table TEXT NOT NULL,
  record_key TEXT NOT NULL,
  revision BIGINT NOT NULL,
  PRIMARY KEY (tenant_id, record_table, record_key)
);
CREATE INDEX IF NOT EXISTS learning_changes_revision_idx ON learning_changes (tenant_id, revision);
ALTER TABLE learning_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_revisions FORCE ROW LEVEL SECURITY;
ALTER TABLE learning_changes ENABLE ROW LEVEL SECURITY;
ALTER TABLE learning_changes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS learning_revisions_tenant ON learning_revisions;
CREATE POLICY learning_revisions_tenant ON learning_revisions
  USING (tenant_id = mnemosyne_current_tenant()) WITH CHECK (tenant_id = mnemosyne_current_tenant());
DROP POLICY IF EXISTS learning_changes_tenant ON learning_changes;
CREATE POLICY learning_changes_tenant ON learning_changes
  USING (tenant_id = mnemosyne_current_tenant()) WITH CHECK (tenant_id = mnemosyne_current_tenant());

CREATE OR REPLACE FUNCTION mnemosyne_record_learning_change()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  change_tenant UUID;
  change_key TEXT;
  next_revision BIGINT;
BEGIN
  IF TG_OP = 'DELETE' THEN
    change_tenant := OLD.tenant_id;
    change_key := OLD.record_key;
  ELSE
    change_tenant := NEW.tenant_id;
    change_key := NEW.record_key;
  END IF;
  INSERT INTO learning_revisions(tenant_id, revision) VALUES (change_tenant, 1)
    ON CONFLICT(tenant_id) DO UPDATE SET revision = learning_revisions.revision + 1
    RETURNING revision INTO next_revision;
  INSERT INTO learning_changes(tenant_id, record_table, record_key, revision)
    VALUES (change_tenant, TG_TABLE_NAME, change_key, next_revision)
    ON CONFLICT(tenant_id, record_table, record_key) DO UPDATE SET revision = EXCLUDED.revision;
  RETURN NULL;
END;
$$;

DO $$
DECLARE learning_table TEXT;
BEGIN
  FOREACH learning_table IN ARRAY ARRAY['learning_receipts', 'learning_episodes', 'learning_credit',
      'learning_stats', 'learning_artifacts', 'learning_defects', 'learning_policy_state'] LOOP
    EXECUTE format('DROP TRIGGER IF EXISTS learning_change ON %I', learning_table);
    EXECUTE format('CREATE TRIGGER learning_change AFTER INSERT OR UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION mnemosyne_record_learning_change()', learning_table);
  END LOOP;
END;
$$;

-- Transactional source revisions serialize tenant source changes before commit.
-- A BIGSERIAL audit cursor alone can skip a transaction that commits out of order.
CREATE TABLE IF NOT EXISTS memory_source_revisions (
  tenant_id UUID PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
  revision BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_source_changes (
  tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  revision BIGINT NOT NULL,
  collection TEXT NOT NULL,
  branch TEXT NOT NULL,
  item_id TEXT NOT NULL,
  PRIMARY KEY (tenant_id, revision)
);
CREATE INDEX IF NOT EXISTS memory_source_changes_item_idx ON memory_source_changes (tenant_id, collection, item_id);
ALTER TABLE memory_source_revisions ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_source_revisions FORCE ROW LEVEL SECURITY;
ALTER TABLE memory_source_changes ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_source_changes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS memory_source_revisions_tenant ON memory_source_revisions;
CREATE POLICY memory_source_revisions_tenant ON memory_source_revisions
  USING (tenant_id = mnemosyne_current_tenant()) WITH CHECK (tenant_id = mnemosyne_current_tenant());
DROP POLICY IF EXISTS memory_source_changes_tenant ON memory_source_changes;
CREATE POLICY memory_source_changes_tenant ON memory_source_changes
  USING (tenant_id = mnemosyne_current_tenant()) WITH CHECK (tenant_id = mnemosyne_current_tenant());

CREATE OR REPLACE FUNCTION mnemosyne_record_source_change()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  source_row RECORD;
  source_branch TEXT;
  ignored CONSTANT JSONB := '{"embedding":null,"lexeme":null,"temporal_lexeme":null,"embedding_space":null,
                             "embedding_partition":null,"anchor_version":null,"access_count":null,
                             "last_accessed":null,"last_accessed_at":null,"salience":null}';
  batch_size BIGINT;
  removed TEXT[];
  next_revision BIGINT;
  source_tenant UUID;
  source_id TEXT;
  source_collection TEXT;
  old_cmp RECORD;
  new_cmp RECORD;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    -- Compare native values. Mask derived columns only, so new source fields
    -- automatically invalidate caches without serializing bodies and vectors.
    old_cmp := jsonb_populate_record(OLD, ignored);
    new_cmp := jsonb_populate_record(NEW, ignored);
    IF TG_TABLE_NAME = 'evidence' THEN
      IF jsonb_typeof(old_cmp.metadata->'lifecycle') = 'object' THEN
        old_cmp.metadata := old_cmp.metadata #- '{lifecycle,access_count}' #- '{lifecycle,last_accessed}';
      END IF;
      IF jsonb_typeof(new_cmp.metadata->'lifecycle') = 'object' THEN
        new_cmp.metadata := new_cmp.metadata #- '{lifecycle,access_count}' #- '{lifecycle,last_accessed}';
        IF new_cmp.metadata->'lifecycle' = '{}'::jsonb AND NOT old_cmp.metadata ? 'lifecycle' THEN
          new_cmp.metadata := new_cmp.metadata - 'lifecycle';
        END IF;
      END IF;
    END IF;
    IF old_cmp IS NOT DISTINCT FROM new_cmp THEN RETURN NULL; END IF;
  ELSIF TG_LEVEL = 'STATEMENT' THEN
    IF TG_TABLE_NAME='evidence' THEN
      SELECT tenant_id, branch, cid INTO source_row FROM mnemosyne_source_rows;
    ELSIF TG_TABLE_NAME='preferences' THEN
      SELECT tenant_id, id INTO source_row FROM mnemosyne_source_rows;
    ELSE
      SELECT tenant_id, branch, id INTO source_row FROM mnemosyne_source_rows;
    END IF;
    IF NOT FOUND THEN RETURN NULL; END IF;
    IF EXISTS (SELECT FROM mnemosyne_source_rows OFFSET 1) THEN
      -- Reserve once per tenant. Updating the same counter for every row in a
      -- large import repeatedly walks its own uncommitted tuple chain.
      -- Only these fixed expressions vary by table. No row values become SQL.
      FOR source_tenant, batch_size IN
        SELECT tenant_id, count(*) FROM mnemosyne_source_rows GROUP BY tenant_id ORDER BY tenant_id
      LOOP
        INSERT INTO memory_source_revisions(tenant_id, revision) VALUES (source_tenant, batch_size)
          ON CONFLICT (tenant_id) DO UPDATE SET revision = memory_source_revisions.revision + EXCLUDED.revision
          RETURNING revision INTO next_revision;
        IF TG_OP = 'DELETE' THEN
          IF TG_TABLE_NAME = 'evidence' THEN
            SELECT array_agg(encode(cid, 'hex')) INTO removed FROM mnemosyne_source_rows WHERE tenant_id=source_tenant;
          ELSE
            SELECT array_agg(id::text) INTO removed FROM mnemosyne_source_rows WHERE tenant_id=source_tenant;
          END IF;
          DELETE FROM memory_source_changes WHERE tenant_id=source_tenant
            AND collection=TG_TABLE_NAME AND item_id=ANY(removed);
          INSERT INTO memory_source_changes(tenant_id, revision, collection, branch, item_id)
            SELECT source_tenant, n, '*', '*', '*'
            FROM generate_series(next_revision - batch_size + 1, next_revision) n;
        ELSE
          EXECUTE format($batch$
            INSERT INTO memory_source_changes(tenant_id, revision, collection, branch, item_id)
            SELECT tenant_id, $2 + row_number() OVER (), $3, %s, %s
            FROM mnemosyne_source_rows WHERE tenant_id=$1
          $batch$, CASE WHEN TG_TABLE_NAME='preferences' THEN quote_literal('*') ELSE 'branch' END,
                   CASE WHEN TG_TABLE_NAME='evidence' THEN 'encode(cid,''hex'')' ELSE 'id::text' END)
          USING source_tenant, next_revision - batch_size, TG_TABLE_NAME::text;
        END IF;
      END LOOP;
      RETURN NULL;
    END IF;
  END IF;
  -- Single changes avoid converting source contents or embeddings to JSON.
  -- Preserve the before and after identities of a changed row.
  FOR side IN 1..(CASE WHEN TG_OP='UPDATE' THEN 2 ELSE 1 END) LOOP
    IF TG_LEVEL='ROW' THEN
      IF TG_OP='DELETE' OR (TG_OP='UPDATE' AND side=1) THEN source_row := OLD;
      ELSE source_row := NEW;
      END IF;
    END IF;
    source_tenant := source_row.tenant_id;
    IF TG_TABLE_NAME = 'evidence' THEN source_id := encode(source_row.cid, 'hex');
    ELSE source_id := source_row.id::text;
    END IF;
    IF TG_TABLE_NAME = 'preferences' OR TG_OP='DELETE' THEN source_branch := '*';
    ELSE source_branch := source_row.branch;
    END IF;
    source_collection := TG_TABLE_NAME;
    IF TG_OP = 'DELETE' THEN
      DELETE FROM memory_source_changes WHERE tenant_id = source_tenant
        AND collection = TG_TABLE_NAME AND item_id = source_id;
      source_collection := '*';
      source_id := '*';
    END IF;
    INSERT INTO memory_source_revisions(tenant_id, revision) VALUES (source_tenant, 1)
      ON CONFLICT(tenant_id) DO UPDATE SET revision = memory_source_revisions.revision + 1
      RETURNING revision INTO next_revision;
    INSERT INTO memory_source_changes(tenant_id, revision, collection, branch, item_id)
      VALUES (source_tenant, next_revision, source_collection,
              source_branch, source_id);
  END LOOP;
  RETURN NULL;
END;
$$;

DO $$
DECLARE source_table TEXT;
BEGIN
  FOREACH source_table IN ARRAY ARRAY['evidence', 'assertions', 'relations', 'preferences'] LOOP
    EXECUTE format('CREATE OR REPLACE TRIGGER memory_source_change AFTER UPDATE ON %I
                    FOR EACH ROW EXECUTE FUNCTION mnemosyne_record_source_change()', source_table);
    EXECUTE format('CREATE OR REPLACE TRIGGER memory_source_insert AFTER INSERT ON %I
                    REFERENCING NEW TABLE AS mnemosyne_source_rows
                    FOR EACH STATEMENT EXECUTE FUNCTION mnemosyne_record_source_change()', source_table);
    EXECUTE format('CREATE OR REPLACE TRIGGER memory_source_delete AFTER DELETE ON %I
                    REFERENCING OLD TABLE AS mnemosyne_source_rows
                    FOR EACH STATEMENT EXECUTE FUNCTION mnemosyne_record_source_change()', source_table);
  END LOOP;
END;
$$;

-- Existing installations apply this migration after roles.sql has run. Fresh
-- installations receive the same privileges from roles.sql's all-table grants.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_app') THEN
    GRANT SELECT, INSERT, UPDATE ON memory_source_revisions TO mnemosyne_app;
    GRANT SELECT, INSERT, DELETE ON memory_source_changes TO mnemosyne_app;
    GRANT SELECT, INSERT, UPDATE ON learning_revisions, learning_changes TO mnemosyne_app;
    GRANT SELECT, INSERT, UPDATE, DELETE ON isotonic_calibrators TO mnemosyne_app;
    GRANT SELECT ON mnemosyne_meta TO mnemosyne_app;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_consolidator') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON memory_source_revisions, memory_source_changes, isotonic_calibrators TO mnemosyne_consolidator;
    GRANT SELECT, INSERT, UPDATE, DELETE ON learning_revisions, learning_changes TO mnemosyne_consolidator;
    GRANT SELECT ON mnemosyne_meta TO mnemosyne_consolidator;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_readonly') THEN
    GRANT SELECT ON memory_source_revisions, memory_source_changes, isotonic_calibrators TO mnemosyne_readonly;
    GRANT SELECT ON learning_revisions, learning_changes TO mnemosyne_readonly;
    GRANT SELECT ON mnemosyne_meta TO mnemosyne_readonly;
  END IF;
END;
$$;

-- Derived per-segment vectors of long embedded evidence (char spans of its
-- content). Never exported or cited on their own: the evidence row stays the
-- hit and the unit of custody. They live exactly as long as the row's text and
-- own vector: the FK cascades a delete, and the trigger drops them on erasure
-- or any change to the text or vector, whichever path makes it.
CREATE TABLE IF NOT EXISTS evidence_segment_vectors (
  tenant_id UUID NOT NULL,
  branch TEXT NOT NULL,
  cid BYTEA NOT NULL,
  segment_index INTEGER NOT NULL CHECK (segment_index >= 0),
  char_start INTEGER NOT NULL CHECK (char_start >= 0),
  char_end INTEGER NOT NULL CHECK (char_end > char_start),
  embedding VECTOR(1024) NOT NULL,
  PRIMARY KEY (tenant_id, branch, cid, segment_index),
  FOREIGN KEY (tenant_id, branch, cid) REFERENCES evidence(tenant_id, branch, cid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS evidence_segment_vectors_hnsw ON evidence_segment_vectors USING hnsw (embedding vector_cosine_ops);
ALTER TABLE evidence_segment_vectors ENABLE ROW LEVEL SECURITY;
ALTER TABLE evidence_segment_vectors FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS evidence_segment_vectors_tenant_isolation ON evidence_segment_vectors;
CREATE POLICY evidence_segment_vectors_tenant_isolation ON evidence_segment_vectors
  USING (tenant_id = mnemosyne_current_tenant())
  WITH CHECK (tenant_id = mnemosyne_current_tenant());

CREATE OR REPLACE FUNCTION mnemosyne_drop_evidence_segment_vectors()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  DELETE FROM evidence_segment_vectors
  WHERE tenant_id = OLD.tenant_id AND branch = OLD.branch AND cid = OLD.cid;
  RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS evidence_segment_vectors_drop ON evidence;
CREATE TRIGGER evidence_segment_vectors_drop
  AFTER UPDATE OF embedding, content, erased, metadata ON evidence
  FOR EACH ROW
  WHEN (OLD.embedding IS DISTINCT FROM NEW.embedding OR OLD.content IS DISTINCT FROM NEW.content
        OR OLD.metadata->>'embedding_space' IS DISTINCT FROM NEW.metadata->>'embedding_space' OR NEW.erased)
  EXECUTE FUNCTION mnemosyne_drop_evidence_segment_vectors();

-- Existing installations apply this after roles.sql: the erasure cascade and
-- the trigger delete as the app group (see roles.sql's narrow DELETE grants).
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_app') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON evidence_segment_vectors TO mnemosyne_app;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_consolidator') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON evidence_segment_vectors TO mnemosyne_consolidator;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_readonly') THEN
    GRANT SELECT ON evidence_segment_vectors TO mnemosyne_readonly;
  END IF;
END;
$$;
