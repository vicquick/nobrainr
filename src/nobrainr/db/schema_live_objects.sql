-- Objects that existed only in the live database until 2026-12-24.
-- Taken from pg_dump --schema-only; safe to run again. Edit by hand from here on.

ALTER TABLE memories ADD COLUMN IF NOT EXISTS verified_at timestamp with time zone;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS verified_by text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS verification_method text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS claim_kind text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS max_staleness_days integer;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS applicable_to text[] DEFAULT ARRAY[]::text[];
ALTER TABLE memories ADD COLUMN IF NOT EXISTS supersedes uuid REFERENCES memories(id) ON DELETE SET NULL;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS superseded_by uuid REFERENCES memories(id) ON DELETE SET NULL;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS contradicted_by uuid REFERENCES memories(id) ON DELETE SET NULL;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS trust_score real;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS valid_from timestamp with time zone;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS valid_to timestamp with time zone;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS contradiction_checked_at timestamp with time zone;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS source_episode_id uuid;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS deep_audit_at timestamp with time zone;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS audit_findings jsonb;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS temporal_applicability text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS external_truth_url text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS external_verified_at timestamp with time zone;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS external_verdict text;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS external_evidence text;
ALTER TABLE community_summaries ADD COLUMN IF NOT EXISTS embedding vector(1024);
ALTER TABLE community_summaries ADD COLUMN IF NOT EXISTS embedding_model text;
ALTER TABLE entity_relations ADD COLUMN IF NOT EXISTS llm_reviewed_at timestamp with time zone;
ALTER TABLE entity_relations ADD COLUMN IF NOT EXISTS llm_verdict text;

-- updated_at means "what this memory says or how it is judged changed". Scores, reads
-- and tiers are rewritten by jobs all day: they made 81,574 of 289,000 rows look
-- fresh on 2026-12-24 and put old rows first wherever updated_at sorts.
DROP TRIGGER IF EXISTS trg_memories_updated_at ON memories;
CREATE TRIGGER trg_memories_updated_at
    BEFORE UPDATE OF content, summary, tags, category, confidence, metadata, source_ref,
        claim_kind, superseded_by, contradicted_by, valid_to, verified_at,
        external_verdict ON memories
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

