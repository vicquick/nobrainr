"""Write-time contradiction gate (T4, HEART PLAN, 2026-07-24).

The dedup gate (decide_write_action) catches near-duplicates at
similarity >= 0.78 and is prompt-biased toward ADD — by design. But
CONTRADICTIONS are rarely near-duplicates: "the LLM is gemma3" vs
"migrated to qwen3.6-27b" sits around 0.6 similarity, sails through as
ADD, and the stale fact keeps ranking as current truth until the 12h
reconciliation sweep maybe reaches it (measured 2026-07-24: supersede
throughput 389 per 1,918 new memories in 14d — inflow outruns cleanup
~5:1; 9/21 context cards below the 0.7 accuracy bar from inherited
staleness).

This gate runs AFTER an ADD decision, in the 0.55–0.78 similarity band,
against HIGH-TRUST (>= 0.7) working-state memories only, and supersedes
the old row immediately via the canonical supersede_memory() (column,
not metadata — the 2026-07-09 lesson).

Design verified against the field (2026-07-24 research pass):
- arxiv 2606.27472 "Supersede": the supersession gap is a memory-
  MAINTENANCE failure that model scale does not fix (gpt-5.4 drops
  92%→77% with self-maintained memory); the fix is a verifiable,
  DB-level which-version-is-current signal — exactly this gate + the
  superseded_by column.
- Mem0's ADD/UPDATE/DELETE is likewise a prompted (not learned) policy —
  production-standard.
- Zep/Graphiti invalidate temporal edges on contradiction at write time;
  this is the memory-level analogue.

Cost control: skipped entirely when no candidate is in band (one vector
query); at most one LLM call per write, judging up to 3 candidates in a
single batched prompt (under GPU contention, N sequential calls each
starve in the queue — 2026-07-22 lesson).
"""

from __future__ import annotations

import asyncio
import logging
import time

from nobrainr.config import settings
from nobrainr.db.pool import get_pool
from nobrainr.extraction.llm import ollama_chat

logger = logging.getLogger("nobrainr")

#: claim kinds whose truth changes with the world — the only ones a new
#: write can make stale. Timeless kinds (creative/reference/historical)
#: are never superseded by this gate.
WORKING_STATE_KINDS = (
    "infra-state", "code-state", "incident-fix", "design-decision", "plan", "fact",
)

CONTRADICTION_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "i": {"type": "integer"},
                    "verdict": {
                        "type": "string",
                        "enum": ["supersedes", "compatible", "unrelated"],
                    },
                    "reason": {"type": "string"},
                },
                "required": ["i", "verdict"],
            },
        }
    },
    "required": ["verdicts"],
}

_CONTRADICTION_SYSTEM = (
    "A NEW note was just written to a knowledge base. For each numbered "
    "OLD note, decide:\n"
    "- supersedes: NEW and OLD assert about the SAME subject and NEW "
    "makes OLD outdated or wrong (a migration happened, a value changed, "
    "a plan was replaced, a fix changed the state). The newer note is "
    "the truth.\n"
    "- compatible: both can be true (different subjects, different "
    "aspects, OLD is historical context NEW builds on).\n"
    "- unrelated: not about the same thing.\n"
    "Be conservative: 'supersedes' ONLY when keeping OLD as current "
    "truth would mislead someone. Additions of detail are compatible."
)


