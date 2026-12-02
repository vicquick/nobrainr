"""Background scheduler for autonomous memory maintenance."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime

from nobrainr.config import settings
from nobrainr.db import queries


@asynccontextmanager
async def _scheduler_run_tracker(name: str):
    """Insert a scheduler_runs row at start, update at end with status +
    duration + truncated error message. Wraps every job invocation so
    the dashboard's task drawer can render a sparkline of recent
    durations and the last error tail.

    Failures in the bookkeeping itself are swallowed — observability
    must never block a real job from running."""
    run_id: int | None = None
    started = time.monotonic()
    try:
        run_id = await queries.scheduler_run_start(name)
    except Exception:
        logger.exception("scheduler_run_start failed for %s (continuing without tracking)", name)

    status = "ok"
    error_msg: str | None = None
    try:
        yield
    except asyncio.TimeoutError:
        status = "timeout"
        raise
    except asyncio.CancelledError:
        # Don't classify cancellation as failure — it's a normal shutdown
        # path. Skip the end-row update so we don't pollute the table.
        run_id = None
        raise
    except Exception as exc:
        status = "failed"
        error_msg = repr(exc)
        raise
    finally:
        if run_id is not None:
            duration_ms = int((time.monotonic() - started) * 1000)
            try:
                await queries.scheduler_run_end(run_id, status, duration_ms, error_msg)
            except Exception:
                logger.exception("scheduler_run_end failed for %s", name)

logger = logging.getLogger("nobrainr")

INITIAL_DELAY_SECONDS = 60

# Per-SQL-job initial delays (seconds). Prevents thundering-herd on boot
# where every periodic job fires inside the first minute and pegs CPU.
# LLM jobs already have LLM_JOB_DELAYS below; this is the analog for
# non-LLM SQL maintenance. Spread across 0-90min so a rebuild doesn't
# re-saturate the host while the service is still warming caches.
SQL_JOB_DELAYS: dict[str, float] = {
    # Fast + cheap — fire early so maintenance metrics are fresh
    "maintenance": 60,
    "feedback_integration": 120,
    "monitor_health": 30,
    "email_digest": 300,
    "knowledge_digest": 600,
    "reranker_eval": 1200,
    # Medium — one per 5-10 min through first half hour
    "memory_decay": 300,
    "auto_tier": 600,
    "entity_pruning": 900,
    "hub_dampening": 1200,
    "bridge_detection": 1500,
    # Slow / heavy — defer past the boot warm-up window
    # retrieval_eval runs 30 searches each with reranker, saturates CPU
    # for minutes. Keep out of the first 30min so interactive callers
    # have a predictable warm-up.
    "retrieval_eval": 3600,
    # Incremental community label-propagation — cheap SQL, run early so
    # entities created since the last (weekly) full Leiden get covered.
    "community_assign": 480,
    # Observability report + search-trace pruning — no rush.
    "memory_observability": 2400,
    # Verify-through-use stability reinforcement — cheap SQL.
    "stability_reinforce": 1500,
}

# Staggered initial delays for LLM jobs (seconds).
# Designed for post-extraction graph optimization:
#   Phase 1: Clean the graph (dedup, connect, describe, cluster)
#   Phase 2: Score and consolidate memories
#   Phase 3: Generate new knowledge
#   Phase 4: External sources (web crawl, GitHub)
#   Phase 5: Meta (health, optimization)
LLM_JOB_DELAYS = {
    # === Phase 1: Graph cleanup (immediate — highest priority) ===
    "entity_merging": 30,           # deduplicate entities FIRST
    "quality_scoring": 1 * 60,      # score memories (parallel — lots of backlog)
    "cooccurrence_linking": 2 * 60, # build cross-branch connections
    "entity_enrichment": 4 * 60,    # describe entities for search
    "community_detection": 6 * 60,  # cluster the cleaned graph
    # === Phase 2: Memory quality ===
    "auto_summarize": 8 * 60,
    "extraction_quality": 10 * 60,
    "consolidation": 12 * 60,
    "fact_extraction": 3 * 60,      # high priority — build fact layer
    # === Phase 3: Knowledge growth ===
    # synthesis/contradiction/cross_machine run FIRST so they're not blocked
    # by chatgpt_distill's long lock hold time on first startup cycle
    "synthesis": 14 * 60,
    "contradiction_detection": 15 * 60,
    "cross_machine_insights": 16 * 60,
    "insight_extraction": 17 * 60,
    # Promoted to front of queue 2026-04-30: distill backlog stuck at 1970 for
    # 4+ days because chatgpt_distill was last in priority and never got the
    # 2-slot semaphore. With small-first ORDER BY, the trivial-skip path drains
    # 1300+ short conversations in seconds once the job actually fires.
    "chatgpt_distill": 60,
    # === Phase 4: External sources ===
    "knowledge_crawl": 24 * 60,
    "entity_web_research": 26 * 60,
    "freshness_recrawl": 28 * 60,
    "interest_expansion": 30 * 60,
    # === Phase 5: Meta ===
    "system_pulse": 32 * 60,
    "auto_optimize": 34 * 60,
    # NOTE: github_sync was formerly here (36 * 60) but has been moved to the
    # non-LLM task list in start(). It runs commit import as network IO +
    # embeddings only (skip_dedup=True), so it does not need to serialize
    # behind the single-GPU LLM semaphore. Leaving it in this dict when it's
    # no longer scheduled as an LLM job caused it to starve for 11+ hours on
    # 2026-04-10/11 when other LLM jobs were timing out. See Appendix H of
    # OVERNIGHT_REPORT_2026-04-11.md for the post-mortem.
    # Retrieval-quality backfill — prioritise early after deploy while there's
    # a backlog, then self-throttles once the queue drains.
    "contextual_prefix_backfill": 5 * 60,
    # Tier-2 lesson tagger — classifies memories the SQL backfill missed.
    "lesson_classifier": 38 * 60,
    # Procedural distillation (Memp/Foundry pattern) — meta-priority,
    # after the graph and quality phases have settled.
    "procedural_distill": 40 * 60,
    # L1 trust flywheel (2026-07-09)
    "claim_kind_classifier": 9 * 60,
    "probe_generator": 42 * 60,
    "reconciliation_sweep": 44 * 60,
    # External web verification (E1) — quota-gated, run late in the cycle.
    "external_verify": 50 * 60,
    "edge_invalidation": 52 * 60,
    "contradiction_gate_catchup": 20 * 60,
    "card_builder": 46 * 60,
    "card_factcheck": 48 * 60,
    # Fact-augmented key expansion (LongMemEval pattern)
    "key_expansion": 7 * 60,
    # Two-layer commonplace: backfill embeddings for raw conversations
    # so the Threads tab can search them. ~4h to backfill 2362 conversations
    # at 10/run × 1h interval × 7s/embed.
    "conversation_embedding_backfill": 9 * 60,
    # Mastra-style Reflector: consolidate near-duplicate observations per
    # thread. Cheap (one LLM call per active thread) so 5min initial delay.
    "observation_consolidate": 5 * 60,
}

# Per-job timeout for LLM operations
LLM_JOB_TIMEOUT = 30 * 60  # 30 minutes for larger batch sizes

# Per-job timeout overrides for slow jobs (multi-pass distillation etc.)
LLM_JOB_TIMEOUT_OVERRIDES = {
    # chatgpt_distill: 2026-05 audit showed every failure was a hard hit
    # at exactly 7200s (120m). Successful runs landed at 6.4-6.8M ms
    # (1h45-1h53) — running right at the edge with no headroom. Bumped
    # to 180m so the long-tail variance (network blips, GPU contention
    # from quality_scoring) stops killing otherwise-healthy runs. Batch
    # size is also being cut 15→10 in config so per-run work shrinks.
    "chatgpt_distill": 240 * 60,  # 4h: long-tail monster convos (up to 581 msgs / 30 windows each) need headroom to finish a small batch without a misleading timeout status
    # 2026-10-07: graph grew to 155k entities / 505k relations (was ~42k-72k
    # when 90m was set) — 4/5 recorded runs since 2026-09-13 hit this ceiling
    # exactly, 0/5 ever completed. Same "many sequential scheduler-priority
    # LLM calls parking behind live GPU use" disease already fixed above for
    # chatgpt_distill. Bumped 2x for the same reason; paired with cutting
    # max_communities 500->150 in scheduler_jobs.py to shrink worst-case
    # sequential-call exposure too.
    "community_detection": 180 * 60,
    # quality_scoring: batch=60 × ~90s queue-wait per call when entity extraction
    # is competing for llama-server = 5400s >> 30min default. 60min survives the
    # worst-case extraction-heavy startup window.
    "quality_scoring": 60 * 60,
    # cooccurrence_linking: graph walk over 55k entities is slow under contention.
    # 2026-10-07: batch_size raised 60->250 (env var) to fix the degree-1
    # star-graph backlog (new entities trending back toward the old ~69%
    # isolated-node problem) — measured ~15.5s/pair blended local+remote cost
    # means a 250-pair run can take ~65min on average with real variance
    # above that at the current 60min ceiling, so bumped 2x for headroom.
    "cooccurrence_linking": 120 * 60,
    # card_builder: max 8 LLM calls/run (card_builder_max_builds_per_run), each
    # individually exposed to gpu_yield_max_wait_s=1800s (30min) — the same
    # number as the job's own default LLM_JOB_TIMEOUT, so even 1-2 real parks
    # during live GPU use can exhaust the whole budget before real work
    # happens. Confirmed (2026-10-14): every recorded timeout over 14 days
    # lands at ~1,800,000ms exactly, never near actual workload size — this
    # was a missing-override bug, not a yield-bypass. 60min gives headroom
    # for multiple parks without over-provisioning a max-8-call job.
    "card_builder": 60 * 60,
    # card_factcheck: same park-ceiling-vs-job-timeout collision, batch_size=5
    # calls/run. Same fix, same reasoning.
    "card_factcheck": 60 * 60,
}

# Per-row timeout for memory_write_queue worker. If the dedup/extraction hangs
# on a stuck llama-server (observed 2026-04-14 — GPU 97.7%, 0% util, worker
# blocked mid-LLM-call for 22h), this ceiling guarantees the row gets freed
# and the worker continues. P95 work duration is ~160s (see write_queue.py
# reset_stale_processing docstring), so 10 min is generous.
MEMORY_WRITE_WORKER_ROW_TIMEOUT = 10 * 60

# How often the orphan reaper runs while the worker is alive. Belt-and-braces
# alongside the per-row timeout: if the worker itself deadlocks (not just the
# LLM call inside it), this still recovers orphans without needing a restart.
STALE_PROCESSING_REAPER_INTERVAL = 5 * 60

# Supervisor ceiling for one claimed row: the worst legitimate case is the
# full GPU park plus the row budget. Past this the worker task is wedged
# (the row timeout should have fired) and the reaper restarts it.
MEMORY_WRITE_WORKER_STALL_S = (
    settings.gpu_yield_max_wait_s + MEMORY_WRITE_WORKER_ROW_TIMEOUT + 5 * 60
)


def _key_expansion_interval_seconds() -> float:
    """Shorter interval inside settings.night_window — re-evaluated every
    cycle by _run_periodic_llm, unlike the fixed-at-registration interval
    every other LLM job uses.
    """
    from nobrainr.extraction.llm import _in_night_window

    hours = (
        settings.key_expansion_interval_hours_night
        if _in_night_window()
        else settings.key_expansion_interval_hours
    )
    return hours * 3600


class Scheduler:
    """Asyncio-based periodic task runner for memory maintenance jobs."""

    def __init__(self):
        self._tasks: list[asyncio.Task] = []
        self._running = False
        # Separate lifecycle flag for the memory_write_worker loop. Before
        # 2026-04-20 the worker used `self._running` and so was silently
        # stopped by /api/scheduler/pause, causing the queue to freeze the
        # moment anyone tried to "pause scheduler to free GPU for queue
        # drain". Keeping it independent means pause/resume only affects
        # background LLM maintenance jobs — queue writes keep flowing.
        self._write_queue_running = False
        # The worker task and the row it holds, so the reaper can supervise
        # it: skip that row when freeing orphans, restart a dead or wedged
        # worker. _write_inflight is (queue_id, monotonic claim time).
        self._write_worker_task: asyncio.Task | None = None
        self._write_inflight: tuple[str, float] | None = None
        # Soft pause for LLM maintenance jobs. Set True by /api/scheduler/pause
        # to stop entity_merging/quality_scoring/etc without cancelling tasks
        # (avoids the 30s tear-down + re-setup ping of full stop/start, and
        # keeps the write queue worker + reaper untouched).
        self._llm_jobs_paused = False
        # Semaphore size is env-configurable. Default 1 = strict serialization.
        # Bumping to 2-4 lets fact_extraction's dedicated loop run alongside
        # memory_write_worker + a maintenance job — llama-server serializes
        # internally (n_parallel=1) so the GPU stays safe regardless.
        self._llm_semaphore = asyncio.Semaphore(settings.scheduler_llm_concurrency)

    @property
    def running(self) -> bool:
        return self._running

    def get_jobs(self) -> list[dict]:
        """Return all registered jobs with their configuration."""
        sql_jobs = [
            {"name": "maintenance", "interval_hours": settings.maintenance_interval_hours, "type": "sql"},
            {"name": "feedback_integration", "interval_hours": settings.feedback_interval_hours, "type": "sql"},
            {"name": "memory_decay", "interval_hours": settings.decay_interval_hours, "type": "sql"},
            {"name": "chatgpt_quality_archive", "interval_hours": 24.0, "type": "sql"},
            {"name": "auto_tier", "interval_hours": 6.0, "type": "sql"},
            {"name": "entity_pruning", "interval_hours": 4.0, "type": "sql"},
            {"name": "hub_dampening", "interval_hours": 4.0, "type": "sql"},
            {"name": "bridge_detection", "interval_hours": 6.0, "type": "sql"},
            {"name": "retrieval_eval", "interval_hours": settings.retrieval_eval_interval_hours, "type": "sql"},
            {"name": "extraction_eval", "interval_hours": settings.extraction_eval_interval_hours, "type": "sql"},
            {"name": "community_assign", "interval_hours": settings.community_assign_interval_hours, "type": "sql"},
            {"name": "memory_observability", "interval_hours": settings.observability_interval_hours, "type": "sql"},
            {"name": "stability_reinforce", "interval_hours": settings.stability_reinforce_interval_hours, "type": "sql"},
            {"name": "monitor_health", "interval_hours": settings.monitoring_interval_hours, "type": "system"},
            {"name": "email_digest", "interval_hours": 24.0, "type": "system"},
            {"name": "knowledge_digest", "interval_hours": 24.0, "type": "system"},
            {"name": "reranker_eval", "interval_hours": 168.0, "type": "system"},
        ]
        llm_jobs = [
            {"name": "chatgpt_distill", "interval_hours": settings.chatgpt_distill_interval_hours, "type": "llm"},
            {"name": "fact_extraction", "interval_hours": settings.fact_extraction_interval_hours, "type": "llm"},
            {"name": "auto_summarize", "interval_hours": settings.summarize_interval_hours, "type": "llm"},
            {"name": "insight_extraction", "interval_hours": settings.insight_extraction_interval_hours, "type": "llm"},
            {"name": "entity_enrichment", "interval_hours": settings.entity_enrichment_interval_hours, "type": "llm"},
            {"name": "entity_merging", "interval_hours": settings.entity_merging_interval_hours, "type": "llm"},
            {"name": "consolidation", "interval_hours": settings.consolidation_interval_hours, "type": "llm"},
            {"name": "synthesis", "interval_hours": settings.synthesis_interval_hours, "type": "llm"},
            {"name": "contradiction_detection", "interval_hours": settings.contradiction_interval_hours, "type": "llm"},
            {"name": "cross_machine_insights", "interval_hours": settings.cross_machine_interval_hours, "type": "llm"},
            {"name": "extraction_quality", "interval_hours": settings.quality_interval_hours, "type": "llm"},
            {"name": "knowledge_crawl", "interval_hours": settings.knowledge_crawl_interval_hours, "type": "llm"},
            {"name": "quality_scoring", "interval_hours": settings.quality_scoring_interval_hours, "type": "llm"},
            {"name": "key_expansion", "interval_hours": settings.key_expansion_interval_hours, "type": "llm"},
            {"name": "entity_web_research", "interval_hours": settings.entity_research_interval_hours, "type": "llm"},
            {"name": "freshness_recrawl", "interval_hours": settings.freshness_interval_hours, "type": "llm"},
            {"name": "interest_expansion", "interval_hours": settings.interest_expansion_interval_hours, "type": "llm"},
            {"name": "system_pulse", "interval_hours": settings.system_pulse_interval_hours, "type": "llm"},
            {"name": "auto_optimize", "interval_hours": settings.auto_optimize_interval_hours, "type": "llm"},
            {"name": "community_detection", "interval_hours": settings.community_detection_interval_hours, "type": "llm"},
            {"name": "cooccurrence_linking", "interval_hours": settings.cooccurrence_interval_hours, "type": "llm"},
            {"name": "contextual_prefix_backfill", "interval_hours": 2.0, "type": "llm"},
            {"name": "lesson_classifier", "interval_hours": settings.lesson_classifier_interval_hours, "type": "llm"},
            {"name": "conversation_embedding_backfill", "interval_hours": 1.0, "type": "llm"},
            {"name": "observation_consolidate", "interval_hours": 0.5, "type": "llm"},
            {"name": "procedural_distill", "interval_hours": settings.procedural_distill_interval_hours, "type": "llm"},
            {"name": "claim_kind_classifier", "interval_hours": settings.claim_kind_interval_hours, "type": "llm"},
            {"name": "probe_generator", "interval_hours": settings.probe_generator_interval_hours, "type": "llm"},
            {"name": "reconciliation_sweep", "interval_hours": settings.reconciliation_interval_hours, "type": "llm"},
            {"name": "card_builder", "interval_hours": settings.card_builder_interval_hours, "type": "llm"},
            {"name": "card_factcheck", "interval_hours": settings.card_factcheck_interval_hours, "type": "llm"},
            {"name": "external_verify", "interval_hours": settings.external_verify_interval_hours, "type": "llm"},
            {"name": "edge_invalidation", "interval_hours": settings.edge_invalidation_interval_hours, "type": "llm"},
            {"name": "contradiction_gate_catchup", "interval_hours": settings.contradiction_gate_catchup_interval_hours, "type": "llm"},
        ]
        # github_sync is classified as "external" — it's network IO + embeddings only
        # (commit import uses skip_dedup=True, and extraction is fire-and-forget async).
        # Keeping it off the LLM semaphore so it can't be starved by timing-out LLM jobs.
        external_jobs = [
            {"name": "github_sync", "interval_hours": settings.github_sync_interval_hours, "type": "external"},
        ]
        return sql_jobs + llm_jobs + external_jobs

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._write_queue_running = True

        # Imported here (not module top) to avoid a circular import —
        # scheduler_jobs imports from this module's siblings at load time.
        from nobrainr import scheduler_jobs

        # Close orphaned 'running' rows from the previous process: a deploy
        # SIGKILLs in-flight jobs, their tracker rows never get an end
        # update, and the dashboard shows phantom running jobs forever
        # (7 orphans found in the 2026-08-14 bug hunt after a 6-deploy day).
        async def _close_orphan_runs():
            try:
                pool = await queries.get_pool()
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE scheduler_runs
                        SET status = 'killed', finished_at = now()
                        WHERE status = 'running'
                        """,
                    )
            except Exception:
                logger.exception("orphan scheduler_runs cleanup failed")

        # GPU-yield recency poll (2026-10-07): keeps its own memory of
        # "was a live-preferred model recently busy" instead of relying on
        # llama-swap to remember request history for us — see
        # extraction/llm.py's module comment for why. No-op when
        # gpu_yield_models is unset.
        from nobrainr.extraction.llm import gpu_yield_poll_loop

        self._tasks_pre = [
            asyncio.create_task(_close_orphan_runs()),
            asyncio.create_task(gpu_yield_poll_loop()),
        ]

        # Non-LLM jobs (existing)
        self._tasks = [
            asyncio.create_task(
                self._run_periodic(
                    "maintenance",
                    self._job_maintenance,
                    settings.maintenance_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "feedback_integration",
                    self._job_feedback_integration,
                    settings.feedback_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "memory_decay",
                    self._job_memory_decay,
                    settings.decay_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "chatgpt_quality_archive",
                    self._job_chatgpt_quality_archive,
                    24.0 * 3600,  # daily
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "auto_tier",
                    self._job_auto_tier,
                    6.0 * 3600,  # every 6 hours
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "entity_pruning",
                    self._job_entity_pruning,
                    4.0 * 3600,  # every 4 hours — aggressive pruning post-extraction
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "hub_dampening",
                    self._job_hub_dampening,
                    4.0 * 3600,  # every 4 hours — recompute entity specificity
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "bridge_detection",
                    self._job_bridge_detection,
                    6.0 * 3600,  # every 6 hours — after community_detection
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "retrieval_eval",
                    self._job_retrieval_eval,
                    settings.retrieval_eval_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "community_assign",
                    scheduler_jobs.community_assign,
                    settings.community_assign_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "memory_observability",
                    scheduler_jobs.memory_observability,
                    settings.observability_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "stability_reinforce",
                    scheduler_jobs.stability_reinforce,
                    settings.stability_reinforce_interval_hours * 3600,
                )
            ),
            asyncio.create_task(
                self._run_periodic(
                    "extraction_eval",
                    self._job_extraction_eval,
                    settings.extraction_eval_interval_hours * 3600,
                )
            ),
        ]

        # Monitoring jobs (non-LLM, subprocess-based)
        if settings.monitoring_enabled:
            from nobrainr import scheduler_jobs as sj

            self._tasks.append(
                asyncio.create_task(
                    self._run_periodic(
                        "monitor_health",
                        sj.monitor_health,
                        settings.monitoring_interval_hours * 3600,
                    )
                )
            )
            self._tasks.append(
                asyncio.create_task(
                    self._run_periodic(
                        "email_digest",
                        sj.send_email_digest,
                        24.0 * 3600,  # once per day
                    )
                )
            )
            self._tasks.append(
                asyncio.create_task(
                    self._run_periodic(
                        "knowledge_digest",
                        sj.send_knowledge_digest,
                        24.0 * 3600,  # once per day — the wonderful one
                    )
                )
            )
            self._tasks.append(
                asyncio.create_task(
                    self._run_periodic(
                        "reranker_eval",
                        sj.reranker_eval,
                        7 * 24.0 * 3600,  # weekly: regression gate on rerank quality
                    )
                )
            )

        # LLM-powered jobs (import here to avoid circular imports at module level)
        from nobrainr import scheduler_jobs

        llm_jobs = [
            ("auto_summarize", scheduler_jobs.auto_summarize,
             settings.summarize_interval_hours * 3600),
            ("insight_extraction", scheduler_jobs.insight_extraction,
             settings.insight_extraction_interval_hours * 3600),
            ("entity_enrichment", scheduler_jobs.entity_enrichment,
             settings.entity_enrichment_interval_hours * 3600),
            ("entity_merging", scheduler_jobs.entity_merging,
             settings.entity_merging_interval_hours * 3600),
            ("consolidation", scheduler_jobs.consolidation,
             settings.consolidation_interval_hours * 3600),
            ("synthesis", scheduler_jobs.synthesis,
             settings.synthesis_interval_hours * 3600),
            ("chatgpt_distill", scheduler_jobs.chatgpt_distill,
             settings.chatgpt_distill_interval_hours * 3600),
            # fact_extraction runs via dedicated _run_extraction_loop (not here)
            ("contradiction_detection", scheduler_jobs.contradiction_detection,
             settings.contradiction_interval_hours * 3600),
            ("cross_machine_insights", scheduler_jobs.cross_machine_insights,
             settings.cross_machine_interval_hours * 3600),
            ("extraction_quality", scheduler_jobs.extraction_quality,
             settings.quality_interval_hours * 3600),
            ("knowledge_crawl", scheduler_jobs.knowledge_crawl,
             settings.knowledge_crawl_interval_hours * 3600),
            ("quality_scoring", scheduler_jobs.quality_scoring,
             settings.quality_scoring_interval_hours * 3600),
            ("key_expansion", scheduler_jobs.key_expansion,
             _key_expansion_interval_seconds),
            ("entity_web_research", scheduler_jobs.entity_web_research,
             settings.entity_research_interval_hours * 3600),
            ("freshness_recrawl", scheduler_jobs.freshness_recrawl,
             settings.freshness_interval_hours * 3600),
            ("interest_expansion", scheduler_jobs.interest_expansion,
             settings.interest_expansion_interval_hours * 3600),
            ("system_pulse", scheduler_jobs.system_pulse,
             settings.system_pulse_interval_hours * 3600),
            ("auto_optimize", scheduler_jobs.auto_optimize,
             settings.auto_optimize_interval_hours * 3600),
            ("community_detection", scheduler_jobs.community_detection,
             settings.community_detection_interval_hours * 3600),
            ("cooccurrence_linking", scheduler_jobs.cooccurrence_linking,
             settings.cooccurrence_interval_hours * 3600),
            ("contextual_prefix_backfill", scheduler_jobs.contextual_prefix_backfill,
             2.0 * 3600),  # every 2h; each run processes 25 chunks, auto-idles when empty
            ("lesson_classifier", scheduler_jobs.lesson_classifier,
             settings.lesson_classifier_interval_hours * 3600),
            ("conversation_embedding_backfill", scheduler_jobs.conversation_embedding_backfill,
             1.0 * 3600),  # every 1h; 10 conv/run, ~4h to drain 2362 backlog
            ("observation_consolidate", scheduler_jobs.observation_consolidate,
             0.5 * 3600),  # every 30min; auto-idles when no thread has 5+ fresh obs
            ("procedural_distill", scheduler_jobs.procedural_distill,
             settings.procedural_distill_interval_hours * 3600),
            ("claim_kind_classifier", scheduler_jobs.claim_kind_classifier,
             settings.claim_kind_interval_hours * 3600),
            ("probe_generator", scheduler_jobs.probe_generator,
             settings.probe_generator_interval_hours * 3600),
            ("reconciliation_sweep", scheduler_jobs.reconciliation_sweep,
             settings.reconciliation_interval_hours * 3600),
            ("card_builder", scheduler_jobs.card_builder,
             settings.card_builder_interval_hours * 3600),
            ("card_factcheck", scheduler_jobs.card_factcheck,
             settings.card_factcheck_interval_hours * 3600),
            ("external_verify", scheduler_jobs.external_verify,
             settings.external_verify_interval_hours * 3600),
            ("edge_invalidation", scheduler_jobs.edge_invalidation,
             settings.edge_invalidation_interval_hours * 3600),
            ("contradiction_gate_catchup", scheduler_jobs.contradiction_gate_catchup,
             settings.contradiction_gate_catchup_interval_hours * 3600),
        ]

        for name, job_func, interval in llm_jobs:
            self._tasks.append(
                asyncio.create_task(
                    self._run_periodic_llm(
                        name, job_func, interval, LLM_JOB_DELAYS[name],
                    )
                )
            )

        # Dedicated extraction loop — runs continuously during backlog, idles when clear
        self._tasks.append(asyncio.create_task(self._run_extraction_loop()))

        # Memory write queue worker — continuously drains memory_store
        # requests enqueued by the MCP tool. No initial delay: the queue
        # should drain on startup if there's a backlog from the previous
        # process. Shares the LLM semaphore with periodic jobs so it
        # never dogpiles the GPU.
        self._write_worker_task = asyncio.create_task(self._memory_write_worker())
        self._tasks.append(self._write_worker_task)

        # Periodic orphan reaper. Defense-in-depth alongside the per-row
        # timeout inside the worker itself: if the worker's event loop
        # deadlocks (rather than just the LLM call inside it), this task
        # still unsticks the queue without requiring a container restart.
        self._tasks.append(
            asyncio.create_task(self._stale_processing_reaper())
        )

        # External-only jobs (network IO + embeddings, no LLM semaphore needed).
        # github_sync was formerly an LLM job but was starving behind timing-out
        # LLM jobs (30min × 5+ timeouts/3h = semaphore permanently held). See
        # Appendix H of OVERNIGHT_REPORT_2026-04-11.md for the full post-mortem.
        self._tasks.append(
            asyncio.create_task(
                self._run_periodic(
                    "github_sync",
                    scheduler_jobs.github_sync,
                    settings.github_sync_interval_hours * 3600,
                )
            )
        )

        sql_count = 7 + (2 if settings.monitoring_enabled else 0)
        logger.info(
            "Scheduler started with %d LLM jobs + %d SQL jobs. "
            "monitoring=%s (%.1fh), "
            "knowledge_crawl=%.1fh, entity_research=%.1fh, freshness=%.1fh, interest=%.1fh",
            len(llm_jobs),
            sql_count,
            "enabled" if settings.monitoring_enabled else "disabled",
            settings.monitoring_interval_hours,
            settings.knowledge_crawl_interval_hours,
            settings.entity_research_interval_hours,
            settings.freshness_interval_hours,
            settings.interest_expansion_interval_hours,
        )

    async def stop(self) -> None:
        self._running = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("Scheduler stopped")

    async def _run_periodic(self, name: str, job, interval_seconds: float) -> None:
        """Run a job periodically with initial delay and exception resilience.

        The per-job delay comes from SQL_JOB_DELAYS so restarts don't fire
        every maintenance job in the first minute. Falls back to the
        global INITIAL_DELAY_SECONDS when a job isn't listed.
        """
        initial = SQL_JOB_DELAYS.get(name, INITIAL_DELAY_SECONDS)
        await asyncio.sleep(initial)
        while self._running:
            try:
                logger.info("Running scheduled job: %s", name)
                async with _scheduler_run_tracker(name):
                    result = await job()
                await queries.log_scheduler_event(name, result)
                logger.info("Scheduled job '%s' completed: %s", name, result)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduled job '%s' failed", name)
                try:
                    await queries.log_scheduler_event(name, {
                        "error": "exception", "ran_at": datetime.now().isoformat(),
                    })
                except Exception:
                    pass
            await asyncio.sleep(interval_seconds)

    async def _memory_write_worker(self) -> None:
        """Drain memory_write_queue forever.

        Claims rows FIFO via FOR UPDATE SKIP LOCKED, processes each through
        ``store_memory_with_extraction`` under the shared LLM semaphore, and
        updates the queue row to ``done`` or ``failed`` (with exp-backoff
        retry on transient LLM failures). When the queue is empty, awaits
        ``write_queue.wait_for_pending`` for up to 2s so new writes wake
        the worker immediately without burning CPU on a busy poll.

        Exception-resilient: any unhandled error restarts the loop after a
        2s grace period. CancelledError propagates so shutdown is clean.
        """
        # Import lazily so this module doesn't import services.memory at
        # module load (circular-import guard).
        from nobrainr.db import write_queue
        from nobrainr.services.memory import store_memory_with_extraction

        logger.info("memory_write_worker started — draining memory_write_queue")

        # Orphan reaper — Phase G (v6.9, 2026-04-12). When the previous
        # container was killed mid-task (Coolify rotation, OOM, manual stop)
        # any row claimed by that worker stayed in status='processing' with
        # no heartbeat. The claim loop below only looks at 'pending' rows,
        # so orphans would sit forever unless manually flipped back. Run a
        # one-shot reset at startup so the new worker picks them up.
        try:
            orphaned = await write_queue.reset_stale_processing(stale_minutes=10)
            if orphaned > 0:
                logger.info(
                    "memory_write_worker: recovered %d orphan row(s) from a previous worker crash",
                    orphaned,
                )
        except Exception:
            # A reaper failure should never block the worker from starting.
            logger.exception("memory_write_worker: orphan reset failed (continuing)")

        # Use independent lifecycle flag so /api/scheduler/pause doesn't
        # silently kill the queue worker. Pause should only affect the
        # background LLM maintenance jobs, not durable write processing.
        while self._write_queue_running:
            self._write_inflight = None
            try:
                row = await write_queue.claim_next_pending()
                if row is None:
                    # Nothing to do — sleep until signalled or 2s elapses.
                    await write_queue.wait_for_pending(timeout=2.0)
                    continue

                queue_id = str(row["id"])
                self._write_inflight = (queue_id, time.monotonic())
                logger.info(
                    "memory_write_worker: claimed %s (attempt %d/%d)",
                    queue_id, row["attempts"], row["max_attempts"],
                )

                # DO NOT share the scheduler LLM semaphore. llama-server
                # already serialises at HTTP (n_parallel=1) so the Python-
                # level semaphore was redundant — and if any scheduler LLM
                # job hung on its call while holding it, the write queue
                # worker blocked forever on semaphore acquire (observed
                # 2026-04-20: worker stopped after 1 row because entity_merging
                # held _llm_semaphore on a stuck call; queue froze at 124
                # pending for 30+ min). Dropping the semaphore lets worker
                # proceed independently; priority is already handled by the
                # live-vs-scheduler cooldown in extraction/llm.py.
                if True:
                    try:
                        # Park for the GPU chat slot BEFORE starting the row
                        # budget (2026-08-15). ollama_chat's scheduler-kind
                        # calls park up to gpu_yield_max_wait_s (1800s) inside
                        # the call — inside the 600s row timeout below. Under
                        # sustained live GPU use the park ALONE exceeded the
                        # budget and rows died as "worker row timeout" without
                        # any work having failed (56 rows, 2026-08-14). Waiting
                        # here first means the in-call park clears instantly
                        # and the 600s covers actual work only.
                        #
                        # Only park when the call will actually run on the
                        # local GPU (2026-10-30). In split mode outside the
                        # local batch window the write goes remote and never
                        # touches the chat slot, yet the park held every
                        # write up to 30 min after any live qwen3-8b use.
                        #
                        # Park ONCE (2026-12-02): after this pre-park the
                        # row's calls must not park again inside the 600 s
                        # budget — under sustained live use (nightly eval)
                        # the in-call park ate the whole budget and every
                        # row timed out. _live_park_done is copied into the
                        # wait_for task's context, so it covers every LLM
                        # call of this row and nothing else.
                        park_token = None
                        try:
                            from nobrainr.extraction.llm import (
                                _live_park_done, _split_prefers_remote,
                                _wait_for_live_quiet,
                            )
                            if not (
                                settings.llm_remote_mode == "split"
                                and _split_prefers_remote("scheduler")
                            ):
                                await _wait_for_live_quiet(
                                    "scheduler",
                                    max_wait_s=settings.write_queue_park_max_s,
                                )
                            park_token = _live_park_done.set(True)
                        except Exception:
                            # Best-effort: a broken metrics endpoint must never
                            # block the queue; the in-call park remains as backup.
                            pass
                        try:
                            result = await asyncio.wait_for(
                                store_memory_with_extraction(
                                    content=row["content"],
                                    summary=row["summary"],
                                    tags=row["tags"],
                                    category=row["category"],
                                    source_type=row["source_type"] or "manual",
                                    source_machine=row["source_machine"],
                                    source_ref=row["source_ref"],
                                    confidence=row["confidence"] if row["confidence"] is not None else 1.0,
                                    metadata=row["metadata"],
                                    skip_dedup=bool(row["skip_dedup"]),
                                    contextual_prefix=row["contextual_prefix"],
                                    # Preserve the original event time: when the
                                    # agent enqueued this row (not when we got
                                    # around to processing it). Otherwise a
                                    # memory about Saturday's audit looks like
                                    # it happened today because the queue was
                                    # backlogged. See 2026-04-20 timeline bug.
                                    event_ts=row["enqueued_at"],
                                ),
                                timeout=MEMORY_WRITE_WORKER_ROW_TIMEOUT,
                            )
                        finally:
                            if park_token is not None:
                                _live_park_done.reset(park_token)
                        memory_id = (
                            result.get("id")
                            or result.get("updated_id")
                            or result.get("new_id")
                        )
                        await write_queue.mark_done(
                            queue_id,
                            memory_id=memory_id,
                            result_status=result.get("status", "unknown"),
                        )
                        logger.info(
                            "memory_write_worker: %s → %s (memory_id=%s)",
                            queue_id, result.get("status"), memory_id,
                        )
                    except asyncio.CancelledError:
                        raise
                    except asyncio.TimeoutError:
                        # The LLM (dedup/extraction) hung — don't let the
                        # worker block the queue. Mark the row failed with
                        # retry so it goes back to pending with backoff.
                        logger.warning(
                            "memory_write_worker: %s timed out after %ds — marking failed+retry",
                            queue_id, MEMORY_WRITE_WORKER_ROW_TIMEOUT,
                        )
                        await write_queue.mark_failed(
                            queue_id,
                            error=f"worker row timeout ({MEMORY_WRITE_WORKER_ROW_TIMEOUT}s)",
                            retry=True,
                        )
                    except Exception as e:
                        logger.exception(
                            "memory_write_worker: processing %s failed", queue_id,
                        )
                        # DNS/connect faults are infrastructure blips, not row
                        # failures — see mark_failed(transient=...).
                        _msg = str(e)
                        _transient = isinstance(e, (ConnectionError, OSError)) or any(
                            t in _msg for t in (
                                "Name or service not known",
                                "Temporary failure in name resolution",
                                "Connection refused",
                                "Connect call failed",
                            )
                        )
                        final_status = await write_queue.mark_failed(
                            queue_id, error=_msg, retry=True, transient=_transient,
                        )
                        logger.info(
                            "memory_write_worker: %s → %s after failure",
                            queue_id, final_status,
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "memory_write_worker: loop crashed, restarting in 2s",
                )
                await asyncio.sleep(2)

        logger.info("memory_write_worker stopped")

    async def _stale_processing_reaper(self) -> None:
        """Periodically reset memory_write_queue rows stuck in 'processing'.

        The worker itself carries a per-row timeout (see
        ``MEMORY_WRITE_WORKER_ROW_TIMEOUT``) so the common case of a hung
        LLM call is self-healing. This task exists for the rarer cases
        where the worker's own event loop stalls (GIL wedged on a sync
        call, asyncpg pool exhaustion, etc.) — situations where no
        in-process watchdog could fire. The startup reaper covered
        container-crash orphans; this covers alive-but-stuck orphans.
        """
        from nobrainr.db import write_queue

        # Skip the first tick — the worker's own startup reaper already
        # ran; no point resetting rows it just claimed.
        await asyncio.sleep(STALE_PROCESSING_REAPER_INTERVAL)

        while self._running:
            try:
                self._supervise_write_worker()
                inflight = self._write_inflight
                n = await write_queue.reset_stale_processing(
                    stale_minutes=10,
                    exclude_ids=[inflight[0]] if inflight else None,
                )
                if n > 0:
                    logger.warning(
                        "stale_processing_reaper: freed %d orphan row(s) "
                        "(worker stalled mid-claim)", n,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("stale_processing_reaper: tick failed")
            await asyncio.sleep(STALE_PROCESSING_REAPER_INTERVAL)

    def _supervise_write_worker(self) -> None:
        """Restart the write worker if its task died or holds one row too long.

        The worker's own loop survives ordinary exceptions; this covers the
        task ending anyway and a claim older than MEMORY_WRITE_WORKER_STALL_S,
        where the per-row timeout evidently did not fire. The cancelled
        worker's row stays 'processing'; the new worker's startup reset
        returns it to pending.
        """
        if not self._write_queue_running:
            return
        task = self._write_worker_task
        reason = None
        if task is None or task.done():
            reason = "worker task ended"
        elif self._write_inflight is not None:
            held = time.monotonic() - self._write_inflight[1]
            if held > MEMORY_WRITE_WORKER_STALL_S:
                reason = f"row {self._write_inflight[0]} held {held:.0f}s"
                task.cancel()
        if reason is None:
            return
        logger.error("memory_write_worker supervisor: %s — restarting worker", reason)
        self._write_inflight = None
        self._write_worker_task = asyncio.create_task(self._memory_write_worker())
        self._tasks.append(self._write_worker_task)

    async def _run_periodic_llm(
        self, name: str, job, interval_seconds, initial_delay: float,
    ) -> None:
        """Run an LLM job periodically with semaphore, timeout, and staggered start.

        ``interval_seconds`` is normally a fixed float, captured once at
        registration. Pass a zero-arg callable instead when the interval
        must change at runtime (e.g. a shorter night-window interval) —
        it's called fresh every cycle rather than captured once.
        """
        await asyncio.sleep(initial_delay)
        while self._running:
            # Soft-pause: when /api/scheduler/pause is called we skip
            # starting new LLM work but keep the loop alive so /resume
            # resumes instantly without re-creating tasks.
            if self._llm_jobs_paused:
                await asyncio.sleep(5)
                continue
            job_timeout = LLM_JOB_TIMEOUT_OVERRIDES.get(name, LLM_JOB_TIMEOUT)
            try:
                async with self._llm_semaphore:
                    logger.info("Running LLM job: %s", name)
                    async with _scheduler_run_tracker(name):
                        result = await asyncio.wait_for(job(), timeout=job_timeout)
                    await queries.log_scheduler_event(name, result)
                    logger.info("LLM job '%s' completed: %s", name, result)
            except asyncio.TimeoutError:
                logger.warning("LLM job '%s' timed out after %ds", name, job_timeout)
                await queries.log_scheduler_event(name, {
                    "error": "timeout", "ran_at": datetime.now().isoformat(),
                })
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("LLM job '%s' failed", name)
            # Fairness yield: after releasing semaphore, give other jobs a chance
            # to acquire it before this job's next sleep→acquire cycle
            await asyncio.sleep(5)
            await asyncio.sleep(
                interval_seconds() if callable(interval_seconds) else interval_seconds
            )

    async def _run_extraction_loop(self) -> None:
        """Dedicated extraction loop that runs continuously while backlog exists.

        Unlike _run_periodic_llm, this loop skips the interval sleep when there
        are pending memories — it grabs the GPU semaphore on every free cycle
        to clear the backlog as fast as possible. Falls back to a normal interval
        sleep when the queue is empty.
        """
        from nobrainr import scheduler_jobs
        from nobrainr.extraction.llm import (
            _in_night_window,
            fact_extraction_blackout_seconds,
        )
        await asyncio.sleep(LLM_JOB_DELAYS.get("fact_extraction", 60))
        job_timeout = LLM_JOB_TIMEOUT_OVERRIDES.get("fact_extraction", LLM_JOB_TIMEOUT)
        blackout_logged = False
        while self._running:
            if self._llm_jobs_paused:
                await asyncio.sleep(5)
                continue
            # Hard quiet window: start nothing. A run that began before the
            # window may still finish inside it (bounded by its timeout).
            quiet = fact_extraction_blackout_seconds()
            if quiet > 0:
                if not blackout_logged:
                    logger.info(
                        "fact_extraction: quiet window %s, no runs for %.0f min",
                        settings.fact_extraction_blackout, quiet / 60,
                    )
                    blackout_logged = True
                await asyncio.sleep(min(quiet, 300))
                continue
            blackout_logged = False
            # Assume work remains unless the run proves the backlog is empty
            # (timeouts/errors keep looping).
            pending = 1
            try:
                async with self._llm_semaphore:
                    logger.info("Running LLM job: fact_extraction")
                    async with _scheduler_run_tracker("fact_extraction"):
                        result = await asyncio.wait_for(
                            scheduler_jobs.fact_extraction(), timeout=job_timeout
                        )
                    await queries.log_scheduler_event("fact_extraction", result)
                    logger.info("LLM job 'fact_extraction' completed: %s", result)
                    pending = result.get("extracted", 0)
            except asyncio.TimeoutError:
                logger.warning("LLM job 'fact_extraction' timed out after %ds", job_timeout)
                await queries.log_scheduler_event("fact_extraction", {
                    "error": "timeout", "ran_at": datetime.now().isoformat(),
                })
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("LLM job 'fact_extraction' failed")

            # Fairness yield: always give other jobs a chance to acquire the semaphore
            await asyncio.sleep(5)

            # Was get_extraction_pending_count() — the ENTITY-extraction
            # backlog, not the fact backlog — so any failed entity extraction
            # kept this loop spinning on empty fact batches (~13k runs/day).

            if pending > 0:
                logger.debug("fact_extraction: %d pending, looping immediately", pending)
                # No interval sleep — grab semaphore again ASAP
            else:
                idle_interval = (
                    settings.fact_extraction_interval_hours_night
                    if _in_night_window()
                    else settings.fact_extraction_interval_hours
                ) * 3600
                logger.info("fact_extraction: backlog clear, sleeping %.0fs", idle_interval)
                await asyncio.sleep(idle_interval)

    @staticmethod
    async def _job_maintenance() -> dict:
        """Recompute importance + decay stability + analyze + apply retention
        (audit_log >7d, memory_versions keep-5).

        Guards against overlap with another maintenance invocation (scheduler
        tick racing an MCP-triggered run, or a prior tick still finishing)
        via a session-scoped Postgres advisory lock. ``pg_try_advisory_lock``
        returns false instead of blocking, so we just skip cleanly when
        another run is already in flight rather than queue up and deadlock.

        The lock key ``0x4e4252:maintenance`` is arbitrary — just needs to be
        stable across processes. 1735289411 ≈ hash('nobrainr_maintenance').
        """
        pool = await queries.get_pool()
        LOCK_KEY = 1735289411
        async with pool.acquire() as conn:
            acquired = await conn.fetchval(
                "SELECT pg_try_advisory_lock($1)", LOCK_KEY
            )
            if not acquired:
                logger.info("maintenance: another run is active, skipping this tick")
                return {
                    "status": "skipped",
                    "reason": "another_run_active",
                    "ran_at": datetime.now().isoformat(),
                }
            try:
                importance_count = await queries.recompute_importance()
                decay_count = await queries.decay_stability()
                retention = await queries.analyze_tables()
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)

        return {
            "importance_recomputed": importance_count,
            "stability_decayed": decay_count,
            "audit_log_pruned": retention["audit_log_pruned"],
            "memory_versions_pruned": retention["memory_versions_pruned"],
            "scheduler_runs_pruned": retention.get("scheduler_runs_pruned", 0),
            "ran_at": datetime.now().isoformat(),
        }

    @staticmethod
    async def _job_feedback_integration() -> dict:
        """Adjust importance based on memory_outcomes feedback."""
        updated = await queries.integrate_feedback_scores()
        return {
            "feedback_adjusted": updated,
            "ran_at": datetime.now().isoformat(),
        }

    @staticmethod
    async def _job_retrieval_eval() -> dict:
        """Run the retrieval golden-set eval and record metrics.

        Weekly sweep of Recall@10 / MRR / nDCG@10 so we catch regressions
        when swapping models or tweaking the RRF / reranker pipeline.

        Gate: skip if eval_runs already has a row within one interval
        window. Without this, every container restart fires the sweep
        again, which saturates the reranker on CPU for minutes and
        starves live memory_search requests (observed 2026-04-19).
        """
        from nobrainr.services.eval_retrieval import run_retrieval_eval

        pool = await queries.get_pool()
        interval_s = settings.retrieval_eval_interval_hours * 3600
        # Leave a small buffer so the first tick after a legitimate
        # interval expiry still qualifies (clock drift / job-start delay).
        cutoff_s = interval_s * 0.95
        async with pool.acquire() as conn:
            recent = await conn.fetchval(
                """
                SELECT 1 FROM eval_runs
                WHERE ran_at > now() - ($1 || ' seconds')::interval
                LIMIT 1
                """,
                str(cutoff_s),
            )
        if recent:
            logger.info(
                "retrieval_eval: skipping — recent run within "
                "%.1fh window",
                cutoff_s / 3600,
            )
            return {
                "status": "skipped",
                "reason": "recent_run_exists",
                "ran_at": datetime.now().isoformat(),
            }

        try:
            result = await run_retrieval_eval(
                model_tag=settings.extraction_model,
                notes="scheduler",
            )
        except Exception as exc:
            logger.exception("retrieval_eval job failed")
            return {
                "status": "error",
                "error": str(exc),
                "ran_at": datetime.now().isoformat(),
            }
        result["ran_at"] = datetime.now().isoformat()
        return result

    @staticmethod
    async def _job_extraction_eval() -> dict:
        """A/B extraction eval (current model vs prior) on a sample of memories.

        Gate: skip if a run already exists within one interval window — the
        judge path is slow (~1-2min per sample) and frequent repeats have
        no value.
        """
        from nobrainr.services.eval_extraction import run_extraction_eval

        pool = await queries.get_pool()
        interval_s = settings.extraction_eval_interval_hours * 3600
        cutoff_s = interval_s * 0.95
        async with pool.acquire() as conn:
            recent = await conn.fetchval(
                """
                SELECT 1 FROM extraction_eval_runs
                WHERE ran_at > now() - ($1 || ' seconds')::interval
                LIMIT 1
                """,
                str(cutoff_s),
            )
        if recent:
            logger.info("extraction_eval: skipping — recent run within %.1fh window",
                        cutoff_s / 3600)
            return {"status": "skipped", "reason": "recent_run_exists",
                    "ran_at": datetime.now().isoformat()}
        try:
            result = await run_extraction_eval(
                candidate_model=settings.extraction_model,
                incumbent_model=settings.extraction_eval_incumbent_model,
                sample_size=settings.extraction_eval_sample_size,
            )
        except Exception as exc:
            logger.exception("extraction_eval job failed")
            return {"status": "error", "error": str(exc),
                    "ran_at": datetime.now().isoformat()}
        result["ran_at"] = datetime.now().isoformat()
        return result

    @staticmethod
    async def _job_memory_decay() -> dict:
        """Archive stale, low-value memories that are never accessed."""
        from nobrainr import scheduler_jobs
        return await scheduler_jobs.memory_decay()

    @staticmethod
    async def _job_chatgpt_quality_archive() -> dict:
        """Archive low-importance ChatGPT memories by conversation age."""
        from nobrainr import scheduler_jobs
        return await scheduler_jobs.chatgpt_quality_archive()

    @staticmethod
    async def _job_auto_tier() -> dict:
        """Auto-assign memory tiers based on importance, access patterns, and quality."""
        counts = await queries.auto_tier_memories()
        counts["ran_at"] = datetime.now().isoformat()
        return counts

    @staticmethod
    async def _job_entity_pruning() -> dict:
        """Prune noise entities (<=1 memory link, older than 24h, no meaningful relations)."""
        from nobrainr import scheduler_jobs
        return await scheduler_jobs.entity_pruning()

    @staticmethod
    async def _job_hub_dampening() -> dict:
        """Compute IDF-like specificity scores for all entities."""
        from nobrainr import scheduler_jobs
        return await scheduler_jobs.hub_dampening()

    @staticmethod
    async def _job_bridge_detection() -> dict:
        """Find entities that bridge multiple communities."""
        from nobrainr import scheduler_jobs
        return await scheduler_jobs.bridge_detection()


# Module-level singleton
scheduler = Scheduler()
