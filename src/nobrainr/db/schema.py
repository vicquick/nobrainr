"""Database schema initialization and migrations."""

import asyncio
import hashlib
import logging
from pathlib import Path

import asyncpg

from nobrainr.config import settings

logger = logging.getLogger("nobrainr")

SCHEMA_LOCK_ATTEMPTS = 20
SCHEMA_LOCK_PAUSE_S = 10

SCHEMA_SQL = f"""
-- Extensions
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;

-- Memories: the core knowledge entries
CREATE TABLE IF NOT EXISTS memories (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    content         text NOT NULL,
    summary         text,
    embedding       vector({settings.embedding_dimensions}),
    source_type     text NOT NULL DEFAULT 'manual',
    source_machine  text,
    source_ref      text,
    tags            text[] DEFAULT '{{}}'::text[],
    category        text,
    confidence      real DEFAULT 1.0,
    metadata        jsonb DEFAULT '{{}}'::jsonb,
    created_at      timestamptz DEFAULT now(),
    updated_at      timestamptz DEFAULT now(),
    -- v2 columns
    last_accessed_at timestamptz,
    access_count    integer DEFAULT 0,
    stability       real DEFAULT 1.0,
    importance      real DEFAULT 0.0,
    extraction_status text
);

-- Add v2 columns to existing tables (safe for re-runs)
ALTER TABLE memories ADD COLUMN IF NOT EXISTS last_accessed_at timestamptz;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS access_count integer DEFAULT 0;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS stability real DEFAULT 1.0;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS importance real DEFAULT 0.0;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS extraction_status text;

-- v3: Quality scoring columns
ALTER TABLE memories ADD COLUMN IF NOT EXISTS quality_score real;
-- v3b: Fact-augmented key expansion (LongMemEval pattern) — LLM-generated
--      alternative search keyphrases stored alongside content so memories
--      are findable from more query angles even with lazy single-word searches.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS search_keys TEXT;
-- Contextual BM25 column (2026-04-19, Anthropic contextual retrieval). The
-- contextual prefix is already prepended to the EMBEDDING input — this
-- column routes the same prefix into the FTS GIN index so keyword queries
-- also benefit from chunk-situating context. Documented 35% → 49% failure
-- reduction when both embeddings AND BM25 see the prefix, not just embed.
ALTER TABLE memories ADD COLUMN IF NOT EXISTS fts_context TEXT;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS quality_specificity smallint;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS quality_actionability smallint;
ALTER TABLE memories ADD COLUMN IF NOT EXISTS quality_self_containment smallint;

-- v4: Embedding versioning — track which model generated each embedding
ALTER TABLE memories ADD COLUMN IF NOT EXISTS embedding_model text DEFAULT '{settings.embedding_model}';

-- v5: Memory tiering (0=pinned, 1=hot, 2=standard, 3=cold)
ALTER TABLE memories ADD COLUMN IF NOT EXISTS tier smallint DEFAULT 2;
CREATE INDEX IF NOT EXISTS idx_memories_tier ON memories (tier);
-- 12.12.2026: memory_embedding_backfill (every 6 min) looks for rows without a
-- vector; partial index keeps that a few pages instead of a full scan (0 rows normally).
CREATE INDEX IF NOT EXISTS idx_memories_embedding_missing ON memories (created_at) WHERE embedding IS NULL;

-- HNSW index on halfvec for faster ANN search (~50% smaller than full-vector index).
-- qwen3-embedding-cpu outputs unit-norm 1024d vectors, so halfvec loses negligible
-- precision vs vector. Two indexes are maintained:
--   * The full index covers include_cold=True searches (rare; used by a few
--     GraphRAG paths).
--   * The partial index (tier < 3) is what every day-to-day hybrid search
--     actually walks — smaller graph, faster traversal, and pgvector 0.8+
--     knows to prefer it when the query's WHERE clause narrows to tier<3.
DROP INDEX IF EXISTS idx_memories_embedding_hnsw;
CREATE INDEX IF NOT EXISTS idx_memories_embedding_halfvec_hnsw
    ON memories USING hnsw ((embedding::halfvec({settings.embedding_dimensions})) halfvec_cosine_ops)
    WITH (m = 24, ef_construction = 200);
CREATE INDEX IF NOT EXISTS idx_memories_embedding_halfvec_hnsw_hot
    ON memories USING hnsw ((embedding::halfvec({settings.embedding_dimensions})) halfvec_cosine_ops)
    WITH (m = 24, ef_construction = 200)
    WHERE tier < 3 AND embedding IS NOT NULL;

-- GIN index for tag queries
CREATE INDEX IF NOT EXISTS idx_memories_tags
    ON memories USING gin (tags);

-- Index for category filtering
CREATE INDEX IF NOT EXISTS idx_memories_category
    ON memories (category);

-- Index for source filtering
CREATE INDEX IF NOT EXISTS idx_memories_source_type
    ON memories (source_type);

-- Index for source_machine filtering
CREATE INDEX IF NOT EXISTS idx_memories_source_machine
    ON memories (source_machine);

-- Index for extraction_status (backfill queries)
CREATE INDEX IF NOT EXISTS idx_memories_extraction_status
    ON memories (extraction_status);

-- Index for quality scoring queries (find unscored memories)
CREATE INDEX IF NOT EXISTS idx_memories_quality_score
    ON memories (quality_score) WHERE quality_score IS NULL;

-- Full-text search on content. Uses 'simple' dictionary + unaccent so
-- German/Dutch/Spanish/etc. memories index correctly. A wrapper expression
-- is required (unaccent is not IMMUTABLE by default) — we create an
-- IMMUTABLE wrapper and index through it. Old English-only index is
-- dropped explicitly since its name did not previously match this one.
DROP INDEX IF EXISTS idx_memories_content_fts_en;
-- IMMUTABLE wrapper around unaccent(). The single-arg form uses the default
-- 'unaccent' dictionary; the two-arg form needs a regdictionary, not text.
-- STABLE would be accurate (unaccent itself is STABLE because it reads the
-- dictionary) but we mark IMMUTABLE here so postgres lets us use it in index
-- expressions — the dictionary is effectively read-only at runtime.
-- IMPORTANT: schema-qualify 'public.unaccent' because CREATE INDEX runs with
-- a restricted search_path and would otherwise fail with
-- "function unaccent(text) does not exist".
CREATE OR REPLACE FUNCTION nb_unaccent(text) RETURNS text
    LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT
    AS $$ SELECT public.unaccent($1) $$;
-- Contextual BM25: the FTS index now includes fts_context (situational
-- prefix) alongside content + search_keys (fact-augmented key expansion).
-- Only an index without fts_context is dropped. An unconditional DROP here
-- rebuilt the index on every start and held memories exclusively locked for
-- the whole build: minutes without any memory or message (2026-12-24).
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_indexes
        WHERE schemaname = current_schema()
          AND indexname = 'idx_memories_content_fts'
          AND position('fts_context' IN indexdef) = 0
    ) THEN
        DROP INDEX idx_memories_content_fts;
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_memories_content_fts
    ON memories USING gin (
        to_tsvector(
            'simple',
            nb_unaccent(
                content || ' '
                || COALESCE(search_keys, '') || ' '
                || COALESCE(fts_context, '')
            )
        )
    );

-- Trigram index for fast ILIKE / similarity() fallback (names, short queries)
CREATE INDEX IF NOT EXISTS idx_memories_content_trgm
    ON memories USING gin (content gin_trgm_ops);

-- Index for timeline / recency queries
CREATE INDEX IF NOT EXISTS idx_memories_created_at
    ON memories (created_at DESC);

-- Exact-content dedup gate for importer/batch inserts (store_memory
-- skip_if_duplicate) and the write-queue classifier. md5 over content is
-- IMMUTABLE so it can be indexed directly; sha256 needs convert_to() which
-- is only STABLE.
CREATE INDEX IF NOT EXISTS idx_memories_source_ref_md5
    ON memories (source_ref, md5(content));

-- Ingest-time vs event-time (2026-06-11): created_at is event-time and can
-- be backdated by importers (ChatGPT convos carry their original date), so
-- "rows added recently" queries against created_at are wrong for retention
-- and anomaly logic. inserted_at is the wall-clock insert. Backfill for
-- pre-existing rows comes from the UUIDv7 id prefix
-- (scripts/migrations/2026-06-11-inserted-at-backfill.sql).
ALTER TABLE memories ADD COLUMN IF NOT EXISTS inserted_at timestamptz DEFAULT now();
CREATE INDEX IF NOT EXISTS idx_memories_inserted_at
    ON memories (inserted_at DESC);

-- Raw conversation archives
CREATE TABLE IF NOT EXISTS conversations_raw (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    source_type     text NOT NULL,
    source_file     text,
    title           text,
    messages        jsonb NOT NULL,
    message_count   int,
    imported_at     timestamptz DEFAULT now(),
    metadata        jsonb DEFAULT '{{}}'::jsonb,
    embedding       vector({settings.embedding_dimensions}),
    embedded_at     timestamptz,
    title_text      text
);

-- Two-layer commonplace (2026-05-05): raw conversations searchable
-- alongside distilled memories. embedding is on title + first 4000 chars
-- of concatenated messages (good enough for "find that thread about X"
-- without re-embedding 78MB of conversation text).
ALTER TABLE conversations_raw ADD COLUMN IF NOT EXISTS embedding vector({settings.embedding_dimensions});
ALTER TABLE conversations_raw ADD COLUMN IF NOT EXISTS embedded_at timestamptz;
ALTER TABLE conversations_raw ADD COLUMN IF NOT EXISTS title_text text;
CREATE INDEX IF NOT EXISTS idx_conversations_raw_source ON conversations_raw (source_type);
CREATE INDEX IF NOT EXISTS idx_conversations_raw_imported ON conversations_raw (imported_at DESC);

-- ──────────────────────────────────────────────
-- Observational Memory (Mastra-style, 2026-05-06)
-- ──────────────────────────────────────────────
-- Per-thread observation log: dense paraphrases of chat exchanges that
-- the Observer agent writes after each turn. The Reflector job
-- consolidates near-duplicates and ages out noise.
-- See docs/proposals/MASTRA_OM_PROPOSAL.md for the full design.
CREATE TABLE IF NOT EXISTS observation_logs (
    id            uuid DEFAULT uuidv7() PRIMARY KEY,
    thread_id     text NOT NULL,
    body          text NOT NULL,
    embedding     vector({settings.embedding_dimensions}),
    created_at    timestamptz DEFAULT now(),
    superseded_by uuid REFERENCES observation_logs(id),
    metadata      jsonb DEFAULT '{{}}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_observation_thread_active
    ON observation_logs (thread_id, created_at DESC)
    WHERE superseded_by IS NULL;
CREATE INDEX IF NOT EXISTS idx_observation_created
    ON observation_logs (created_at DESC);

-- ──────────────────────────────────────────────
-- Knowledge graph: entities
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS entities (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    name            text NOT NULL,
    entity_type     text NOT NULL,
    canonical_name  text NOT NULL,
    description     text,
    embedding       vector({settings.embedding_dimensions}),
    mention_count   integer DEFAULT 1,
    metadata        jsonb DEFAULT '{{}}'::jsonb,
    created_at      timestamptz DEFAULT now(),
    updated_at      timestamptz DEFAULT now()
);
ALTER TABLE entities ADD COLUMN IF NOT EXISTS embedding_model text DEFAULT '{settings.embedding_model}';

-- Columns written by the graph jobs (recompute_specificity, communities). Added here, once
-- at start, never by the jobs: ADD COLUMN IF NOT EXISTS locks the whole table even when
-- the column exists (13.12.2026: all reads of entities hung behind a job).
ALTER TABLE entities ADD COLUMN IF NOT EXISTS specificity float;
ALTER TABLE entities ADD COLUMN IF NOT EXISTS community_id integer;
CREATE INDEX IF NOT EXISTS idx_entities_specificity
    ON entities (specificity) WHERE specificity IS NOT NULL;

-- Unique constraint on canonical entity identity
DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_entities_canonical'
    ) THEN
        ALTER TABLE entities ADD CONSTRAINT uq_entities_canonical
            UNIQUE (canonical_name, entity_type);
    END IF;
END $$;

DROP INDEX IF EXISTS idx_entities_embedding_hnsw;
CREATE INDEX IF NOT EXISTS idx_entities_embedding_halfvec_hnsw
    ON entities USING hnsw ((embedding::halfvec({settings.embedding_dimensions})) halfvec_cosine_ops)
    WITH (m = 24, ef_construction = 200);

CREATE INDEX IF NOT EXISTS idx_entities_type
    ON entities (entity_type);

-- Trigram index for typo-tolerant entity name search (/api/graph/search)
CREATE INDEX IF NOT EXISTS idx_entities_name_trgm
    ON entities USING gin (canonical_name gin_trgm_ops);

-- Alnum-collapsed lookup for insert-time fuzzy entity resolution
-- (P2b-lite, 2026-07-08): punctuation/case twins reuse the existing
-- entity instead of forking. See find_or_create_entity.
CREATE INDEX IF NOT EXISTS idx_entities_alnum
    ON entities (entity_type, (regexp_replace(canonical_name, '[^a-z0-9]', '', 'g')));

-- ──────────────────────────────────────────────
-- Entity-memory junction
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS entity_memories (
    memory_id       uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    entity_id       uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    role            text NOT NULL DEFAULT 'mention',
    confidence      real DEFAULT 1.0,
    PRIMARY KEY (memory_id, entity_id, role)
);

CREATE INDEX IF NOT EXISTS idx_entity_memories_entity
    ON entity_memories (entity_id);

-- ──────────────────────────────────────────────
-- Entity relationships (knowledge graph edges)
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS entity_relations (
    id                  uuid DEFAULT uuidv7() PRIMARY KEY,
    source_entity_id    uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    target_entity_id    uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    relationship_type   text NOT NULL,
    confidence          real DEFAULT 1.0,
    source_memory       uuid REFERENCES memories(id) ON DELETE SET NULL,
    properties          jsonb DEFAULT '{{}}'::jsonb,
    valid               boolean DEFAULT true,
    created_at          timestamptz DEFAULT now()
);

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'uq_entity_relations'
    ) THEN
        ALTER TABLE entity_relations ADD CONSTRAINT uq_entity_relations
            UNIQUE (source_entity_id, target_entity_id, relationship_type);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_entity_relations_source
    ON entity_relations (source_entity_id);

CREATE INDEX IF NOT EXISTS idx_entity_relations_target
    ON entity_relations (target_entity_id);

-- FK indexes for deletes on memories (2026-10-15). Without them every
-- deleted memory seq-scanned entity_relations (~520k rows) and memories
-- for the ON DELETE actions: 1.6k deletes ran >4 min, <1s with these.
CREATE INDEX IF NOT EXISTS idx_entity_relations_source_memory
    ON entity_relations (source_memory) WHERE source_memory IS NOT NULL;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_name = 'memories' AND column_name = 'supersedes') THEN
        CREATE INDEX IF NOT EXISTS idx_memories_supersedes
            ON memories (supersedes) WHERE supersedes IS NOT NULL;
    END IF;
END $$;

-- Judged-but-unlinked entity pairs (2026-08-21).
--
-- cooccurrence_linking asks the LLM whether two co-occurring entities are
-- genuinely related. A "no" left no record of any kind, so the next run
-- fetched the identical top-N by shared_count and asked again — forever.
-- Measured before this table existed: two consecutive calls to
-- get_unlinked_cooccurrences returned the SAME 30 pairs (overlap 30/30)
-- while 77,141 candidate pairs waited behind them. The job burned ~270 LLM
-- calls/day re-judging those 30 and created ~0-2 relations.
--
-- Storing the verdict AND its reason makes rejections skippable and
-- auditable: a wrongly-rejected pair can be found and requeued by deleting
-- its row, instead of being invisible. Pairs are stored with the smaller
-- uuid first so (a,b) and (b,a) cannot both be recorded.
CREATE TABLE IF NOT EXISTS entity_pair_rejections (
    entity_a_id  uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    entity_b_id  uuid NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    reason       text,
    shared_count integer,
    model        text,
    created_at   timestamptz DEFAULT now(),
    PRIMARY KEY (entity_a_id, entity_b_id)
);

-- Phase K: Priority cascade tiers for facts
-- tier: 1=canonical (verified, overrides vector), 2=historical, 3=derived (default)
ALTER TABLE entity_relations ADD COLUMN IF NOT EXISTS tier smallint DEFAULT 3;
ALTER TABLE entity_relations ADD COLUMN IF NOT EXISTS verified_at timestamptz;
ALTER TABLE entity_relations ADD COLUMN IF NOT EXISTS verified_by text;
CREATE INDEX IF NOT EXISTS idx_entity_relations_tier
    ON entity_relations (tier) WHERE tier = 1;

-- ──────────────────────────────────────────────
-- Agent events (activity log)
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS agent_events (
    id                  uuid DEFAULT uuidv7() PRIMARY KEY,
    agent_id            text,
    session_id          text,
    event_type          text NOT NULL,
    category            text,
    description         text,
    related_memory_ids  uuid[],
    metadata            jsonb DEFAULT '{{}}'::jsonb,
    created_at          timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_agent_events_type
    ON agent_events (event_type);

CREATE INDEX IF NOT EXISTS idx_agent_events_created
    ON agent_events (created_at DESC);

-- GIN index for metadata filtering on agent_events
CREATE INDEX IF NOT EXISTS idx_agent_events_metadata
    ON agent_events USING gin (metadata);

-- ──────────────────────────────────────────────
-- Memory write queue (2026-04-11 v7)
-- ──────────────────────────────────────────────
-- Why this exists: memory_store MCP calls used to synchronously wait on
-- decide_write_action() which calls ollama_chat(), which inherits a 600s
-- default timeout from DEFAULT_LLM_TIMEOUT. Under GPU contention (scheduler
-- LLM jobs + search reranker + this classifier call all fighting for
-- llama-server), memory_store would blow through the MCP client timeout and
-- writes would silently vanish — exact symptom observed on 2026-04-11 when
-- lesson_classifier fired for the first time.
--
-- The queue decouples ACCEPTANCE from PROCESSING. The MCP tool now does one
-- INSERT into memory_write_queue (<50ms) and returns a queue_id. A dedicated
-- scheduler worker (memory_write_worker) drains the queue serially through
-- the same store_memory_with_extraction pipeline, sharing the scheduler's
-- _llm_semaphore so it never dogpiles the GPU alongside periodic LLM jobs.
CREATE TABLE IF NOT EXISTS memory_write_queue (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,

    -- Payload — every arg of store_memory_with_extraction captured as-is
    content         text NOT NULL,
    summary         text,
    tags            text[],
    category        text,
    source_type     text DEFAULT 'manual',
    source_machine  text,
    source_ref      text,
    confidence      real DEFAULT 1.0,
    metadata        jsonb,
    skip_dedup      boolean DEFAULT false,
    contextual_prefix text,

    -- Queue state machine: pending → processing → (done | failed | pending-retry)
    status          text NOT NULL DEFAULT 'pending',
    attempts        int NOT NULL DEFAULT 0,
    max_attempts    int NOT NULL DEFAULT 3,
    error_message   text,

    -- Result (populated when status='done')
    memory_id       uuid,
    result_status   text,  -- stored | updated | superseded | skipped

    -- Timestamps
    enqueued_at     timestamptz NOT NULL DEFAULT now(),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    completed_at    timestamptz
);

-- Partial index on pending rows — the worker's hot query hits this.
-- Ordered by next_attempt_at so exponential-backoff retries respect the delay.
CREATE INDEX IF NOT EXISTS idx_memory_write_queue_pending
    ON memory_write_queue (next_attempt_at)
    WHERE status = 'pending';

-- For the dashboard queue-depth widget
CREATE INDEX IF NOT EXISTS idx_memory_write_queue_enqueued
    ON memory_write_queue (enqueued_at DESC);

-- Retention sweep can use this to drop old done/failed rows
CREATE INDEX IF NOT EXISTS idx_memory_write_queue_completed
    ON memory_write_queue (completed_at)
    WHERE status IN ('done', 'failed');

-- ──────────────────────────────────────────────
-- Memory outcomes (feedback tracking)
-- ──────────────────────────────────────────────
-- query_trace_id / query_text / result_rank are v6 additions (2026-04-11):
-- they let us link a piece of feedback back to the search that surfaced the
-- memory so we can compute MRR/NDCG and reason about rank quality instead
-- of just raw positive/negative ratios. All three are nullable — pre-v6
-- feedback and manual dashboard thumbs-down won't carry trace metadata.
CREATE TABLE IF NOT EXISTS memory_outcomes (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    memory_id       uuid NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    agent_id        text,
    session_id      text,
    was_useful      boolean NOT NULL,
    context         text,
    query_trace_id  uuid,
    query_text      text,
    result_rank     int,
    created_at      timestamptz DEFAULT now()
);

-- v6: add the trace columns on existing deployments
ALTER TABLE memory_outcomes ADD COLUMN IF NOT EXISTS query_trace_id uuid;
ALTER TABLE memory_outcomes ADD COLUMN IF NOT EXISTS query_text text;
ALTER TABLE memory_outcomes ADD COLUMN IF NOT EXISTS result_rank int;

CREATE INDEX IF NOT EXISTS idx_memory_outcomes_memory
    ON memory_outcomes (memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_outcomes_trace
    ON memory_outcomes (query_trace_id)
    WHERE query_trace_id IS NOT NULL;

-- ──────────────────────────────────────────────
-- Retrieval eval harness (2026-04-18)
-- ──────────────────────────────────────────────
-- A hand-labeled golden set + per-run metrics so we catch retrieval
-- regressions when changing embeddings, rerankers, or the RRF/HNSW
-- parameters. Binary relevance: each query has a list of memory_ids
-- that MUST be present in the top-K for the query to count as "hit."
CREATE TABLE IF NOT EXISTS eval_golden_queries (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    query           text NOT NULL,
    expected_ids    uuid[] NOT NULL,
    notes           text,
    tags            text[] DEFAULT '{{}}'::text[],
    active          boolean NOT NULL DEFAULT true,
    created_at      timestamptz DEFAULT now(),
    updated_at      timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_eval_golden_active
    ON eval_golden_queries (active) WHERE active;

-- Every live memory_search call, persisted (2026-07-05). Two consumers:
-- (1) golden-set mining — real queries beat synthetic ones and
--     memory_outcomes only captures query_text on explicit feedback
--     (2 distinct queries in 101k rows as of July 2026);
-- (2) observability — consistently-empty queries and latency trends,
--     which previously lived only in a 2048-point in-memory ring buffer.
-- Written fire-and-forget from memory_search; loss under crash is fine.
CREATE TABLE IF NOT EXISTS search_traces (
    trace_id        uuid PRIMARY KEY,
    query           text NOT NULL,
    result_count    int NOT NULL,
    top_ids         uuid[] DEFAULT '{{}}'::uuid[],
    top_score       real,
    quality_tier    text,
    elapsed_ms      int,
    strategy        jsonb DEFAULT '{{}}'::jsonb,
    created_at      timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_search_traces_created
    ON search_traces (created_at DESC);

-- Learned-context cards (C1, 2026-07-14). "System-delivers, not
-- agent-searches": one pre-thought, trust-filtered brief per subject
-- (entity / project / community) replaces N search round-trips at
-- session start. Distilled by the card_builder scheduler job from the
-- subject's highest-trust active memories (superseded/low-trust
-- dropped), refreshed when the underlying memories change. Served via
-- the nobrainr://card/<subject> MCP resource + session_brief tool.
CREATE TABLE IF NOT EXISTS context_cards (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    subject_type    text NOT NULL,          -- 'entity' | 'project' | 'community'
    subject_key     text NOT NULL,          -- entity canonical_name / project tag / community_id
    title           text NOT NULL,
    body            text NOT NULL,          -- the distilled brief (current state + decisions + gotchas + procedures)
    source_ids      uuid[] DEFAULT '{{}}'::uuid[],  -- memories that fed the card (provenance)
    source_max_updated timestamptz,         -- newest source memory's updated_at at build time (staleness trigger)
    trust_score     real,                   -- min trust of contributing memories
    built_at        timestamptz DEFAULT now(),
    published_accuracy real,                -- M1: supported/(supported+contradicted) from card_factcheck
    factcheck       jsonb,                  -- M1: per-claim verdicts (claim, verdict, via, reason)
    factchecked_at  timestamptz,
    UNIQUE (subject_type, subject_key)
);
CREATE INDEX IF NOT EXISTS idx_context_cards_subject
    ON context_cards (subject_type, subject_key);
CREATE INDEX IF NOT EXISTS idx_context_cards_built
    ON context_cards (built_at DESC);

-- Project registry (2026-12-12): memories.project_id lets search and
-- session_brief keep other projects out of a session's context. One resolver
-- (services/projects.py) maps name/tag/source_machine/cwd -> project. A
-- predecessor (bim-costing -> bimavo) stays visible to its successor.
CREATE TABLE IF NOT EXISTS projects (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    canonical       text NOT NULL UNIQUE,
    aliases         text[] NOT NULL DEFAULT '{{}}',
    repos           text[] NOT NULL DEFAULT '{{}}',
    machines        text[] NOT NULL DEFAULT '{{}}',
    predecessor_id  uuid REFERENCES projects(id),
    status          text NOT NULL DEFAULT 'aktiv',
    created_at      timestamptz DEFAULT now()
);
ALTER TABLE memories ADD COLUMN IF NOT EXISTS project_id uuid REFERENCES projects(id);
CREATE INDEX IF NOT EXISTS idx_memories_project_id ON memories (project_id);

-- Brave web_search monthly usage counter: visibility + clean early
-- quota error (Brave dashboard is capped at the free tier).
CREATE TABLE IF NOT EXISTS web_search_usage (
    month   text PRIMARY KEY,   -- 'YYYY-MM'
    queries integer NOT NULL DEFAULT 0
);

-- One row per full eval sweep. per_query holds the breakdown so we can
-- tell WHICH query regressed, not just that the mean recall dropped.
CREATE TABLE IF NOT EXISTS eval_runs (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    ran_at          timestamptz DEFAULT now(),
    model_tag       text,       -- e.g. "qwen3.6-35b" / "qwen3.5-legacy"
    embedding_model text,
    reranker_model  text,
    query_count     int NOT NULL,
    recall_at_10    real,
    mrr             real,
    ndcg_at_10      real,
    per_query       jsonb NOT NULL DEFAULT '[]'::jsonb,
    config          jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    notes           text
);
CREATE INDEX IF NOT EXISTS idx_eval_runs_ran_at
    ON eval_runs (ran_at DESC);

-- Extraction eval (qwen3.6 vs qwen3.5 A/B, LLM-judge self-scored).
-- Each run re-extracts a sample of memories with the candidate model
-- and compares entities + relationships against the on-disk extraction
-- produced by the incumbent. Judge is the candidate itself (Qwen3.6 as
-- self-judge) — avoids Anthropic API per data-sovereignty policy.
CREATE TABLE IF NOT EXISTS extraction_eval_runs (
    id                  uuid DEFAULT uuidv7() PRIMARY KEY,
    ran_at              timestamptz DEFAULT now(),
    candidate_model     text NOT NULL,    -- "qwen3.6:35b"
    incumbent_model     text NOT NULL,    -- "qwen3.5:35b"
    sample_size         int  NOT NULL,
    entity_f1           real,             -- mean F1 of entity-name overlap
    relation_f1         real,             -- mean F1 of relationship-triplet overlap
    judge_score         real,             -- mean LLM-judge semantic-equivalence 0-1
    per_memory          jsonb NOT NULL DEFAULT '[]'::jsonb,
    config              jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    notes               text
);
CREATE INDEX IF NOT EXISTS idx_extraction_eval_runs_ran_at
    ON extraction_eval_runs (ran_at DESC);

-- Reranker offline eval (recall@k + MRR per run). Own table: it used to
-- INSERT into extraction_eval_runs with columns that table never had.
CREATE TABLE IF NOT EXISTS reranker_eval_runs (
    id       uuid DEFAULT uuidv7() PRIMARY KEY,
    ran_at   timestamptz DEFAULT now(),
    metrics  jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reranker_eval_runs_ran_at
    ON reranker_eval_runs (ran_at DESC);

-- ──────────────────────────────────────────────
-- Drop unused legacy table
-- ──────────────────────────────────────────────
DROP TABLE IF EXISTS memory_relations;

-- ──────────────────────────────────────────────
-- Memory versions (full audit trail / time machine)
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS memory_versions (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    memory_id       uuid NOT NULL,  -- no FK: memory may be deleted
    version         int NOT NULL,
    -- Full snapshot at this version
    content         text NOT NULL,
    summary         text,
    tags            text[] DEFAULT '{{}}'::text[],
    category        text,
    confidence      real,
    metadata        jsonb,
    -- What happened to create this version
    change_type     text NOT NULL,  -- created, dedup_update, dedup_supersede, manual_update, manual_delete, consolidation, auto_summarize, quality_score, decay_archive, restore
    change_reason   text,           -- LLM reasoning or human explanation
    -- Provenance
    changed_by      text,           -- 'agent', 'scheduler:<job>', 'manual', 'mcp'
    source_memory_id uuid,          -- for merges: the incoming memory that triggered change
    similarity_score real,          -- for dedup: cosine similarity that matched
    -- Quick-scan flags
    content_changed  boolean DEFAULT false,
    tags_changed     boolean DEFAULT false,
    category_changed boolean DEFAULT false,
    created_at      timestamptz DEFAULT now() NOT NULL,
    UNIQUE(memory_id, version)
);

CREATE INDEX IF NOT EXISTS idx_memory_versions_memory
    ON memory_versions (memory_id, version DESC);

CREATE INDEX IF NOT EXISTS idx_memory_versions_time
    ON memory_versions (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_memory_versions_type
    ON memory_versions (change_type);

-- ──────────────────────────────────────────────
-- Functions
-- ──────────────────────────────────────────────

-- Updated_at trigger
CREATE OR REPLACE FUNCTION update_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- updated_at means "what this memory says or how it is judged changed". Scores, reads
-- and tiers are rewritten by jobs all day: they made 81,574 of 289,000 rows look
-- fresh on 2026-12-24 and put old rows first wherever updated_at sorts.
DROP TRIGGER IF EXISTS trg_memories_updated_at ON memories;
CREATE TRIGGER trg_memories_updated_at
    BEFORE UPDATE OF content, summary, tags, category, confidence, metadata, source_ref,
        claim_kind, superseded_by, contradicted_by, valid_to, verified_at,
        external_verdict ON memories
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

DROP TRIGGER IF EXISTS trg_entities_updated_at ON entities;
CREATE TRIGGER trg_entities_updated_at
    BEFORE UPDATE ON entities
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ──────────────────────────────────────────────
-- Memory versioning triggers (automatic audit trail)
-- ──────────────────────────────────────────────

-- Version 0: snapshot on INSERT
CREATE OR REPLACE FUNCTION memory_version_on_insert()
RETURNS TRIGGER AS $$
BEGIN
    INSERT INTO memory_versions (
        memory_id, version, content, summary, tags, category,
        confidence, metadata, change_type, changed_by
    ) VALUES (
        NEW.id, 0, NEW.content, NEW.summary, NEW.tags, NEW.category,
        NEW.confidence, NEW.metadata,
        'created',
        COALESCE(current_setting('nobrainr.changed_by', true), 'system')
    );
    RETURN NEW;
EXCEPTION WHEN OTHERS THEN
    -- Never block a memory INSERT because of versioning failure
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Snapshot OLD state before UPDATE or DELETE
CREATE OR REPLACE FUNCTION memory_version_on_change()
RETURNS TRIGGER AS $$
DECLARE
    next_ver int;
BEGIN
    -- Skip version row when only metric fields changed (quality_score, trust_score,
    -- tier, access_count, last_accessed_at, updated_at, embedding, etc.).
    -- These fields are updated by scheduler jobs thousands of times per day and
    -- have no value in version history — only content/summary/tags/category/confidence
    -- changes are worth snapshotting.
    IF TG_OP = 'UPDATE' AND NOT (
        OLD.content     IS DISTINCT FROM NEW.content     OR
        OLD.summary     IS DISTINCT FROM NEW.summary     OR
        OLD.tags        IS DISTINCT FROM NEW.tags        OR
        OLD.category    IS DISTINCT FROM NEW.category    OR
        OLD.confidence  IS DISTINCT FROM NEW.confidence
    ) THEN
        RETURN NEW;
    END IF;

    SELECT COALESCE(MAX(version), -1) + 1 INTO next_ver
    FROM memory_versions WHERE memory_id = OLD.id;

    INSERT INTO memory_versions (
        memory_id, version, content, summary, tags, category,
        confidence, metadata, change_type, change_reason, changed_by,
        content_changed, tags_changed, category_changed
    ) VALUES (
        OLD.id, next_ver, OLD.content, OLD.summary, OLD.tags, OLD.category,
        OLD.confidence, OLD.metadata,
        COALESCE(current_setting('nobrainr.change_type', true), 'unknown'),
        current_setting('nobrainr.change_reason', true),
        COALESCE(current_setting('nobrainr.changed_by', true), 'unknown'),
        CASE WHEN TG_OP = 'UPDATE' THEN OLD.content IS DISTINCT FROM NEW.content ELSE false END,
        CASE WHEN TG_OP = 'UPDATE' THEN OLD.tags IS DISTINCT FROM NEW.tags ELSE false END,
        CASE WHEN TG_OP = 'UPDATE' THEN OLD.category IS DISTINCT FROM NEW.category ELSE false END
    );

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
EXCEPTION WHEN OTHERS THEN
    -- Never block a mutation because of versioning failure
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_memory_version_insert ON memories;
CREATE TRIGGER trg_memory_version_insert
    AFTER INSERT ON memories
    FOR EACH ROW EXECUTE FUNCTION memory_version_on_insert();

DROP TRIGGER IF EXISTS trg_memory_version_change ON memories;
CREATE TRIGGER trg_memory_version_change
    BEFORE UPDATE OR DELETE ON memories
    FOR EACH ROW EXECUTE FUNCTION memory_version_on_change();

-- ──────────────────────────────────────────────
-- Generic audit log (entities + entity_relations)
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS audit_log (
    id              bigserial PRIMARY KEY,
    table_name      text NOT NULL,
    row_id          text NOT NULL,
    operation       text NOT NULL CHECK (operation IN ('INSERT','UPDATE','DELETE')),
    old_data        jsonb,
    new_data        jsonb,
    changed_by      text,
    change_reason   text,
    transaction_id  bigint DEFAULT txid_current(),
    created_at      timestamptz DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_audit_log_table_row
    ON audit_log (table_name, row_id);
CREATE INDEX IF NOT EXISTS idx_audit_log_time
    ON audit_log (created_at DESC);

CREATE OR REPLACE FUNCTION audit_trigger_func()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO audit_log (table_name, row_id, operation, old_data, changed_by)
        VALUES (TG_TABLE_NAME, OLD.id::text, 'DELETE',
                to_jsonb(OLD) - 'embedding',
                current_setting('nobrainr.changed_by', true));
        RETURN OLD;
    ELSIF TG_OP = 'UPDATE' THEN
        IF OLD IS NOT DISTINCT FROM NEW THEN RETURN NEW; END IF;
        INSERT INTO audit_log (table_name, row_id, operation, old_data, new_data, changed_by)
        VALUES (TG_TABLE_NAME, NEW.id::text, 'UPDATE',
                to_jsonb(OLD) - 'embedding',
                to_jsonb(NEW) - 'embedding',
                current_setting('nobrainr.changed_by', true));
        RETURN NEW;
    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO audit_log (table_name, row_id, operation, new_data, changed_by)
        VALUES (TG_TABLE_NAME, NEW.id::text, 'INSERT',
                to_jsonb(NEW) - 'embedding',
                current_setting('nobrainr.changed_by', true));
        RETURN NEW;
    END IF;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_entities ON entities;
CREATE TRIGGER trg_audit_entities
    AFTER INSERT OR UPDATE OR DELETE ON entities
    FOR EACH ROW EXECUTE FUNCTION audit_trigger_func();

DROP TRIGGER IF EXISTS trg_audit_entity_relations ON entity_relations;
CREATE TRIGGER trg_audit_entity_relations
    AFTER INSERT OR UPDATE OR DELETE ON entity_relations
    FOR EACH ROW EXECUTE FUNCTION audit_trigger_func();

-- Composite relevance scoring function (v3: quality-based, no access-count dependency)
CREATE OR REPLACE FUNCTION memory_relevance(
    query_embedding vector({settings.embedding_dimensions}),
    mem_embedding vector({settings.embedding_dimensions}),
    mem_created_at timestamptz,
    mem_importance real,
    mem_stability real,
    mem_access_count integer DEFAULT 0,
    current_ts timestamptz DEFAULT now(),
    mem_quality_score real DEFAULT NULL
) RETURNS real AS $$
DECLARE
    cosine_sim real;
    recency_boost real;
    quality real;
BEGIN
    -- Cosine similarity (0..1)
    cosine_sim := 1.0 - (query_embedding <=> mem_embedding);

    -- Slight recency boost, half-life ~180 days (gentle, not punishing)
    recency_boost := EXP(-0.00385 * EXTRACT(EPOCH FROM (current_ts - mem_created_at)) / 86400.0);

    -- Quality: use LLM-assessed score if available, else assume neutral (0.5)
    quality := COALESCE(mem_quality_score, 0.5);

    -- 65% similarity + 15% quality + 10% importance + 10% recency
    RETURN (0.65 * cosine_sim)
         + (0.15 * quality)
         + (0.10 * COALESCE(mem_importance, 0.5))
         + (0.10 * recency_boost);
END;
$$ LANGUAGE plpgsql STABLE;

-- Memory facts: atomic, searchable knowledge extracted from memories (Mem0-style)
CREATE TABLE IF NOT EXISTS memory_facts (
    id UUID PRIMARY KEY DEFAULT uuidv7(),
    memory_id UUID NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    embedding vector({settings.embedding_dimensions}),
    embedding_model text DEFAULT '{settings.embedding_model}',
    quality_score REAL,
    created_at TIMESTAMPTZ DEFAULT now()
);
ALTER TABLE memory_facts
    ADD COLUMN IF NOT EXISTS embedding_model text DEFAULT '{settings.embedding_model}';
-- Backfill any rows that existed before embedding_model column was added
UPDATE memory_facts SET embedding_model = '{settings.embedding_model}'
    WHERE embedding_model IS NULL;
CREATE INDEX IF NOT EXISTS idx_facts_memory ON memory_facts(memory_id);
CREATE INDEX IF NOT EXISTS idx_facts_created ON memory_facts(created_at DESC);

-- ──────────────────────────────────────────────
-- Procedural memory (Phase C G4, 2026-04-12, v6.8)
-- ──────────────────────────────────────────────
-- Letta + LangGraph "procedural memory" pattern: agent-writable rules and
-- instructions that affect future behavior. These are NOT retrieved by
-- similarity like regular memories — they're retrieved by SCOPE and applied
-- at session start or on demand. Use cases:
--
--   - Global: "always run tests before committing" (applies to all agents)
--   - Agent: "this agent prefers terse responses" (per-agent style)
--   - Project: "in project foo, tests live in tests/" (per-project convention)
--   - Session: temporary rules that expire with the session
--
-- The key difference from regular memories:
--   - Regular memory: facts, experiences, learnings (searched by similarity)
--   - Procedural memory: rules, instructions, preferences (loaded by scope)
--
-- Design decisions:
--   - Separate table (not a category on memories) so procedural memories
--     never appear in memory_search results and never compete with facts
--   - Soft-delete via active=false rather than DELETE, so rules leave an
--     audit trail of what was tried
--   - priority 0-100 for explicit ordering when multiple rules apply
--   - expires_at optional, lets session-scoped rules auto-deactivate
CREATE TABLE IF NOT EXISTS procedural_memories (
    id              uuid DEFAULT uuidv7() PRIMARY KEY,
    content         text NOT NULL,
    title           text,                        -- short label for quick lookup
    scope           text NOT NULL CHECK (scope IN ('global', 'agent', 'project', 'session')),
    agent_id        text,                        -- required when scope='agent'
    project_id      text,                        -- required when scope='project'
    session_id      text,                        -- required when scope='session'
    priority        int NOT NULL DEFAULT 50,     -- 0..100, higher applies first
    active          boolean NOT NULL DEFAULT true,
    tags            text[] DEFAULT '{{}}'::text[],
    metadata        jsonb DEFAULT '{{}}'::jsonb,
    created_at      timestamptz DEFAULT now(),
    updated_at      timestamptz DEFAULT now(),
    expires_at      timestamptz                  -- NULL = never expires
);

-- Composite index for the default "get active rules ordered by priority" query
CREATE INDEX IF NOT EXISTS idx_procedural_scope_active
    ON procedural_memories (scope, active, priority DESC);

-- Partial indexes for scope-specific lookups (skip the index when NULL)
CREATE INDEX IF NOT EXISTS idx_procedural_agent
    ON procedural_memories (agent_id)
    WHERE agent_id IS NOT NULL AND active;
CREATE INDEX IF NOT EXISTS idx_procedural_project
    ON procedural_memories (project_id)
    WHERE project_id IS NOT NULL AND active;
CREATE INDEX IF NOT EXISTS idx_procedural_session
    ON procedural_memories (session_id)
    WHERE session_id IS NOT NULL AND active;

-- Index for expiry sweep
CREATE INDEX IF NOT EXISTS idx_procedural_expires
    ON procedural_memories (expires_at)
    WHERE expires_at IS NOT NULL AND active;

-- Updated_at trigger reuses the generic updater defined above
DROP TRIGGER IF EXISTS trg_procedural_updated_at ON procedural_memories;
CREATE TRIGGER trg_procedural_updated_at
    BEFORE UPDATE ON procedural_memories
    FOR EACH ROW EXECUTE FUNCTION update_updated_at();

-- ──────────────────────────────────────────────
-- Bi-temporal validity windows on memory_facts (Phase K, v6.15, 2026-04-12)
-- ──────────────────────────────────────────────
-- Zep / Graphiti pattern: every fact carries two timestamps —
-- valid_from (when we started believing it) and valid_to (when we
-- stopped). Supersession becomes a soft-delete: set the old fact's
-- valid_to=now() and INSERT a new fact with valid_from=now(), rather
-- than physically replacing the row. This unlocks point-in-time
-- queries ("what did we believe on date X?") while keeping the current
-- view clean by filtering to valid_to IS NULL.
--
-- Additive migration — ADD COLUMN with DEFAULT now() + nullable
-- valid_to is metadata-only on Postgres 11+ so it applies instantly
-- even to large tables. Existing rows get valid_from=now() on
-- migration (they become "valid from the moment we added the column"),
-- which is the right default because we have no earlier truth to
-- reference.
ALTER TABLE memory_facts
    ADD COLUMN IF NOT EXISTS valid_from timestamptz NOT NULL DEFAULT now();
ALTER TABLE memory_facts
    ADD COLUMN IF NOT EXISTS valid_to timestamptz;

-- Composite index on the validity window for point-in-time lookups.
-- Covers both "what is valid now" (valid_to IS NULL) and "what was
-- valid on date X" (valid_from <= X AND valid_to > X) queries.
CREATE INDEX IF NOT EXISTS idx_memory_facts_valid_range
    ON memory_facts (valid_from, valid_to);

-- Phase K: Priority tier for memory_facts (1=canonical, 2=historical, 3=derived)
ALTER TABLE memory_facts ADD COLUMN IF NOT EXISTS tier smallint DEFAULT 3;
ALTER TABLE memory_facts ADD COLUMN IF NOT EXISTS verified_at timestamptz;
ALTER TABLE memory_facts ADD COLUMN IF NOT EXISTS verified_by text;
CREATE INDEX IF NOT EXISTS idx_memory_facts_tier
    ON memory_facts (tier) WHERE tier = 1;

-- 2026-12-01 (#192): write-path contradiction gate skipped because the GPU
-- was busy (parked > contradiction_gate_park_max_s or LLM call timed out).
-- The catch-up job judges these rows later and deletes the marker. A row
-- here is "gate still owed", never a silent loss.
CREATE TABLE IF NOT EXISTS contradiction_gate_pending (
    memory_id       UUID PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
    marked_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    reason          TEXT NOT NULL,
    attempts        INT NOT NULL DEFAULT 0,
    last_attempt_at TIMESTAMPTZ
);

-- ──────────────────────────────────────────────
-- Memory tombstones (Phase H, 2026-04-12, v6.10)
-- ──────────────────────────────────────────────
-- doobidoo-inspired pattern: when a memory is deleted, record a hash
-- of its content. The write-queue dedup classifier (decide_write_action)
-- consults this table BEFORE doing similarity search + LLM decision —
-- if the hash matches, it short-circuits to NOOP with reason='tombstoned'.
-- This prevents re-ingestion of a memory the user explicitly deleted
-- (e.g. same document re-crawled, same ChatGPT export re-imported, same
-- document queue replay). The hash is stable across leading/trailing
-- whitespace + case variations so near-duplicates hit too.
CREATE TABLE IF NOT EXISTS memory_tombstones (
    id                  uuid DEFAULT uuidv7() PRIMARY KEY,
    content_hash        text NOT NULL UNIQUE,
    original_memory_id  uuid,
    reason              text NOT NULL DEFAULT 'manual_delete',
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_memory_tombstones_created
    ON memory_tombstones (created_at DESC);

-- ──────────────────────────────────────────────
-- Scheduler runs (2026-05-08) — observability for the autonomous jobs.
-- ──────────────────────────────────────────────
-- Each scheduler tick inserts a row at job start and updates it at end.
-- Backs the Scheduler dashboard's "[click] read this discipline's recent
-- observances" drawer, which renders a sparkline of recent durations,
-- a status tally, and the last error tail.
--
-- status: 'ok' | 'failed' | 'timeout' | 'running' (in-flight rows have
-- finished_at NULL; orphan_reaper-style cleanup is intentionally NOT
-- in v0 — if a process crashes mid-job, the row stays 'running' and
-- the next start of that task simply leaves the orphan be. Acceptable
-- noise for a v1 observability table.)
--
-- error_msg is truncated to 500 chars at insert time; the full traceback
-- still lives in the application log. We just want enough context for
-- "what went wrong last Tuesday at 03:14".
CREATE TABLE IF NOT EXISTS agent_presence (
    agent       text NOT NULL,
    machine     text NOT NULL,
    status      text NOT NULL DEFAULT 'active',
    task        text,
    session_ref text,
    last_seen   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent, machine)
);

-- Agent meetings v1-lite (2026-10-30): one question to 2-5 agents, blind
-- answers revealed only once everyone answered or the deadline passed,
-- moderator closes into decision_store. Answers live here, NOT in
-- memories, so memory_search cannot unblind them before the reveal.
CREATE TABLE IF NOT EXISTS agent_meetings (
    id           uuid DEFAULT uuidv7() PRIMARY KEY,
    question     text NOT NULL,
    moderator    text NOT NULL,
    participants text[] NOT NULL,
    deadline     timestamptz NOT NULL,
    status       text NOT NULL DEFAULT 'open',
    decision_ref text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    closed_at    timestamptz
);

CREATE TABLE IF NOT EXISTS agent_meeting_answers (
    meeting_id  uuid NOT NULL REFERENCES agent_meetings(id) ON DELETE CASCADE,
    agent       text NOT NULL,
    answer      text NOT NULL,
    answered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (meeting_id, agent)
);

CREATE TABLE IF NOT EXISTS scheduler_runs (
    id            bigserial PRIMARY KEY,
    task_name     text        NOT NULL,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    status        text        NOT NULL DEFAULT 'running',
    duration_ms   integer,
    error_msg     text,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- One row: are the LLM jobs paused? Survives a restart (13.12.2026: a deploy dropped the pause).
CREATE TABLE IF NOT EXISTS scheduler_state (
    id               boolean     PRIMARY KEY DEFAULT true CHECK (id),
    llm_jobs_paused  boolean     NOT NULL,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_scheduler_runs_task_recent
    ON scheduler_runs (task_name, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_scheduler_runs_status
    ON scheduler_runs (status) WHERE status <> 'ok';

-- ──────────────────────────────────────────────
-- Artifacts store + version history (2026-12-08)
-- ──────────────────────────────────────────────
-- Stores versioned HTML/Markdown/SVG/React/Canvas artifacts independently of
-- external SaaS links (e.g. claude.ai/artifact/...), with optional multi-file
-- JSONB bundles (Claude Design Canvas *.dc.html + canvas.json) and a linked
-- metadata-only summary memory for memory_search discoverability.
CREATE TABLE IF NOT EXISTS artifacts (
    id            uuid DEFAULT uuidv7() PRIMARY KEY,
    slug          text NOT NULL UNIQUE,
    title         text NOT NULL,
    content_type  text NOT NULL DEFAULT 'text/html',
    content       text NOT NULL,
    files         jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    version       integer NOT NULL DEFAULT 1,
    content_hash  text NOT NULL,
    summary       text,
    tags          text[] NOT NULL DEFAULT '{{}}'::text[],
    source        text NOT NULL DEFAULT 'agy',
    issue_refs    text[] NOT NULL DEFAULT '{{}}'::text[],
    metadata      jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    memory_id     uuid REFERENCES memories(id) ON DELETE SET NULL,
    embedding     vector({settings.embedding_dimensions}),
    pinned        boolean NOT NULL DEFAULT false,
    pinned_at     timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS pinned boolean NOT NULL DEFAULT false;
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS pinned_at timestamptz;

CREATE TABLE IF NOT EXISTS artifact_versions (
    id            uuid DEFAULT uuidv7() PRIMARY KEY,
    artifact_id   uuid NOT NULL REFERENCES artifacts(id) ON DELETE CASCADE,
    version       integer NOT NULL,
    title         text NOT NULL,
    content_type  text NOT NULL,
    content       text NOT NULL,
    files         jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    content_hash  text NOT NULL,
    summary       text,
    tags          text[] NOT NULL DEFAULT '{{}}'::text[],
    source        text NOT NULL DEFAULT 'agy',
    issue_refs    text[] NOT NULL DEFAULT '{{}}'::text[],
    metadata      jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    change_note   text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (artifact_id, version)
);

CREATE INDEX IF NOT EXISTS idx_artifacts_tags
    ON artifacts USING gin (tags);
CREATE INDEX IF NOT EXISTS idx_artifacts_issue_refs
    ON artifacts USING gin (issue_refs);
CREATE INDEX IF NOT EXISTS idx_artifacts_source
    ON artifacts (source);
CREATE INDEX IF NOT EXISTS idx_artifacts_updated_at
    ON artifacts (updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_pinned_updated
    ON artifacts (pinned DESC, pinned_at DESC NULLS LAST, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_embedding_halfvec_hnsw
    ON artifacts USING hnsw ((embedding::halfvec({settings.embedding_dimensions})) halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 100)
    WHERE embedding IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artifacts_fts
    ON artifacts USING gin (
        to_tsvector(
            'simple',
            nb_unaccent(slug || ' ' || title || ' ' || COALESCE(summary, ''))
        )
    );
CREATE INDEX IF NOT EXISTS idx_artifact_versions_artifact_ver
    ON artifact_versions (artifact_id, version DESC);

-- ──────────────────────────────────────────────
-- Consolidated runtime tables (moved from ad-hoc ensure_*_table / inline DDL)
-- ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crawl_queue (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    url        text NOT NULL UNIQUE,
    tags       text[] DEFAULT '{{}}',
    category   text DEFAULT 'documentation',
    metadata   jsonb DEFAULT '{{}}',
    queued_at  timestamptz DEFAULT now(),
    crawled_at timestamptz,
    error      text
);
ALTER TABLE crawl_queue ADD COLUMN IF NOT EXISTS metadata jsonb DEFAULT '{{}}';

CREATE TABLE IF NOT EXISTS interest_signals (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    topic          text NOT NULL,
    signal_type    text NOT NULL,
    strength       float DEFAULT 1.0,
    source_machine text,
    metadata       jsonb DEFAULT '{{}}',
    created_at     timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_interest_signals_topic
    ON interest_signals (topic);
CREATE INDEX IF NOT EXISTS idx_interest_signals_created
    ON interest_signals (created_at DESC);

CREATE TABLE IF NOT EXISTS community_summaries (
    community_id integer PRIMARY KEY,
    title        text,
    summary      text,
    key_topics   text[],
    member_count integer,
    updated_at   timestamptz DEFAULT now()
);
"""