async def check_and_supersede(
    new_id: str,
    content: str,
    embedding: list[float],
) -> list[dict]:
    """Find high-trust working-state memories the new write contradicts
    and supersede them immediately. Returns the superseded rows' info.

    Never raises — a gate failure must not block or delay the write path.
    Never waits longer than contradiction_gate_park_max_s for a busy GPU
    (+ contradiction_gate_call_timeout_s for the call itself): a write the
    gate could not judge in time is marked in contradiction_gate_pending
    and judged later by catch_up_pending() (2026-12-01, #192).
    """
    if not settings.contradiction_gate_enabled:
        return []
    try:
        return await _run_gate(new_id, content, embedding, bounded=True)
    except Exception:
        logger.exception("contradiction gate failed (write %s unaffected)", new_id)
        # Surface the failure where the daily digest can see it (2026-07-27:
        # the gate silently failed on every write for 2 days — never-raises
        # must not mean never-counted; the chew table is what gets read).
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO llm_chew_metrics
                        (pipeline, items_processed, api_errors, elapsed_ms, notes)
                    VALUES ('contradiction-gate', 1, 1, 0, 'gate exception — see container log')
                    """
                )
        except Exception:
            pass
        # The gate is still owed for this write — let the catch-up job retry.
        await _mark_pending(new_id, "error", 0)
        return []


async def _gpu_quiet_within(limit_s: float) -> bool:
    """True as soon as no host GPU lease is held and no live model served a
    request recently; False if that is still not the case after limit_s.

    Same signals the scheduler park uses (llm._wait_for_live_quiet), but
    bounded by limit_s instead of gpu_yield_max_wait_s (1800 s).
    """
    from nobrainr.extraction import llm as _llm

    waited = 0.0
    step = max(0.5, min(settings.gpu_yield_poll_s, 5.0))
    while True:
        if not _llm.gpu_lease_held() and not await _llm._live_model_active():
            return True
        if waited >= limit_s:
            return False
        nap = min(step, limit_s - waited)
        await asyncio.sleep(nap)
        waited += nap


async def _mark_pending(new_id: str, reason: str, elapsed_ms: int) -> None:
    """Record that the gate is still owed for new_id (+ one skip count)."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO contradiction_gate_pending (memory_id, reason)
                VALUES ($1::uuid, $2)
                ON CONFLICT (memory_id) DO UPDATE SET reason = EXCLUDED.reason
                """,
                new_id, reason,
            )
            await conn.execute(
                """
                INSERT INTO llm_chew_metrics
                    (pipeline, items_processed, items_skipped, api_errors, elapsed_ms, notes)
                VALUES ('contradiction-gate-skip', 0, 1, 0, $1, $2)
                """,
                elapsed_ms, reason,
            )
        logger.info("contradiction gate deferred for %s (%s)", new_id, reason)
    except Exception:
        logger.exception("contradiction gate: could not mark %s as pending", new_id)


async def _run_gate(
    new_id: str,
    content: str,
    embedding: list[float],
    *,
    bounded: bool,
) -> list[dict]:
    """bounded=True (write path): wait at most park_max_s for a quiet GPU and
    call_timeout_s for the LLM, else mark pending and return []. bounded=False
    (catch-up job): normal scheduler behaviour, the job timeout is the bound.
    """
    import numpy as np

    from nobrainr.config import settings as _cfg

    pool = await get_pool()
    # Pass the RAW vector (np.float32) — the pool's pgvector codec encodes
    # it. A pre-formatted "[...]" string crashes the halfvec codec
    # (ValueError: could not convert string to float) — found 2026-07-27
    # after the gate silently failed on EVERY write for 2 days behind the
    # never-raises guard. Mocked tests cannot see codecs; the canonical
    # pattern is queries.py's np.array + ::halfvec(N) cast.
    vec = np.array(embedding, dtype=np.float32)
    hv = f"halfvec({_cfg.embedding_dimensions})"
    async with pool.acquire() as conn:
        candidates = await conn.fetch(
            f"""
            SELECT id, summary, content, claim_kind, trust_score,
                   1 - (embedding::{hv} <=> $1::{hv}) AS similarity
            FROM memories
            WHERE superseded_by IS NULL
              AND id <> $4::uuid
              AND claim_kind = ANY($5::text[])
              AND COALESCE(trust_score, 0) >= $6
              AND embedding IS NOT NULL
              AND 1 - (embedding::{hv} <=> $1::{hv}) BETWEEN $2 AND $3
              -- Only notes OLDER than the one being judged (redteam #193):
              -- the catch-up job runs hours later, when newer notes on the
              -- same subject exist; letting the old note "supersede" them
              -- would hide the current state. Row comparison = id tiebreak.
              AND (created_at, id) < (
                  SELECT m2.created_at, m2.id FROM memories m2 WHERE m2.id = $4::uuid
              )
            ORDER BY embedding::{hv} <=> $1::{hv}
            LIMIT 3
            """,
            vec,
            settings.contradiction_gate_sim_min,
            settings.contradiction_gate_sim_max,
            new_id,
            list(WORKING_STATE_KINDS),
            settings.contradiction_gate_min_trust,
        )
    if not candidates:
        return []

    numbered = "\n\n".join(
        f"[{i}] ({c['claim_kind']}) {(c['summary'] or '')[:100]}\n{c['content'][:450]}"
        for i, c in enumerate(candidates)
    )
    call = ollama_chat(
        system=_CONTRADICTION_SYSTEM,
        user=f"NEW note:\n{content[:800]}\n\nOLD notes:\n{numbered}",
        schema=CONTRADICTION_SCHEMA,
        temperature=0.1,
        caller_kind="scheduler",  # yields to live GPU use
        think=False,
    )
    if bounded:
        t0 = time.monotonic()
        if not await _gpu_quiet_within(settings.contradiction_gate_park_max_s):
            call.close()
            await _mark_pending(
                new_id, "gpu-busy",
                int((time.monotonic() - t0) * 1000),
            )
            return []
        try:
            resp = await asyncio.wait_for(
                call, timeout=settings.contradiction_gate_call_timeout_s,
            )
        except asyncio.TimeoutError:
            await _mark_pending(
                new_id, "call-timeout",
                int((time.monotonic() - t0) * 1000),
            )
            return []
    else:
        resp = await call
    if not isinstance(resp, dict) or not isinstance(resp.get("verdicts"), list):
        # A response without verdicts is a failed judgement, not "nothing to
        # supersede" — raising keeps the catch-up marker (and counts it).
        raise RuntimeError("contradiction gate: LLM response without verdicts")

    from nobrainr.db.queries import supersede_memory

    superseded: list[dict] = []
    for v in resp["verdicts"]:
        if v.get("verdict") != "supersedes":
            continue
        idx = v.get("i")
        if not isinstance(idx, int) or not (0 <= idx < len(candidates)):
            continue
        old = candidates[idx]
        ok = await supersede_memory(
            str(old["id"]), new_id,
            reason=f"write-time contradiction gate: {(v.get('reason') or '')[:150]}",
        )
        if ok:
            superseded.append({
                "id": str(old["id"]),
                "reason": (v.get("reason") or "")[:150],
            })
            logger.info(
                "contradiction gate: %s superseded by %s (%s)",
                old["id"], new_id, (v.get("reason") or "")[:80],
            )
    return superseded


#: rows that failed this often stay in the table (visible in the open count)
#: but are no longer retried automatically.
CATCHUP_MAX_ATTEMPTS = 5


async def catch_up_pending(limit: int) -> dict:
    """Judge writes the bounded gate deferred (contradiction_gate_pending).

    Runs as a scheduler LLM job: parks behind live GPU use like any batch
    job (bounded by the job timeout), so it does its work in quiet windows.
    A marker is removed only after the gate actually ran (or the memory is
    gone/superseded); a failure keeps it and counts the attempt.
    """
    pool = await get_pool()
    out = {"open_before": 0, "checked": 0, "superseded": 0, "gone": 0,
           "failed": 0, "open_after": 0}
    async with pool.acquire() as conn:
        out["open_before"] = await conn.fetchval(
            "SELECT count(*) FROM contradiction_gate_pending"
        )
        rows = await conn.fetch(
            """
            SELECT p.memory_id, m.content, m.embedding, m.superseded_by
            FROM contradiction_gate_pending p
            LEFT JOIN memories m ON m.id = p.memory_id
            WHERE p.attempts < $2
            ORDER BY p.attempts, p.marked_at
            LIMIT $1
            """,
            limit, CATCHUP_MAX_ATTEMPTS,
        )
    t0 = time.monotonic()
    for r in rows:
        mid = str(r["memory_id"])
        if r["content"] is None or r["superseded_by"] is not None or r["embedding"] is None:
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM contradiction_gate_pending WHERE memory_id = $1::uuid", mid,
                )
            out["gone"] += 1
            continue
        try:
            sup = await _run_gate(mid, r["content"], r["embedding"], bounded=False)
        except Exception:
            logger.exception("contradiction gate catch-up failed for %s", mid)
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE contradiction_gate_pending
                    SET attempts = attempts + 1, last_attempt_at = now()
                    WHERE memory_id = $1::uuid
                    """,
                    mid,
                )
            out["failed"] += 1
            continue
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM contradiction_gate_pending WHERE memory_id = $1::uuid", mid,
            )
        out["checked"] += 1
        out["superseded"] += len(sup)
    async with pool.acquire() as conn:
        out["open_after"] = await conn.fetchval(
            "SELECT count(*) FROM contradiction_gate_pending"
        )
        await conn.execute(
            """
            INSERT INTO llm_chew_metrics
                (pipeline, items_processed, items_skipped, api_errors, elapsed_ms, notes)
            VALUES ('contradiction-gate-catchup', $1, $2, $3, $4, $5)
            """,
            out["checked"], out["gone"], out["failed"],
            int((time.monotonic() - t0) * 1000),
            f"open={out['open_after']} superseded={out['superseded']}",
        )
    return out