CREATE TABLE IF NOT EXISTS llm_chew_metrics (
    id uuid DEFAULT uuidv7() NOT NULL,
    pipeline text NOT NULL,
    ran_at timestamp with time zone DEFAULT now() NOT NULL,
    items_processed integer DEFAULT 0 NOT NULL,
    items_skipped integer DEFAULT 0 NOT NULL,
    api_errors integer DEFAULT 0 NOT NULL,
    elapsed_ms integer DEFAULT 0 NOT NULL,
    notes text,
    CONSTRAINT llm_chew_metrics_pkey PRIMARY KEY (id)
);
CREATE SEQUENCE IF NOT EXISTS llm_slot_samples_id_seq;
CREATE TABLE IF NOT EXISTS llm_slot_samples (
    id bigint DEFAULT nextval('llm_slot_samples_id_seq'::regclass) NOT NULL,
    sampled_at timestamp with time zone DEFAULT now() NOT NULL,
    resident text,
    capacity integer,
    busy integer,
    swap_pending boolean,
    accepting boolean,
    cpu_busy integer,
    write_pending integer,
    gpu_used_mib integer,
    CONSTRAINT llm_slot_samples_pkey PRIMARY KEY (id)
);
CREATE TABLE IF NOT EXISTS probe_state (
    probe_name text NOT NULL,
    last_value bigint,
    last_seen_at timestamp with time zone DEFAULT now(),
    notes text,
    CONSTRAINT probe_state_pkey PRIMARY KEY (probe_name)
);
CREATE TABLE IF NOT EXISTS upstream_findings (
    id uuid DEFAULT uuidv7() NOT NULL,
    detected_at timestamp with time zone DEFAULT now() NOT NULL,
    source_url text NOT NULL,
    source_kind text NOT NULL,
    finding_type text NOT NULL,
    severity smallint NOT NULL,
    title text NOT NULL,
    detail text NOT NULL,
    evidence text,
    suggested_action text,
    related_memory_ids uuid[] DEFAULT ARRAY[]::uuid[],
    status text DEFAULT 'new'::text NOT NULL,
    notified_at timestamp with time zone,
    acknowledged_at timestamp with time zone,
    acted_on_at timestamp with time zone,
    dedup_key text,
    metadata jsonb DEFAULT '{}'::jsonb,
    CONSTRAINT upstream_findings_severity_chk CHECK (((severity >= 1) AND (severity <= 5))),
    CONSTRAINT upstream_findings_type_chk CHECK ((finding_type = ANY (ARRAY['drift'::text, 'improvement'::text, 'security'::text, 'deprecation'::text, 'breaking-change'::text]))),
    CONSTRAINT upstream_findings_pkey PRIMARY KEY (id)
);
CREATE TABLE IF NOT EXISTS upstream_watch_sources (
    id uuid DEFAULT uuidv7() NOT NULL,
    source_name text NOT NULL,
    url text NOT NULL,
    kind text NOT NULL,
    component text NOT NULL,
    context text,
    enabled boolean DEFAULT true NOT NULL,
    last_watched_at timestamp with time zone,
    last_finding_id uuid,
    watch_interval_hours integer DEFAULT 6 NOT NULL,
    notes text,
    relationship text DEFAULT 'dependency'::text NOT NULL,
    CONSTRAINT upstream_watch_sources_relationship_chk CHECK ((relationship = ANY (ARRAY['dependency'::text, 'reference'::text]))),
    CONSTRAINT upstream_watch_sources_pkey PRIMARY KEY (id),
    CONSTRAINT upstream_watch_sources_source_name_key UNIQUE (source_name),
    CONSTRAINT upstream_watch_sources_last_finding_id_fkey FOREIGN KEY (last_finding_id) REFERENCES upstream_findings(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS verification_probes (
    id uuid DEFAULT uuidv7() NOT NULL,
    probe_name text NOT NULL,
    claim_pattern text NOT NULL,
    tag_filter text[] DEFAULT ARRAY[]::text[],
    probe_type text NOT NULL,
    probe_command text NOT NULL,
    expected_regex text,
    claim_kind text NOT NULL,
    max_staleness_days integer DEFAULT 7 NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_run_at timestamp with time zone,
    last_run_status text,
    notes text,
    CONSTRAINT verification_probes_pkey PRIMARY KEY (id),
    CONSTRAINT verification_probes_probe_name_key UNIQUE (probe_name)
);
CREATE TABLE IF NOT EXISTS verification_log (
    id uuid DEFAULT uuidv7() NOT NULL,
    memory_id uuid,
    probe_id uuid,
    ran_at timestamp with time zone DEFAULT now() NOT NULL,
    result text NOT NULL,
    probe_output text,
    notes text,
    CONSTRAINT verification_log_pkey PRIMARY KEY (id),
    CONSTRAINT verification_log_memory_id_fkey FOREIGN KEY (memory_id) REFERENCES memories(id) ON DELETE CASCADE,
    CONSTRAINT verification_log_probe_id_fkey FOREIGN KEY (probe_id) REFERENCES verification_probes(id) ON DELETE SET NULL
);
SET LOCAL check_function_bodies = off;
CREATE OR REPLACE FUNCTION audit_entity_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO audit_log (table_name, row_id, operation, old_data)
        VALUES (TG_TABLE_NAME, OLD.id::text, 'DELETE',
                jsonb_build_object('name', OLD.name, 'entity_type', OLD.entity_type,
                                   'mention_count', OLD.mention_count));
        RETURN OLD;
    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO audit_log (table_name, row_id, operation, new_data)
        VALUES (TG_TABLE_NAME, NEW.id::text, 'INSERT',
                jsonb_build_object('name', NEW.name, 'entity_type', NEW.entity_type));
        RETURN NEW;
    ELSIF TG_OP = 'UPDATE' THEN
        -- Only log if name or entity_type changed (skip embedding/community/mention noise)
        IF OLD.name IS DISTINCT FROM NEW.name
           OR OLD.entity_type IS DISTINCT FROM NEW.entity_type
           OR OLD.canonical_name IS DISTINCT FROM NEW.canonical_name THEN
            INSERT INTO audit_log (table_name, row_id, operation, old_data, new_data)
            VALUES (TG_TABLE_NAME, NEW.id::text, 'UPDATE',
                    jsonb_build_object('name', OLD.name, 'entity_type', OLD.entity_type),
                    jsonb_build_object('name', NEW.name, 'entity_type', NEW.entity_type));
        END IF;
        RETURN NEW;
    END IF;
    RETURN NULL;
END;
$$;
CREATE OR REPLACE FUNCTION audit_relation_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO audit_log (table_name, row_id, operation, old_data)
        VALUES ('entity_relations', OLD.id::text, 'DELETE',
                jsonb_build_object('relationship_type', OLD.relationship_type,
                                   'source', OLD.source_entity_id, 'target', OLD.target_entity_id));
        RETURN OLD;
    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO audit_log (table_name, row_id, operation, new_data)
        VALUES ('entity_relations', NEW.id::text, 'INSERT',
                jsonb_build_object('relationship_type', NEW.relationship_type,
                                   'source', NEW.source_entity_id, 'target', NEW.target_entity_id));
        RETURN NEW;
    END IF;
    RETURN NULL;
END;
$$;
CREATE OR REPLACE FUNCTION check_progress(name text, current_val bigint) RETURNS text
    LANGUAGE plpgsql
    AS $$
DECLARE
    prev_val bigint;
    verdict text;
BEGIN
    SELECT last_value INTO prev_val FROM probe_state WHERE probe_name = name;
    IF prev_val IS NULL THEN
        verdict := 'OK';  -- first run, no prior baseline
    ELSIF current_val > prev_val THEN
        verdict := 'PROGRESS';
    ELSIF current_val = prev_val THEN
        verdict := 'OK';
    ELSE
        verdict := 'SHRINKING';
    END IF;
    INSERT INTO probe_state (probe_name, last_value, last_seen_at)
    VALUES (name, current_val, now())
    ON CONFLICT (probe_name) DO UPDATE SET last_value = EXCLUDED.last_value, last_seen_at = now();
    RETURN verdict;
END
$$;
CREATE OR REPLACE FUNCTION compute_trust_score(memory_id uuid) RETURNS real
    LANGUAGE sql STABLE
    AS $$
    WITH m AS (
        SELECT id, verified_at, claim_kind, max_staleness_days,
               contradicted_by, source_type, stability,
               superseded_by, valid_to,
               external_truth_url, external_verified_at, external_verdict
          FROM memories WHERE memories.id = compute_trust_score.memory_id
    ),
    safety AS (
        SELECT CASE
            WHEN (SELECT superseded_by  FROM m) IS NOT NULL THEN 0.0::real
            WHEN (SELECT valid_to FROM m) IS NOT NULL AND (SELECT valid_to FROM m) < now() THEN 0.1::real
            WHEN (SELECT contradicted_by FROM m) IS NOT NULL THEN 0.3::real
            ELSE 1.0::real
        END AS s
    ),
    outcome AS (
        SELECT COALESCE(
            AVG(CASE WHEN was_useful THEN 1.0 ELSE 0.0 END)::real,
            0.5::real
        ) AS o
        FROM memory_outcomes mo
        WHERE mo.memory_id = (SELECT id FROM m)
          AND mo.created_at > now() - interval '30 days'
    ),
    ext AS (
        SELECT CASE
            WHEN (SELECT external_truth_url FROM m) IS NULL THEN NULL::real
            ELSE external_trust_factor((SELECT external_verified_at FROM m), (SELECT external_verdict FROM m))
        END AS f
    )
    SELECT
        ( 0.40 * verification_freshness((SELECT verified_at FROM m),
                                        (SELECT claim_kind FROM m),
                                        (SELECT max_staleness_days FROM m))
        + 0.25 * (SELECT s FROM safety)
        + 0.20 * (SELECT o FROM outcome)
        + 0.10 * source_tier_weight((SELECT source_type FROM m))
        + 0.05 * COALESCE((SELECT stability FROM m), 0.5)
        -- External factor applies as a multiplicative dampener when it's present and bad.
        -- Keeps the additive formula simple but lets external verdict drag a memory's trust
        -- down hard if upstream is gone or outdated.
        ) * COALESCE((SELECT f FROM ext), 1.0)::real AS final_score
$$;
CREATE OR REPLACE FUNCTION default_max_staleness_days(kind text) RETURNS integer
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT CASE kind
        WHEN 'code-state'      THEN 1
        WHEN 'infra-state'     THEN 7
        WHEN 'preference'      THEN 90
        WHEN 'design-decision' THEN 365
        WHEN 'reference'       THEN 30
        WHEN 'fact'            THEN 90
        WHEN 'incident-fix'    THEN NULL          -- never decays
        WHEN 'historical'      THEN NULL          -- immutable
        ELSE 30
    END
$$;
CREATE OR REPLACE FUNCTION external_trust_factor(external_verified_at timestamp with time zone, external_verdict text) RETURNS real
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT CASE
        WHEN external_verified_at IS NULL THEN 0.5::real            -- no external check yet, neutral
        WHEN external_verified_at < now() - interval '60 days' THEN 0.3::real  -- check too old
        WHEN external_verdict = 'still-current'   THEN 1.0::real
        WHEN external_verdict = 'partially-stale' THEN 0.5::real
        WHEN external_verdict = 'outdated'        THEN 0.1::real
        WHEN external_verdict = 'gone'            THEN 0.0::real
        ELSE 0.5::real
    END
$$;
CREATE OR REPLACE FUNCTION memory_at(at timestamp with time zone) RETURNS TABLE(id uuid, summary text, claim_kind text, valid_from timestamp with time zone, valid_to timestamp with time zone, superseded_by uuid, trust_score real)
    LANGUAGE sql STABLE
    AS $$
    SELECT m.id, m.summary, m.claim_kind, m.valid_from, m.valid_to,
           m.superseded_by, m.trust_score
      FROM memories m
     WHERE m.valid_from <= at
       AND (m.valid_to IS NULL OR m.valid_to > at)
$$;
CREATE OR REPLACE FUNCTION recompute_trust_scores(batch_size integer DEFAULT 5000) RETURNS integer
    LANGUAGE plpgsql
    AS $$
DECLARE
    updated_rows integer := 0;
BEGIN
    WITH batch AS (
        SELECT id FROM memories
         WHERE trust_score IS NULL
            OR updated_at > now() - interval '1 hour'
         ORDER BY updated_at DESC
         LIMIT batch_size
    )
    UPDATE memories m
       SET trust_score = s.score
      FROM (SELECT id, compute_trust_score(id) AS score FROM batch) s
     WHERE m.id = s.id
       AND (m.trust_score IS NULL OR abs(m.trust_score - s.score) > 0.005);
    GET DIAGNOSTICS updated_rows = ROW_COUNT;
    RETURN updated_rows;
END
$$;
CREATE OR REPLACE FUNCTION source_tier_weight(stype text) RETURNS real
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT CASE stype
        WHEN 'manual' THEN 1.00 WHEN 'documentation' THEN 0.95
        WHEN 'session' THEN 0.85 WHEN 'agent' THEN 0.80
        WHEN 'agent_learning' THEN 0.75 WHEN 'cross_machine_insight' THEN 0.70
        WHEN 'claude' THEN 0.65 WHEN 'chatgpt' THEN 0.45
        WHEN 'crawl' THEN 0.40
        ELSE 0.50 END::real
$$;
CREATE OR REPLACE FUNCTION trg_set_valid_to_on_supersede() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.superseded_by IS NOT NULL AND OLD.superseded_by IS NULL THEN
        NEW.valid_to := COALESCE(NEW.valid_to,
            (SELECT created_at FROM memories WHERE id = NEW.superseded_by),
            now());
    END IF;
    RETURN NEW;
END
$$;
CREATE OR REPLACE FUNCTION verification_freshness(verified_at timestamp with time zone, kind text, override_days integer) RETURNS real
    LANGUAGE sql IMMUTABLE
    AS $$
    WITH params AS (
        SELECT COALESCE(override_days, default_max_staleness_days(kind)) AS days
    )
    SELECT CASE
        WHEN kind IN ('incident-fix','historical') THEN 1.0::real
        WHEN verified_at IS NULL THEN 0.30::real
        WHEN (SELECT days FROM params) IS NULL THEN 1.0::real
        ELSE GREATEST(
            0.0,
            LEAST(
                1.0,
                1.0 - (
                    EXTRACT(EPOCH FROM (now() - verified_at))
                    / (86400.0 * 2.0 * (SELECT days FROM params))
                )
            )
        )::real
    END
$$;
CREATE OR REPLACE FUNCTION welcome_back_digest(since timestamp with time zone DEFAULT (now() - '24:00:00'::interval)) RETURNS TABLE(section text, bullet text)
    LANGUAGE sql STABLE
    AS $$
WITH new_mem AS (
  SELECT 'New memory' AS section,
         '[' || claim_kind || '] ' || LEFT(summary, 100) AS bullet
    FROM memories
   WHERE created_at > since
     AND claim_kind IN ('code-state','infra-state','design-decision','incident-fix')
   ORDER BY created_at DESC LIMIT 30
), supersedes AS (
  SELECT 'Supersede' AS section,
         '[' || m_new.claim_kind || '] ' || LEFT(m_new.summary, 80) ||
           ' (was: ' || LEFT(m_old.summary, 50) || ')' AS bullet
    FROM memories m_new
    JOIN memories m_old ON m_new.supersedes = m_old.id
   WHERE m_new.created_at > since
), contradictions AS (
  SELECT 'Contradiction' AS section,
         LEFT(m1.summary, 60) || ' contradicts ' || LEFT(m2.summary, 60) AS bullet
    FROM memories m1
    JOIN memories m2 ON m1.contradicted_by = m2.id
   WHERE m1.updated_at > since
), drift AS (
  SELECT 'Probe drift' AS section,
         vp.probe_name || ' (' || count(DISTINCT vl.memory_id)::text || ' memories affected)' AS bullet
    FROM verification_log vl
    JOIN verification_probes vp ON vp.id = vl.probe_id
   WHERE vl.result = 'mismatch' AND vl.ran_at > since
   GROUP BY vp.probe_name
), pending AS (
  SELECT 'Pending auto-correction' AS section,
         LEFT(summary, 100) AS bullet
    FROM memory_write_queue
   WHERE tags @> ARRAY['auto-correction-pending']::text[] AND enqueued_at > since
)
SELECT section, bullet FROM new_mem
UNION ALL SELECT section, bullet FROM supersedes
UNION ALL SELECT section, bullet FROM contradictions
UNION ALL SELECT section, bullet FROM drift
UNION ALL SELECT section, bullet FROM pending
ORDER BY 1, 2;
$$;
CREATE INDEX IF NOT EXISTS idx_community_summaries_hnsw ON community_summaries USING hnsw (((embedding)::halfvec(1024)) halfvec_cosine_ops) WITH (m='16', ef_construction='64');
CREATE INDEX IF NOT EXISTS idx_entity_relations_review ON entity_relations USING btree (llm_reviewed_at NULLS FIRST, confidence);
CREATE INDEX IF NOT EXISTS idx_facts_embedding_hnsw ON memory_facts USING hnsw (((embedding)::halfvec(1024)) halfvec_cosine_ops) WITH (m='24', ef_construction='200');
CREATE INDEX IF NOT EXISTS idx_llm_chew_metrics_pipeline_time ON llm_chew_metrics USING btree (pipeline, ran_at DESC);
CREATE INDEX IF NOT EXISTS idx_llm_slot_samples_time ON llm_slot_samples USING btree (sampled_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_claim_kind ON memories USING btree (claim_kind) WHERE (claim_kind IS NOT NULL);
CREATE INDEX IF NOT EXISTS idx_memories_contradicted_by ON memories USING btree (contradicted_by) WHERE (contradicted_by IS NOT NULL);
CREATE INDEX IF NOT EXISTS idx_memories_contradiction_check ON memories USING btree (created_at) WHERE ((contradiction_checked_at IS NULL) AND (claim_kind = ANY (ARRAY['code-state'::text, 'infra-state'::text, 'fact'::text])));
CREATE INDEX IF NOT EXISTS idx_memories_deep_audit ON memories USING btree (deep_audit_at NULLS FIRST) WHERE (superseded_by IS NULL);
CREATE INDEX IF NOT EXISTS idx_memories_external_due ON memories USING btree (external_verified_at) WHERE ((external_truth_url IS NOT NULL) AND (superseded_by IS NULL));
CREATE INDEX IF NOT EXISTS idx_memories_external_url ON memories USING btree (external_truth_url) WHERE (external_truth_url IS NOT NULL);
CREATE INDEX IF NOT EXISTS idx_memories_needs_extraction ON memories USING btree (id) WHERE ((extraction_status IS NULL) OR (extraction_status = 'failed'::text));
CREATE INDEX IF NOT EXISTS idx_memories_search_keys_trgm ON memories USING gin (COALESCE(search_keys, ''::text) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_memories_source_episode ON memories USING btree (source_episode_id) WHERE (source_episode_id IS NOT NULL);
CREATE INDEX IF NOT EXISTS idx_memories_stale_candidates ON memories USING btree (claim_kind, verified_at) WHERE ((claim_kind = ANY (ARRAY['code-state'::text, 'infra-state'::text])) AND (superseded_by IS NULL));
CREATE INDEX IF NOT EXISTS idx_memories_superseded_by ON memories USING btree (superseded_by) WHERE (superseded_by IS NOT NULL);
-- trust_score has no index on purpose: with one, every changed score had to be
-- entered into both vector indexes as well. It was read 6 times in total.
DROP INDEX IF EXISTS idx_memories_trust_score;
CREATE INDEX IF NOT EXISTS idx_memories_validity ON memories USING btree (valid_from, valid_to) WHERE (claim_kind = ANY (ARRAY['code-state'::text, 'infra-state'::text, 'fact'::text]));
CREATE INDEX IF NOT EXISTS idx_memories_verified_at ON memories USING btree (verified_at);
CREATE INDEX IF NOT EXISTS idx_upstream_findings_dedup ON upstream_findings USING btree (dedup_key) WHERE (dedup_key IS NOT NULL);
CREATE INDEX IF NOT EXISTS idx_upstream_findings_recent ON upstream_findings USING btree (detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_upstream_findings_status_severity ON upstream_findings USING btree (status, severity DESC, detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_upstream_findings_type ON upstream_findings USING btree (finding_type, severity DESC, detected_at DESC);
CREATE INDEX IF NOT EXISTS idx_upstream_watch_due ON upstream_watch_sources USING btree (last_watched_at NULLS FIRST, watch_interval_hours) WHERE enabled;
CREATE INDEX IF NOT EXISTS idx_verification_log_memory ON verification_log USING btree (memory_id, ran_at DESC);
CREATE INDEX IF NOT EXISTS idx_verification_log_result ON verification_log USING btree (result, ran_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_upstream_findings_dedup_30d ON upstream_findings USING btree (dedup_key) WHERE ((dedup_key IS NOT NULL) AND (status = 'new'::text));
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'memories_valid_to_on_supersede') THEN
        CREATE TRIGGER memories_valid_to_on_supersede BEFORE UPDATE OF superseded_by ON memories FOR EACH ROW EXECUTE FUNCTION trg_set_valid_to_on_supersede();
    END IF;
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_audit_entity_lifecycle') THEN
        CREATE TRIGGER trg_audit_entity_lifecycle AFTER INSERT OR DELETE OR UPDATE ON entities FOR EACH ROW EXECUTE FUNCTION audit_entity_lifecycle();
    END IF;
END $$;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_audit_relation_lifecycle') THEN
        CREATE TRIGGER trg_audit_relation_lifecycle AFTER INSERT OR DELETE ON entity_relations FOR EACH ROW EXECUTE FUNCTION audit_relation_lifecycle();
    END IF;
END $$;
CREATE OR REPLACE VIEW contradiction_conflicts AS
 SELECT a.id AS memory_id,
    a.summary AS summary_a,
    b.id AS contradicting_id,
    b.summary AS summary_b,
    a.created_at AS created_a,
    b.created_at AS created_b,
    a.verified_at AS verified_a,
    b.verified_at AS verified_b
   FROM (memories a
     JOIN memories b ON ((a.contradicted_by = b.id)))
  WHERE (a.superseded_by IS NULL);
CREATE OR REPLACE VIEW critical_findings_open AS
 SELECT id,
    detected_at,
    finding_type,
    severity,
    title,
    suggested_action,
    source_url,
    related_memory_ids
   FROM upstream_findings
  WHERE ((severity >= 4) AND (status = ANY (ARRAY['new'::text, 'acknowledged'::text])))
  ORDER BY severity DESC, detected_at DESC;
CREATE OR REPLACE VIEW external_verification_due AS
 SELECT id,
    summary,
    external_truth_url,
    external_verified_at,
    external_verdict,
    access_count,
    tier,
    claim_kind
   FROM memories m
  WHERE ((external_truth_url IS NOT NULL) AND (superseded_by IS NULL) AND ((external_verified_at IS NULL) OR (external_verified_at < (now() - '7 days'::interval))))
  ORDER BY access_count DESC NULLS LAST, tier;
CREATE OR REPLACE VIEW graph_hubs AS
 SELECT e.id,
    e.canonical_name,
    e.entity_type,
    count(em.memory_id) AS memory_count
   FROM (entities e
     JOIN entity_memories em ON ((em.entity_id = e.id)))
  GROUP BY e.id, e.canonical_name, e.entity_type
 HAVING (count(em.memory_id) >= 50)
  ORDER BY (count(em.memory_id)) DESC;
CREATE OR REPLACE VIEW graph_orphans AS
 SELECT id,
    canonical_name,
    entity_type,
    created_at
   FROM entities e
  WHERE ((NOT (EXISTS ( SELECT 1
           FROM entity_memories em
          WHERE (em.entity_id = e.id)))) AND (created_at < (now() - '7 days'::interval)));
CREATE OR REPLACE VIEW llm_chew_eta AS
 WITH agg AS (
         SELECT llm_chew_metrics.pipeline,
            sum(llm_chew_metrics.items_processed) AS done_24h,
            ((sum(llm_chew_metrics.elapsed_ms))::double precision / (NULLIF(sum(llm_chew_metrics.items_processed), 0))::double precision) AS avg_ms_per_item,
            sum(llm_chew_metrics.api_errors) AS errors_24h
           FROM llm_chew_metrics
          WHERE (llm_chew_metrics.ran_at > (now() - '24:00:00'::interval))
          GROUP BY llm_chew_metrics.pipeline
        )
 SELECT 'community-summary'::text AS pipeline,
    (( SELECT count(*) AS count
           FROM ( SELECT DISTINCT entities.community_id
                   FROM entities
                  WHERE (entities.community_id IS NOT NULL)) c) - ( SELECT count(*) AS count
           FROM community_summaries)) AS remaining,
    COALESCE(( SELECT agg.done_24h
           FROM agg
          WHERE (agg.pipeline = 'community-summary'::text)), (0)::bigint) AS rate_24h
UNION ALL
 SELECT 'memory-deep-audit'::text AS pipeline,
    ( SELECT count(*) AS count
           FROM memories
          WHERE ((memories.deep_audit_at IS NULL) AND (memories.superseded_by IS NULL))) AS remaining,
    COALESCE(( SELECT agg.done_24h
           FROM agg
          WHERE (agg.pipeline = 'memory-deep-audit'::text)), (0)::bigint) AS rate_24h
UNION ALL
 SELECT 'relation-prune'::text AS pipeline,
    ( SELECT count(*) AS count
           FROM entity_relations
          WHERE (entity_relations.llm_reviewed_at IS NULL)) AS remaining,
    COALESCE(( SELECT agg.done_24h
           FROM agg
          WHERE (agg.pipeline = 'relation-prune'::text)), (0)::bigint) AS rate_24h
UNION ALL
 SELECT 'temporal-drift'::text AS pipeline,
    ( SELECT count(*) AS count
           FROM memories
          WHERE ((memories.temporal_applicability IS NULL) AND (memories.created_at < (now() - '60 days'::interval)) AND (memories.superseded_by IS NULL))) AS remaining,
    COALESCE(( SELECT agg.done_24h
           FROM agg
          WHERE (agg.pipeline = 'temporal-drift'::text)), (0)::bigint) AS rate_24h
UNION ALL
 SELECT 'contradiction-detect'::text AS pipeline,
    ( SELECT count(*) AS count
           FROM memories
          WHERE ((memories.contradiction_checked_at IS NULL) AND (memories.claim_kind = ANY (ARRAY['code-state'::text, 'infra-state'::text, 'fact'::text])))) AS remaining,
    COALESCE(( SELECT agg.done_24h
           FROM agg
          WHERE (agg.pipeline = 'contradiction-detect'::text)), (0)::bigint) AS rate_24h;
CREATE OR REPLACE VIEW recent_findings AS
 SELECT id,
    detected_at,
    finding_type,
    severity,
    title,
    suggested_action,
    source_url,
    status,
    "left"(detail, 200) AS detail_excerpt
   FROM upstream_findings
  WHERE (detected_at > (now() - '14 days'::interval))
  ORDER BY severity DESC, detected_at DESC;
CREATE OR REPLACE VIEW stale_memories AS
 SELECT id,
    claim_kind,
    verified_at,
    COALESCE(max_staleness_days, default_max_staleness_days(claim_kind)) AS staleness_days,
    access_count,
    tier,
    source_type,
    "left"(summary, 120) AS summary_excerpt
   FROM memories m
  WHERE ((claim_kind = ANY (ARRAY['code-state'::text, 'infra-state'::text, 'reference'::text, 'fact'::text])) AND (superseded_by IS NULL) AND ((verified_at IS NULL) OR (verified_at < (now() - ((COALESCE(max_staleness_days, default_max_staleness_days(claim_kind)))::double precision * '1 day'::interval)))))
  ORDER BY access_count DESC NULLS LAST, tier;
CREATE OR REPLACE VIEW upstream_watch_due AS
 SELECT id,
    source_name,
    url,
    kind,
    component,
    context,
    enabled,
    last_watched_at,
    last_finding_id,
    watch_interval_hours,
    notes,
    (COALESCE(last_watched_at, '1970-01-01 00:00:00+00'::timestamp with time zone) + ((watch_interval_hours)::double precision * '01:00:00'::interval)) AS next_due,
    relationship
   FROM upstream_watch_sources
  WHERE (enabled AND ((last_watched_at IS NULL) OR ((last_watched_at + ((watch_interval_hours)::double precision * '01:00:00'::interval)) < now())));