# Trust, verification and upstream-watch objects. They grew in the live database and
# were added here on 2026-12-24, so an empty Postgres now gets everything the code uses.
SCHEMA_SQL += (
    Path(__file__).with_name("schema_live_objects.sql")
    .read_text(encoding="utf-8")
    .replace("vec(1024)", f"vec({settings.embedding_dimensions})")
    .replace("vector(1024)", f"vector({settings.embedding_dimensions})")
)

SCHEMA_DIGEST = hashlib.sha256(SCHEMA_SQL.encode()).hexdigest()


async def init_schema(pool) -> bool:
    """Apply SCHEMA_SQL if it differs from what this database last got; True if applied.

    Replaying it on every start takes exclusive locks on the busiest tables even
    when nothing changed, so each deploy could stall all readers behind it. An
    unchanged schema is now one SELECT. A changed one waits at most 15 s per lock
    and rolls back as a whole, so readers never queue behind a waiting start.
    """
    from nobrainr.services.projects import ensure_seed

    async with pool.acquire() as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_state ("
            " id boolean PRIMARY KEY DEFAULT true CHECK (id),"
            " digest text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        applied = False
        for attempt in range(1, SCHEMA_LOCK_ATTEMPTS + 1):
            if await conn.fetchval("SELECT digest FROM schema_state") == SCHEMA_DIGEST:
                break
            try:
                async with conn.transaction():
                    await conn.execute("SET LOCAL lock_timeout = '15s'")
                    await conn.execute(SCHEMA_SQL)
                    await conn.execute(
                        "INSERT INTO schema_state (digest) VALUES ($1)"
                        " ON CONFLICT (id) DO UPDATE SET digest = excluded.digest, applied_at = now()",
                        SCHEMA_DIGEST,
                    )
                applied = True
                break
            except asyncpg.LockNotAvailableError:
                if attempt == SCHEMA_LOCK_ATTEMPTS:
                    raise
                logger.warning("schema: lock not free, attempt %d/%d", attempt, SCHEMA_LOCK_ATTEMPTS)
                await asyncio.sleep(SCHEMA_LOCK_PAUSE_S)
        await ensure_seed(conn)
    return applied
