"""Background scheduler for autonomous memory maintenance.

Every scheduled job is declared once in ``JOB_REGISTRY`` as a ``JobSpec``.
``Scheduler.get_jobs()``, ``Scheduler.start()``, and the derived delay/timeout
lookup dicts all read from that single registry — adding or changing a job
updates execution, dashboard introspection, stagger delay, and timeout in one
place.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from nobrainr.config import settings
from nobrainr.db import queries

logger = logging.getLogger("nobrainr")

JobKind = Literal["sql", "system", "llm", "external"]

INITIAL_DELAY_SECONDS = 60

# Default per-job timeout for LLM operations
LLM_JOB_TIMEOUT = 30 * 60  # 30 minutes

# Per-row timeout for memory_write_queue worker.
MEMORY_WRITE_WORKER_ROW_TIMEOUT = 10 * 60

# How often the orphan reaper runs while the worker is alive.
STALE_PROCESSING_REAPER_INTERVAL = 5 * 60

# Supervisor ceiling for one claimed row: full GPU park + row budget + margin.
MEMORY_WRITE_WORKER_STALL_S = (
    settings.gpu_yield_max_wait_s + MEMORY_WRITE_WORKER_ROW_TIMEOUT + 5 * 60
)


@asynccontextmanager
async def _scheduler_run_tracker(name: str):
    """Insert a scheduler_runs row at start, update at end with status +
    duration + truncated error message. Bookkeeping failures never block a job."""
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


def _key_expansion_interval_seconds() -> float:
    """Shorter interval inside settings.night_window — re-evaluated every cycle."""
    from nobrainr.extraction.llm import _in_night_window

    hours = (
        settings.key_expansion_interval_hours_night
        if _in_night_window()
        else settings.key_expansion_interval_hours
    )
    return hours * 3600


@dataclass(frozen=True)
class JobSpec:
    """Single declarative specification for a scheduled job."""

    name: str
    kind: JobKind
    interval_hours: Callable[[], float] | float
    target: str  # attribute name on nobrainr.jobs, or "scheduler.<method>"
    initial_delay: float = INITIAL_DELAY_SECONDS
    timeout_s: float | None = None
    runtime_interval_s: Callable[[], float] | None = None
    enabled: Callable[[], bool] | None = None
    dedicated: bool = False

    def configured_interval_hours(self) -> float:
        return float(self.interval_hours() if callable(self.interval_hours) else self.interval_hours)

    def configured_interval_seconds(self) -> float | Callable[[], float]:
        if self.runtime_interval_s is not None:
            return self.runtime_interval_s
        return self.configured_interval_hours() * 3600

    def is_enabled(self) -> bool:
        return True if self.enabled is None else bool(self.enabled())

    def resolve_runner(self, scheduler_cls: type[Scheduler]) -> Callable[[], Awaitable[dict]]:
        if self.target.startswith("scheduler."):
            return getattr(scheduler_cls, self.target.split(".", 1)[1])
        from nobrainr import jobs

        return getattr(jobs, self.target)


def _monitoring_enabled() -> bool:
    return bool(settings.monitoring_enabled)


# Single source of truth for all 52 periodic/background jobs.
JOB_REGISTRY: tuple[JobSpec, ...] = (
    # ── SQL maintenance & eval jobs ─────────────────────────────────────────
    JobSpec("maintenance", "sql", lambda: settings.maintenance_interval_hours, "scheduler._job_maintenance", initial_delay=60),
    JobSpec("feedback_integration", "sql", lambda: settings.feedback_interval_hours, "scheduler._job_feedback_integration", initial_delay=120),
    JobSpec("memory_decay", "sql", lambda: settings.decay_interval_hours, "memory_decay", initial_delay=300),
    JobSpec("chatgpt_quality_archive", "sql", 24.0, "chatgpt_quality_archive", initial_delay=INITIAL_DELAY_SECONDS),
    JobSpec("auto_tier", "sql", 6.0, "scheduler._job_auto_tier", initial_delay=600),
    JobSpec("entity_pruning", "sql", 4.0, "entity_pruning", initial_delay=900),
    JobSpec("hub_dampening", "sql", 4.0, "hub_dampening", initial_delay=1200),
    JobSpec("bridge_detection", "sql", 6.0, "bridge_detection", initial_delay=1500),
    JobSpec("retrieval_eval", "sql", lambda: settings.retrieval_eval_interval_hours, "scheduler._job_retrieval_eval", initial_delay=3600),
    JobSpec("extraction_eval", "sql", lambda: settings.extraction_eval_interval_hours, "scheduler._job_extraction_eval", initial_delay=INITIAL_DELAY_SECONDS),
    JobSpec("community_assign", "sql", lambda: settings.community_assign_interval_hours, "community_assign", initial_delay=480),
    JobSpec("memory_observability", "sql", lambda: settings.observability_interval_hours, "memory_observability", initial_delay=2400),
    JobSpec("stability_reinforce", "sql", lambda: settings.stability_reinforce_interval_hours, "stability_reinforce", initial_delay=1500),
    # ── System monitoring / digest jobs (gated by settings.monitoring_enabled) ──
    JobSpec("monitor_health", "system", lambda: settings.monitoring_interval_hours, "monitor_health", initial_delay=30, enabled=_monitoring_enabled),
    JobSpec("email_digest", "system", 24.0, "send_email_digest", initial_delay=300, enabled=_monitoring_enabled),
    JobSpec("knowledge_digest", "system", 24.0, "send_knowledge_digest", initial_delay=600, enabled=_monitoring_enabled),
    JobSpec("reranker_eval", "system", 168.0, "reranker_eval", initial_delay=1200, enabled=_monitoring_enabled),
    # ── LLM jobs (serialized on GPU semaphore, staggered across phases 1–5) ──
    JobSpec("chatgpt_distill", "llm", lambda: settings.chatgpt_distill_interval_hours, "chatgpt_distill", initial_delay=60, timeout_s=240 * 60),
    JobSpec("fact_extraction", "llm", lambda: settings.fact_extraction_interval_hours, "fact_extraction", initial_delay=3 * 60, dedicated=True),
    JobSpec("auto_summarize", "llm", lambda: settings.summarize_interval_hours, "auto_summarize", initial_delay=8 * 60),
    JobSpec("insight_extraction", "llm", lambda: settings.insight_extraction_interval_hours, "insight_extraction", initial_delay=17 * 60),
    JobSpec("entity_enrichment", "llm", lambda: settings.entity_enrichment_interval_hours, "entity_enrichment", initial_delay=4 * 60),
    JobSpec("entity_merging", "llm", lambda: settings.entity_merging_interval_hours, "entity_merging", initial_delay=30),
    JobSpec("consolidation", "llm", lambda: settings.consolidation_interval_hours, "consolidation", initial_delay=12 * 60),
    JobSpec("synthesis", "llm", lambda: settings.synthesis_interval_hours, "synthesis", initial_delay=14 * 60),
    JobSpec("contradiction_detection", "llm", lambda: settings.contradiction_interval_hours, "contradiction_detection", initial_delay=15 * 60),
    JobSpec("cross_machine_insights", "llm", lambda: settings.cross_machine_interval_hours, "cross_machine_insights", initial_delay=16 * 60),
    JobSpec("extraction_quality", "llm", lambda: settings.quality_interval_hours, "extraction_quality", initial_delay=10 * 60),
    JobSpec("knowledge_crawl", "llm", lambda: settings.knowledge_crawl_interval_hours, "knowledge_crawl", initial_delay=24 * 60),
    JobSpec("quality_scoring", "llm", lambda: settings.quality_scoring_interval_hours, "quality_scoring", initial_delay=1 * 60, timeout_s=60 * 60),
    JobSpec("key_expansion", "llm", lambda: settings.key_expansion_interval_hours, "key_expansion", initial_delay=7 * 60, runtime_interval_s=_key_expansion_interval_seconds),
    JobSpec("entity_web_research", "llm", lambda: settings.entity_research_interval_hours, "entity_web_research", initial_delay=26 * 60),
    JobSpec("freshness_recrawl", "llm", lambda: settings.freshness_interval_hours, "freshness_recrawl", initial_delay=28 * 60),
    JobSpec("interest_expansion", "llm", lambda: settings.interest_expansion_interval_hours, "interest_expansion", initial_delay=30 * 60),
    JobSpec("system_pulse", "llm", lambda: settings.system_pulse_interval_hours, "system_pulse", initial_delay=32 * 60),
    JobSpec("auto_optimize", "llm", lambda: settings.auto_optimize_interval_hours, "auto_optimize", initial_delay=34 * 60),
    JobSpec("community_detection", "llm", lambda: settings.community_detection_interval_hours, "community_detection", initial_delay=6 * 60, timeout_s=180 * 60),
    JobSpec("cooccurrence_linking", "llm", lambda: settings.cooccurrence_interval_hours, "cooccurrence_linking", initial_delay=2 * 60, timeout_s=120 * 60),
    JobSpec("contextual_prefix_backfill", "llm", 2.0, "contextual_prefix_backfill", initial_delay=5 * 60),
    JobSpec("lesson_classifier", "llm", lambda: settings.lesson_classifier_interval_hours, "lesson_classifier", initial_delay=38 * 60),
    JobSpec("conversation_embedding_backfill", "llm", 1.0, "conversation_embedding_backfill", initial_delay=9 * 60),
    # 12.12.2026: msg_send rows stored without a vector (embed budget missed). "system", not "llm":
    # embedding is not chat, the LLM pause must not hold agent messages unembedded for hours.
    JobSpec("memory_embedding_backfill", "system", 0.1, "memory_embedding_backfill", initial_delay=90),
    JobSpec("observation_consolidate", "llm", 0.5, "observation_consolidate", initial_delay=5 * 60),
    JobSpec("procedural_distill", "llm", lambda: settings.procedural_distill_interval_hours, "procedural_distill", initial_delay=40 * 60),
    JobSpec("claim_kind_classifier", "llm", lambda: settings.claim_kind_interval_hours, "claim_kind_classifier", initial_delay=9 * 60),
    JobSpec("probe_generator", "llm", lambda: settings.probe_generator_interval_hours, "probe_generator", initial_delay=42 * 60),
    JobSpec("reconciliation_sweep", "llm", lambda: settings.reconciliation_interval_hours, "reconciliation_sweep", initial_delay=44 * 60),
    JobSpec("card_builder", "llm", lambda: settings.card_builder_interval_hours, "card_builder", initial_delay=46 * 60, timeout_s=60 * 60),
    JobSpec("card_factcheck", "llm", lambda: settings.card_factcheck_interval_hours, "card_factcheck", initial_delay=48 * 60, timeout_s=60 * 60),
    JobSpec("external_verify", "llm", lambda: settings.external_verify_interval_hours, "external_verify", initial_delay=50 * 60),
    JobSpec("edge_invalidation", "llm", lambda: settings.edge_invalidation_interval_hours, "edge_invalidation", initial_delay=52 * 60),
    JobSpec("contradiction_gate_catchup", "llm", lambda: settings.contradiction_gate_catchup_interval_hours, "contradiction_gate_catchup", initial_delay=20 * 60),
    # ── External-only jobs (network IO + embeddings, off the LLM semaphore) ──
    JobSpec("github_sync", "external", lambda: settings.github_sync_interval_hours, "github_sync", initial_delay=INITIAL_DELAY_SECONDS),
)

JOB_SPECS_BY_NAME: dict[str, JobSpec] = {spec.name: spec for spec in JOB_REGISTRY}

# Derived backwards-compatible lookup tables (read-only views of JOB_REGISTRY)
SQL_JOB_DELAYS: dict[str, float] = {
    spec.name: spec.initial_delay
    for spec in JOB_REGISTRY
    if spec.kind in ("sql", "system")
}
LLM_JOB_DELAYS: dict[str, float] = {
    spec.name: spec.initial_delay
    for spec in JOB_REGISTRY
    if spec.kind == "llm"
}
LLM_JOB_TIMEOUT_OVERRIDES: dict[str, float] = {
    spec.name: spec.timeout_s
    for spec in JOB_REGISTRY
    if spec.kind == "llm" and spec.timeout_s is not None
}


class Scheduler:
    """Asyncio-based periodic task runner for memory maintenance jobs."""

    def __init__(self):
        self._tasks: list[asyncio.Task] = []
        self._running = False
        self._write_queue_running = False
        self._write_worker_task: asyncio.Task | None = None
        self._write_inflight: tuple[str, float] | None = None
        self._llm_jobs_paused = False
        self._llm_semaphore = asyncio.Semaphore(settings.scheduler_llm_concurrency)

    async def load_pause(self) -> None:
        """Take over the pause from before the restart."""
        try:
            pool = await queries.get_pool()
            async with pool.acquire() as conn:
                paused = await conn.fetchval("SELECT llm_jobs_paused FROM scheduler_state")
        except Exception:
            logger.exception("scheduler pause state not readable, LLM jobs will run")
            return
        if paused:  # never clear: a pause set while this read was running must hold
            self._llm_jobs_paused = True
            logger.warning("LLM jobs stay paused (set before the restart); resume via /api/scheduler/resume")

    async def set_pause(self, paused: bool) -> bool:
        """Pause or resume the LLM jobs now; returns whether the state was saved for the next start."""
        self._llm_jobs_paused = paused
        try:
            pool = await queries.get_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO scheduler_state (llm_jobs_paused) VALUES ($1)
                    ON CONFLICT (id) DO UPDATE
                    SET llm_jobs_paused = EXCLUDED.llm_jobs_paused, updated_at = now()
                    """,
                    paused,
                )
        except Exception:
            logger.exception("scheduler pause state not saved")
            return False
        return True

    @property
    def running(self) -> bool:
        return self._running

    def get_jobs(self) -> list[dict]:
        """Return all registered jobs with their configuration."""
        return [
            {
                "name": spec.name,
                "interval_hours": spec.configured_interval_hours(),
                "type": spec.kind,
            }
            for spec in JOB_REGISTRY
        ]

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._write_queue_running = True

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

        from nobrainr.extraction.llm import gpu_yield_poll_loop

        self._tasks_pre = [
            asyncio.create_task(_close_orphan_runs()),
            # Jobs wait out their initial delay first, so this is read before any of them starts.
            asyncio.create_task(self.load_pause()),
            asyncio.create_task(gpu_yield_poll_loop()),
        ]

        self._tasks = []
        started_counts: dict[str, int] = {"sql": 0, "system": 0, "llm": 0, "external": 0}

        for spec in JOB_REGISTRY:
            if not spec.is_enabled() or spec.dedicated:
                continue
            runner = spec.resolve_runner(type(self))
            interval = spec.configured_interval_seconds()
            if spec.kind == "llm":
                self._tasks.append(
                    asyncio.create_task(
                        self._run_periodic_llm(
                            spec.name,
                            runner,
                            interval,
                            spec.initial_delay,
                            timeout_s=spec.timeout_s,
                        )
                    )
                )
            else:
                self._tasks.append(
                    asyncio.create_task(
                        self._run_periodic(
                            spec.name,
                            runner,
                            interval,
                            initial_delay=spec.initial_delay,
                        )
                    )
                )
            started_counts[spec.kind] += 1

        # Dedicated extraction loop — runs continuously during backlog, idles when clear
        self._tasks.append(asyncio.create_task(self._run_extraction_loop()))
        started_counts["llm"] += 1

        # Memory write queue worker + orphan reaper
        self._write_worker_task = asyncio.create_task(self._memory_write_worker())
        self._tasks.append(self._write_worker_task)
        self._tasks.append(asyncio.create_task(self._stale_processing_reaper()))

        logger.info(
            "Scheduler started with %d LLM jobs, %d SQL jobs, %d system jobs, %d external jobs. "
            "monitoring=%s (%.1fh), "
            "knowledge_crawl=%.1fh, entity_research=%.1fh, freshness=%.1fh, interest=%.1fh",
            started_counts["llm"],
            started_counts["sql"],
            started_counts["system"],
            started_counts["external"],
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

    async def _run_periodic(
        self,
        name: str,
        job,
        interval_seconds,
        initial_delay: float | None = None,
    ) -> None:
        """Run a non-LLM job periodically with initial delay and exception resilience."""
        initial = (
            initial_delay
            if initial_delay is not None
            else SQL_JOB_DELAYS.get(name, INITIAL_DELAY_SECONDS)
        )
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
                    await queries.log_scheduler_event(
                        name,
                        {"error": "exception", "ran_at": datetime.now().isoformat()},
                    )
                except Exception:
                    pass
            await asyncio.sleep(
                interval_seconds() if callable(interval_seconds) else interval_seconds
            )

    async def _memory_write_worker(self) -> None:
        """Drain memory_write_queue FIFO via FOR UPDATE SKIP LOCKED."""
        from nobrainr.db import write_queue
        from nobrainr.services.memory import store_memory_with_extraction

        logger.info("memory_write_worker started — draining memory_write_queue")

        try:
            orphaned = await write_queue.reset_stale_processing(stale_minutes=10)
            if orphaned > 0:
                logger.info(
                    "memory_write_worker: recovered %d orphan row(s) from a previous worker crash",
                    orphaned,
                )
        except Exception:
            logger.exception("memory_write_worker: orphan reset failed (continuing)")

        while self._write_queue_running:
            self._write_inflight = None
            try:
                row = await write_queue.claim_next_pending()
                if row is None:
                    await write_queue.wait_for_pending(timeout=2.0)
                    continue

                queue_id = str(row["id"])
                self._write_inflight = (queue_id, time.monotonic())
                logger.info(
                    "memory_write_worker: claimed %s (attempt %d/%d)",
                    queue_id,
                    row["attempts"],
                    row["max_attempts"],
                )

                try:
                    park_token = None
                    try:
                        from nobrainr.extraction.llm import (
                            _live_park_done,
                            _split_prefers_remote,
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
                        queue_id,
                        result.get("status"),
                        memory_id,
                    )
                except asyncio.CancelledError:
                    raise
                except asyncio.TimeoutError:
                    logger.warning(
                        "memory_write_worker: %s timed out after %ds — marking failed+retry",
                        queue_id,
                        MEMORY_WRITE_WORKER_ROW_TIMEOUT,
                    )
                    await write_queue.mark_failed(
                        queue_id,
                        error=f"worker row timeout ({MEMORY_WRITE_WORKER_ROW_TIMEOUT}s)",
                        retry=True,
                    )
                except Exception as e:
                    logger.exception(
                        "memory_write_worker: processing %s failed",
                        queue_id,
                    )
                    _msg = str(e)
                    _transient = isinstance(e, (ConnectionError, OSError)) or any(
                        t in _msg
                        for t in (
                            "Name or service not known",
                            "Temporary failure in name resolution",
                            "Connection refused",
                            "Connect call failed",
                        )
                    )
                    final_status = await write_queue.mark_failed(
                        queue_id,
                        error=_msg,
                        retry=True,
                        transient=_transient,
                    )
                    logger.info(
                        "memory_write_worker: %s → %s after failure",
                        queue_id,
                        final_status,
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
        """Periodically reset memory_write_queue rows stuck in 'processing'."""
        from nobrainr.db import write_queue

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
                        "(worker stalled mid-claim)",
                        n,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("stale_processing_reaper: tick failed")
            await asyncio.sleep(STALE_PROCESSING_REAPER_INTERVAL)

    def _supervise_write_worker(self) -> None:
        """Restart the write worker if its task died or holds one row too long."""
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
        self,
        name: str,
        job,
        interval_seconds,
        initial_delay: float,
        timeout_s: float | None = None,
    ) -> None:
        """Run an LLM job periodically with semaphore, timeout, and staggered start."""
        await asyncio.sleep(initial_delay)
        while self._running:
            if self._llm_jobs_paused:
                await asyncio.sleep(5)
                continue
            job_timeout = (
                timeout_s
                if timeout_s is not None
                else LLM_JOB_TIMEOUT_OVERRIDES.get(name, LLM_JOB_TIMEOUT)
            )
            try:
                async with self._llm_semaphore:
                    logger.info("Running LLM job: %s", name)
                    async with _scheduler_run_tracker(name):
                        result = await asyncio.wait_for(job(), timeout=job_timeout)
                    await queries.log_scheduler_event(name, result)
                    logger.info("LLM job '%s' completed: %s", name, result)
            except asyncio.TimeoutError:
                logger.warning("LLM job '%s' timed out after %ds", name, job_timeout)
                await queries.log_scheduler_event(
                    name,
                    {"error": "timeout", "ran_at": datetime.now().isoformat()},
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("LLM job '%s' failed", name)
            await asyncio.sleep(5)
            await asyncio.sleep(
                interval_seconds() if callable(interval_seconds) else interval_seconds
            )

    async def _run_extraction_loop(self) -> None:
        """Dedicated fact_extraction loop — runs continuously while backlog exists."""
        from nobrainr import jobs
        from nobrainr.extraction.llm import (
            _in_night_window,
            fact_extraction_blackout_seconds,
        )

        spec = JOB_SPECS_BY_NAME["fact_extraction"]
        await asyncio.sleep(spec.initial_delay)
        job_timeout = spec.timeout_s if spec.timeout_s is not None else LLM_JOB_TIMEOUT
        blackout_logged = False
        while self._running:
            if self._llm_jobs_paused:
                await asyncio.sleep(5)
                continue
            quiet = fact_extraction_blackout_seconds()
            if quiet > 0:
                if not blackout_logged:
                    logger.info(
                        "fact_extraction: quiet window %s, no runs for %.0f min",
                        settings.fact_extraction_blackout,
                        quiet / 60,
                    )
                    blackout_logged = True
                await asyncio.sleep(min(quiet, 300))
                continue
            blackout_logged = False
            pending = 1
            try:
                async with self._llm_semaphore:
                    logger.info("Running LLM job: fact_extraction")
                    async with _scheduler_run_tracker("fact_extraction"):
                        result = await asyncio.wait_for(
                            jobs.fact_extraction(), timeout=job_timeout
                        )
                    await queries.log_scheduler_event("fact_extraction", result)
                    logger.info("LLM job 'fact_extraction' completed: %s", result)
                    pending = result.get("extracted", 0)
            except asyncio.TimeoutError:
                logger.warning("LLM job 'fact_extraction' timed out after %ds", job_timeout)
                await queries.log_scheduler_event(
                    "fact_extraction",
                    {"error": "timeout", "ran_at": datetime.now().isoformat()},
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("LLM job 'fact_extraction' failed")

            await asyncio.sleep(5)

            if pending > 0:
                logger.debug("fact_extraction: %d pending, looping immediately", pending)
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
        under a non-blocking session advisory lock."""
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
        """Run the retrieval golden-set eval and record metrics (interval-gated)."""
        from nobrainr.services.eval_retrieval import run_retrieval_eval

        pool = await queries.get_pool()
        interval_s = settings.retrieval_eval_interval_hours * 3600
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
                "retrieval_eval: skipping — recent run within %.1fh window",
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
        """A/B extraction eval (current model vs prior) on a sample of memories."""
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
            logger.info(
                "extraction_eval: skipping — recent run within %.1fh window",
                cutoff_s / 3600,
            )
            return {
                "status": "skipped",
                "reason": "recent_run_exists",
                "ran_at": datetime.now().isoformat(),
            }
        try:
            result = await run_extraction_eval(
                candidate_model=settings.extraction_model,
                incumbent_model=settings.extraction_eval_incumbent_model,
                sample_size=settings.extraction_eval_sample_size,
            )
        except Exception as exc:
            logger.exception("extraction_eval job failed")
            return {
                "status": "error",
                "error": str(exc),
                "ran_at": datetime.now().isoformat(),
            }
        result["ran_at"] = datetime.now().isoformat()
        return result

    @staticmethod
    async def _job_auto_tier() -> dict:
        """Auto-assign memory tiers based on importance, access patterns, and quality."""
        counts = await queries.auto_tier_memories()
        counts["ran_at"] = datetime.now().isoformat()
        return counts


# Module-level singleton
scheduler = Scheduler()
