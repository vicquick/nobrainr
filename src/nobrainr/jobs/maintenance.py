"""Maintenance, scoring, summarization, backfill, and system-monitoring jobs."""

import logging
from datetime import datetime

import numpy as np

from nobrainr.config import settings
from nobrainr.db import queries
from nobrainr.db.pool import get_pool
from nobrainr.embeddings.ollama import embed_text
from nobrainr.extraction.dedup import DEDUP_SCHEMA
from nobrainr.extraction.llm import ollama_chat
from nobrainr.jobs._common import _hostname, _yield_to_live_requests

logger = logging.getLogger("nobrainr")

SUMMARIZE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "One-sentence summary, max 15 words",
        },
    },
    "required": ["summary"],
}

LESSON_CLASSIFIER_SCHEMA = {
    "type": "object",
    "properties": {
        "is_lesson": {
            "type": "boolean",
            "description": (
                "True if this memory documents a MISTAKE surfaced, a FIX "
                "applied, a CORRECTION of prior understanding, an INCIDENT "
                "and its resolution, or LEARNING from an experience that "
                "went wrong. Session logs, architecture references, business "
                "plans, and neutral research notes are NOT lessons."
            ),
        },
        "confidence": {
            "type": "integer",
            "minimum": 1,
            "maximum": 5,
            "description": "1=very uncertain, 5=highly confident",
        },
        "reason": {
            "type": "string",
            "description": "One short sentence explaining why (max 20 words)",
        },
    },
    "required": ["is_lesson", "confidence", "reason"],
}

async def auto_summarize() -> dict:
    """Generate summaries for memories that lack them."""
    model = settings.scheduler_llm_model
    batch = await queries.get_unsummarized_memories(settings.summarize_batch_size)
    if not batch:
        return {"summarized": 0, "ran_at": datetime.now().isoformat()}

    count = 0
    for mem in batch:
        try:
            result = await ollama_chat(
                system="You are a concise summarizer. Summarize the given text in one sentence, max 15 words.",
                user=mem["content"][:3000],
                schema=SUMMARIZE_SCHEMA,
                model=model,
                timeout=600.0,
                think=False,
            )
            summary = result.get("summary", "").strip()
            if summary:
                await queries.update_memory(
                    mem["id"], summary=summary,
                    _changed_by="scheduler:auto_summarize",
                    _change_type="auto_summarize",
                )
                count += 1
        except Exception:
            logger.exception("auto_summarize failed for memory %s", mem["id"][:8])
        await _yield_to_live_requests()

    return {"summarized": count, "batch_size": len(batch), "ran_at": datetime.now().isoformat()}

async def consolidation() -> dict:
    """Find and merge highly similar memory pairs."""
    model = settings.scheduler_llm_model
    pairs = await queries.get_similar_memory_pairs(
        threshold=0.88, limit=settings.consolidation_batch_size,
    )
    if not pairs:
        return {"merged": 0, "checked": 0, "ran_at": datetime.now().isoformat()}

    merged = 0
    checked = 0
    for pair in pairs:
        try:
            result = await ollama_chat(
                system=(
                    "You are a deduplication assistant. Compare two memories and decide "
                    "if they should be merged. If yes, produce a merged version that "
                    "combines all unique information from both."
                ),
                user=(
                    "Should these two memories be merged?\n\n"
                    f"Memory A:\n{pair['content_a'][:1500]}\n\n"
                    f"Memory B (similarity {pair.get('similarity', 0):.4f}):\n{pair['content_b'][:1500]}"
                ),
                schema=DEDUP_SCHEMA,
                model=model,
                timeout=90.0,
            )

            id_a = str(pair["id_a"])
            id_b = str(pair["id_b"])

            if result.get("should_merge") and result.get("merged_content"):
                # Triggers snapshot old state automatically
                merged_content = result["merged_content"]
                embedding = await embed_text(merged_content)
                await queries.update_memory(
                    id_a, content=merged_content, embedding=embedding,
                    _changed_by="scheduler:consolidation",
                    _change_type="consolidation",
                    _change_reason=result.get("reason", "Merged with " + id_b),
                )
                await queries.update_memory(
                    id_b, category="_archived",
                    _changed_by="scheduler:consolidation",
                    _change_type="consolidation",
                    _change_reason=f"Archived: merged into {id_a}",
                )
                merged += 1
            else:
                await queries.mark_memories_consolidation_checked(id_a, id_b)

            checked += 1
        except Exception:
            logger.exception("consolidation failed for pair %s/%s", str(pair["id_a"])[:8], str(pair["id_b"])[:8])
        await _yield_to_live_requests()

    return {"merged": merged, "checked": checked, "ran_at": datetime.now().isoformat()}

async def memory_decay() -> dict:
    """Archive stale, low-value memories that are never accessed."""
    count = await queries.archive_stale_memories(settings.decay_batch_size)
    return {"archived": count, "ran_at": datetime.now().isoformat()}

async def chatgpt_quality_archive() -> dict:
    """Archive low-importance ChatGPT memories based on conversation age.

    Runs daily. Only touches memories older than 30 days so fresh imports
    have time to accumulate retrieval reinforcement before being judged.
    """
    count = await queries.archive_chatgpt_low_quality(limit=500)
    return {"archived": count, "ran_at": datetime.now().isoformat()}

MEMORY_QUALITY_SCHEMA = {
    "type": "object",
    "properties": {
        "specificity": {
            "type": "integer",
            "description": "1-5: Does this contain concrete details (commands, paths, versions, error messages)?",
        },
        "actionability": {
            "type": "integer",
            "description": "1-5: Can an AI agent use this to make a decision or take an action?",
        },
        "self_containment": {
            "type": "integer",
            "description": "1-5: Is this understandable without the original conversation context?",
        },
    },
    "required": ["specificity", "actionability", "self_containment"],
}

PERSONAL_SOURCES = {"manual", "affine_memos", "docx", "sticky_notes", "keep"}

# Packed variant — one LLM call scores several memories. The dominant cost
# per call is llama-swap queue wait (~90s under extraction contention), not
# generation, so packing 8 memories per call is a ~7x throughput win.
PACKED_QUALITY_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "idx": {
                        "type": "integer",
                        "description": "The [n] index of the entry being scored",
                    },
                    "specificity": {"type": "integer"},
                    "actionability": {"type": "integer"},
                    "self_containment": {"type": "integer"},
                },
                "required": ["idx", "specificity", "actionability", "self_containment"],
            },
        }
    },
    "required": ["scores"],
}

QUALITY_PACK_SIZE = 8

async def quality_scoring() -> dict:
    """LLM-assess quality of unscored memories on dimensions appropriate to source.

    Two rubrics:
      - Technical (chatgpt/github/crawl/session/agent_learning/synthesis):
        specificity / actionability / self_containment — what an AI coding
        agent needs.
      - Personal (manual/affine_memos/docx/sticky_notes/keep): clarity /
        completeness / connection_density — what makes a personal note
        valuable for reflection. The technical rubric used to score these
        as 1s because it asked for commands and file paths — wrong frame
        for a journaling note.

    Both rubrics return three 1-5 scores stored in the same columns; the
    averaged 0-1 score now means the right thing per source.
    """
    model = settings.scheduler_llm_model
    batch = await queries.get_unscored_memories(settings.quality_scoring_batch_size)
    if not batch:
        return {"scored": 0, "ran_at": datetime.now().isoformat()}

    PERSONAL_SYSTEM = (
        "You assess personal notes / journal entries / hand-written memos. "
        "Rate three dimensions 1-5. The output schema names are "
        "specificity / actionability / self_containment but for personal "
        "notes treat them as:\n"
        "- specificity → CLARITY: 1=fragmentary unintelligible, "
        "5=clear and well-formed thought\n"
        "- actionability → COMPLETENESS: 1=cut off mid-thought / single "
        "keyword, 5=fully developed idea\n"
        "- self_containment → CONNECTION_DENSITY: 1=isolated thought with "
        "no anchor, 5=rich in named people / projects / dates / ideas\n"
        "Personal notes are valuable EVEN IF they aren't technical. Only "
        "score 1-2 when content is genuinely fragmentary or unclear. Do NOT "
        "penalize for non-technical content.\n"
        "You will receive several entries labeled [1], [2], … — return one "
        "scores object per entry with its idx."
    )
    TECHNICAL_SYSTEM = (
        "You assess the quality of knowledge base entries for AI coding agents. "
        "Rate each dimension 1-5:\n"
        "- specificity: 1=vague/generic ('Python is useful'), 5=concrete details "
        "(commands, file paths, error messages, version numbers)\n"
        "- actionability: 1=trivia/opinion/personal, 5=an agent can directly use "
        "this to solve a problem or make a technical decision\n"
        "- self_containment: 1=needs original conversation context to understand, "
        "5=fully self-contained and clear\n"
        "Be strict. Generic programming tips are 1-2. Specific bug fixes with "
        "root cause are 4-5.\n"
        "You will receive several entries labeled [1], [2], … — return one "
        "scores object per entry with its idx."
    )

    # Group by rubric so one system prompt fits the whole pack
    personal = [m for m in batch if m.get("source_type") in PERSONAL_SOURCES]
    technical = [m for m in batch if m.get("source_type") not in PERSONAL_SOURCES]

    scored = 0
    for mems, system in ((technical, TECHNICAL_SYSTEM), (personal, PERSONAL_SYSTEM)):
        for i in range(0, len(mems), QUALITY_PACK_SIZE):
            pack = mems[i : i + QUALITY_PACK_SIZE]
            try:
                lines = []
                for n, mem in enumerate(pack, start=1):
                    content = (mem.get("summary") or mem["content"])[:500]
                    lines.append(
                        f"[{n}] Source: {mem.get('source_type', 'unknown')} | "
                        f"Category: {mem.get('category', 'uncategorized')}\n{content}"
                    )
                result = await ollama_chat(
                    system=system,
                    user="\n\n---\n\n".join(lines),
                    schema=PACKED_QUALITY_SCHEMA,
                    model=model,
                    timeout=600.0,
                    think=False,
                )

                by_idx = {}
                for s in result.get("scores", []):
                    idx = s.get("idx")
                    if isinstance(idx, int) and 1 <= idx <= len(pack):
                        by_idx[idx] = s

                for n, mem in enumerate(pack, start=1):
                    s = by_idx.get(n)
                    if not s:
                        continue  # stays unscored — retried next run
                    spec = max(1, min(5, s.get("specificity", 3)))
                    act = max(1, min(5, s.get("actionability", 3)))
                    self_c = max(1, min(5, s.get("self_containment", 3)))
                    await queries.update_quality_score(
                        mem["id"],
                        quality_score=(spec + act + self_c) / 15.0,
                        specificity=spec,
                        actionability=act,
                        self_containment=self_c,
                    )
                    scored += 1
            except Exception:
                logger.exception(
                    "quality_scoring pack failed (%d memories)", len(pack)
                )
            await _yield_to_live_requests()

    return {
        "scored": scored,
        "batch_size": len(batch),
        "ran_at": datetime.now().isoformat(),
    }

KEY_EXPANSION_SCHEMA = {
    "type": "object",
    "properties": {
        "keyphrases": {
            "type": "array",
            "items": {"type": "string"},
            "description": "3-5 alternative search keyphrases for this memory",
        }
    },
    "required": ["keyphrases"],
}

async def key_expansion() -> dict:
    """Generate alternative search keyphrases for memories without search_keys.

    LongMemEval fact-augmented key expansion: for each memory, generate 3-5
    alternative phrasings that someone might search to find it. Stored in
    search_keys and included in the FTS GIN index so memories are findable
    from more query angles — directly addresses the ~30% recall miss rate
    from single-query retrieval.
    """
    from nobrainr.extraction.llm import _in_night_window

    model = settings.scheduler_llm_model
    pool = await get_pool()
    batch_size = (
        settings.key_expansion_batch_size_night
        if _in_night_window()
        else settings.key_expansion_batch_size
    )

    async with pool.acquire() as conn:
        batch = await conn.fetch(
            """
            SELECT id, content, summary, category, source_type
            FROM memories
            WHERE search_keys IS NULL
              AND tier < 3
              AND LENGTH(content) >= 80
            ORDER BY importance DESC, created_at DESC
            LIMIT $1
            """,
            batch_size,
        )

    if not batch:
        return {"expanded": 0, "ran_at": datetime.now().isoformat()}

    expanded = 0
    for row in batch:
        try:
            text = row["summary"] or row["content"][:600]
            category = row["category"] or "general"
            source = row["source_type"] or "unknown"

            result = await ollama_chat(
                system=(
                    "You generate alternative search keyphrases for a knowledge base. "
                    "Given a memory, produce 3-5 short phrases (4-12 words each) that "
                    "someone might type to find this memory. Think about:\n"
                    "- The problem or symptom described\n"
                    "- The tools, files, or commands involved\n"
                    "- The solution or decision made\n"
                    "- Common synonyms for technical terms used\n"
                    "Phrases should be terse and search-like, not full sentences."
                ),
                user=f"Category: {category} | Source: {source}\n\n{text}",
                schema=KEY_EXPANSION_SCHEMA,
                model=model,
                timeout=60.0,
                think=False,
            )

            phrases = result.get("keyphrases", [])
            # Filter: keep only non-empty, reasonably short phrases
            clean = [p.strip() for p in phrases if isinstance(p, str) and 3 <= len(p.strip()) <= 120]
            if not clean:
                # Store empty string so we don't re-process
                clean_str = ""
            else:
                clean_str = " | ".join(clean[:5])

            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE memories SET search_keys = $1 WHERE id = $2",
                    clean_str, row["id"],
                )
            if clean:
                expanded += 1
        except Exception:
            logger.exception("key_expansion failed for memory %s", str(row["id"])[:8])
        await _yield_to_live_requests()

    return {
        "expanded": expanded,
        "batch_size": len(batch),
        "ran_at": datetime.now().isoformat(),
    }

# ---------------------------------------------------------------------------
# Non-LLM monitoring jobs (thin wrappers — logic lives in monitoring.py)
# ---------------------------------------------------------------------------


async def monitor_health() -> dict:
    """Check Docker container health and system resources, store anomalies."""
    from nobrainr.monitoring import monitor_health

    return await monitor_health()

async def send_email_digest() -> dict:
    """Send daily email digest of monitoring anomalies."""
    from nobrainr.monitoring import send_email_digest

    return await send_email_digest()

async def send_knowledge_digest() -> dict:
    """Send daily knowledge digest — insights, memory of the day, progress, bridges."""
    from nobrainr.monitoring import send_knowledge_digest

    return await send_knowledge_digest()

async def reranker_eval() -> dict:
    """Run offline reranker eval against historical feedback — regression gate.

    Replays known (query, useful_memory_id) pairs through search + rerank
    and measures recall@1/3/10 + MRR. Persists run to reranker_eval_runs
    so we can spot regressions when changing reranker model or candidates.
    """
    import json
    from nobrainr.db.pool import get_pool
    from nobrainr.db import queries
    from nobrainr.embeddings.ollama import embed_text

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT memory_id, query_text, result_rank, created_at
            FROM memory_outcomes
            WHERE was_useful = true
              AND query_text IS NOT NULL
              AND length(query_text) > 3
              AND (context IS NULL OR context NOT LIKE 'auto:%')
            ORDER BY created_at DESC
            LIMIT 200
            """
        )
    if not rows:
        return {"status": "no_data", "ran_at": datetime.now().isoformat()}

    rank_hits = {1: 0, 3: 0, 10: 0}
    not_found = 0
    rr_sum = 0.0
    evaluated = 0
    reranked = 0
    for r in rows:
        target = str(r["memory_id"])
        q = r["query_text"]
        try:
            emb = await embed_text(q)
            results = await queries.search_memories(
                embedding=emb, limit=20, threshold=0.2, text_query=q,
            )
            if settings.reranker_enabled and results:
                from nobrainr.services.reranker import rerank, was_reranked
                results = await rerank(q, results, limit=20)
                reranked += was_reranked(results)
        except Exception:
            continue
        rank = None
        for i, m in enumerate(results, start=1):
            if str(m.get("id")) == target:
                rank = i
                break
        if rank is None:
            not_found += 1
        else:
            rr_sum += 1.0 / rank
            for k in rank_hits:
                if rank <= k:
                    rank_hits[k] += 1
        evaluated += 1
        await _yield_to_live_requests()

    metrics = {
        "queries": evaluated,
        "reranked": reranked,  # the rest was measured in RRF order
        "recall@1": rank_hits[1] / evaluated if evaluated else 0,
        "recall@3": rank_hits[3] / evaluated if evaluated else 0,
        "recall@10": rank_hits[10] / evaluated if evaluated else 0,
        "mrr": rr_sum / evaluated if evaluated else 0,
        "not_found_count": not_found,
        "reranker_model": settings.reranker_model,
        "reranker_max_candidates": settings.reranker_max_candidates,
        "reranker_device": settings.reranker_device,
        "ran_at": datetime.now().isoformat(),
    }
    try:
        async with pool.acquire() as conn:
            # Own table (schema.py). This used to CREATE+INSERT into
            # extraction_eval_runs, which schema.py defines with different
            # columns (ran_at, candidate_model, ...) — the IF NOT EXISTS
            # never fired and every insert hit UndefinedColumnError on run_at.
            await conn.execute(
                "INSERT INTO reranker_eval_runs (metrics) VALUES ($1::jsonb)",
                json.dumps(metrics),
            )
    except Exception:
        logger.exception("Failed to persist reranker_eval run")
    return metrics

# ---------------------------------------------------------------------------
# System pulse — autonomous health transmissions (inspired by OpusDelta)
# ---------------------------------------------------------------------------

async def system_pulse() -> dict:
    """Generate a daily system health transmission.

    Collects memory system metrics (counts, growth, entity health, search quality)
    and stores a structured health report as a memory. Agents can discover these
    to understand system state without manual checks.
    """
    pool = await get_pool()

    # Gather stats
    stats = {}
    try:
        async with pool.acquire() as conn:
            stats["total_memories"] = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE category != '_archived'"
            )
            stats["total_entities"] = await conn.fetchval("SELECT count(*) FROM entities")
            stats["total_relations"] = await conn.fetchval("SELECT count(*) FROM entity_relations")
            stats["archived_memories"] = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE category = '_archived'"
            )

            # Growth in last 24h
            stats["new_memories_24h"] = await conn.fetchval(
                "SELECT count(*) FROM memories WHERE created_at > now() - interval '24 hours'"
            )
            stats["new_entities_24h"] = await conn.fetchval(
                "SELECT count(*) FROM entities WHERE created_at > now() - interval '24 hours'"
            )

            # Category distribution
            rows = await conn.fetch(
                "SELECT category, count(*) as cnt FROM memories "
                "WHERE category != '_archived' GROUP BY category ORDER BY cnt DESC LIMIT 10"
            )
            stats["top_categories"] = {r["category"]: r["cnt"] for r in rows}

            # Source machine distribution
            rows = await conn.fetch(
                "SELECT source_machine, count(*) as cnt FROM memories "
                "WHERE source_machine IS NOT NULL GROUP BY source_machine ORDER BY cnt DESC"
            )
            stats["machines"] = {r["source_machine"]: r["cnt"] for r in rows}

            # Search feedback quality
            feedback_row = await conn.fetchrow(
                "SELECT count(*) as total, "
                "count(*) FILTER (WHERE was_useful = true) as helpful, "
                "count(*) FILTER (WHERE was_useful = false) as unhelpful "
                "FROM memory_outcomes WHERE created_at > now() - interval '7 days'"
            )
            if feedback_row:
                total = feedback_row["total"]
                stats["feedback_7d"] = {
                    "total": total,
                    "helpful": feedback_row["helpful"],
                    "unhelpful": feedback_row["unhelpful"],
                    "hit_rate": round(feedback_row["helpful"] / max(1, total), 2),
                }

            # Entity graph density
            stats["avg_relations_per_entity"] = float(await conn.fetchval(
                "SELECT coalesce(avg(cnt), 0) FROM ("
                "  SELECT count(*) as cnt FROM entity_relations "
                "  GROUP BY source_entity_id"
                ") sub"
            ) or 0)

            # Embedding model distribution
            rows = await conn.fetch(
                "SELECT embedding_model, count(*) as cnt FROM memories "
                "GROUP BY embedding_model ORDER BY cnt DESC"
            )
            stats["embedding_models"] = {r["embedding_model"] or "unknown": r["cnt"] for r in rows}

    except Exception:
        logger.exception("system_pulse stats collection failed")
        return {"error": "stats collection failed", "ran_at": datetime.now().isoformat()}

    # Build human-readable report
    report_parts = [
        f"System Pulse — {datetime.now().strftime('%Y-%m-%d %H:%M UTC')}",
        f"Memories: {stats['total_memories']} active, {stats['archived_memories']} archived",
        f"Knowledge Graph: {stats['total_entities']} entities, {stats['total_relations']} relations",
        f"Growth (24h): +{stats['new_memories_24h']} memories, +{stats['new_entities_24h']} entities",
        f"Graph density: {stats['avg_relations_per_entity']:.1f} relations/entity",
    ]
    if stats.get("feedback_7d"):
        fb = stats["feedback_7d"]
        report_parts.append(
            f"Search quality (7d): {fb['hit_rate']:.0%} hit rate ({fb['helpful']}/{fb['total']} helpful)"
        )
    if stats.get("top_categories"):
        cats = ", ".join(f"{k}={v}" for k, v in list(stats["top_categories"].items())[:5])
        report_parts.append(f"Top categories: {cats}")
    if stats.get("machines"):
        machines = ", ".join(f"{k}={v}" for k, v in stats["machines"].items())
        report_parts.append(f"Machines: {machines}")

    report = "\n".join(report_parts)

    # Store as a memory
    from nobrainr.services.memory import store_memory_with_extraction

    await store_memory_with_extraction(
        content=report,
        summary=f"System pulse {datetime.now().strftime('%Y-%m-%d')}",
        tags=["system", "pulse", "health", "metrics"],
        category="infrastructure",
        source_type="system",
        source_machine=settings.source_machine or _hostname(),
        confidence=1.0,
        metadata=stats,
        skip_dedup=True,
    )

    return {
        "status": "transmitted",
        "total_memories": stats["total_memories"],
        "total_entities": stats["total_entities"],
        "new_24h": stats["new_memories_24h"],
        "ran_at": datetime.now().isoformat(),
    }

# ---------------------------------------------------------------------------
# Auto-optimize — autonomous self-improvement loop (inspired by autoresearch)
# ---------------------------------------------------------------------------

AUTO_OPTIMIZE_SCHEMA = {
    "type": "object",
    "properties": {
        "analysis": {
            "type": "string",
            "description": "Brief analysis of current search quality based on feedback signals",
        },
        "suggestion": {
            "type": "string",
            "description": "One concrete suggestion to improve search/retrieval quality",
        },
        "experiment_type": {
            "type": "string",
            "enum": ["threshold", "weights", "tags", "none"],
            "description": "Type of experiment to try, or 'none' if current config is good",
        },
    },
    "required": ["analysis", "suggestion", "experiment_type"],
}

async def auto_optimize() -> dict:
    """Analyze search quality feedback and suggest improvements.

    Inspired by karpathy/autoresearch — this is the experiment loop for search
    quality. Reads feedback signals, analyzes patterns, and stores improvement
    insights for the system to act on.
    """
    pool = await get_pool()

    # Gather recent feedback data
    try:
        async with pool.acquire() as conn:
            # Get recent feedback with context
            feedback_rows = await conn.fetch(
                "SELECT mo.memory_id, mo.was_useful, mo.context, mo.created_at, "
                "m.summary "
                "FROM memory_outcomes mo "
                "LEFT JOIN memories m ON m.id = mo.memory_id "
                "WHERE mo.created_at > now() - interval '7 days' "
                "ORDER BY mo.created_at DESC LIMIT 50"
            )

            total = len(feedback_rows)
            helpful = sum(1 for r in feedback_rows if r["was_useful"])
            unhelpful = total - helpful

            if total < 3:
                return {
                    "status": "insufficient_data",
                    "feedback_count": total,
                    "ran_at": datetime.now().isoformat(),
                }

            # Build context for LLM analysis
            feedback_summary = []
            for r in feedback_rows[:20]:
                status = "helpful" if r["was_useful"] else "NOT helpful"
                summary = r["summary"] or r["memory_id"][:8]
                context = f" — {r['context']}" if r["context"] else ""
                feedback_summary.append(f"  Memory: '{summary}' → {status}{context}")

            feedback_text = "\n".join(feedback_summary)

    except Exception:
        logger.exception("auto_optimize feedback collection failed")
        return {"error": "feedback collection failed", "ran_at": datetime.now().isoformat()}

    # Ask LLM to analyze patterns
    try:
        result = await ollama_chat(
            system=(
                "You are a search quality analyst. Analyze memory search feedback to "
                "identify patterns in what works and what doesn't. Focus on actionable "
                "improvements to search relevance, not cosmetic changes."
            ),
            user=(
                f"Search feedback summary (last 7 days):\n"
                f"Total: {total}, Helpful: {helpful} ({helpful/max(1,total):.0%}), "
                f"Unhelpful: {unhelpful}\n\n"
                f"Recent queries and results:\n{feedback_text}\n\n"
                f"Analyze the patterns and suggest one concrete improvement."
            ),
            schema=AUTO_OPTIMIZE_SCHEMA,
            model=settings.scheduler_llm_model,
            timeout=600.0,
            think=False,
        )

        analysis = result.get("analysis", "")
        suggestion = result.get("suggestion", "")
        exp_type = result.get("experiment_type", "none")

        # Store the insight as a memory
        if analysis and suggestion:
            from nobrainr.services.memory import store_memory_with_extraction

            await store_memory_with_extraction(
                content=f"Search Quality Analysis: {analysis}\n\nSuggestion: {suggestion}",
                summary=f"Auto-optimize: {suggestion[:80]}",
                tags=["system", "optimization", "search-quality", "auto-optimize"],
                category="insight",
                source_type="system",
                source_machine=settings.source_machine or _hostname(),
                confidence=0.7,
                metadata={
                    "feedback_total": total,
                    "feedback_helpful": helpful,
                    "hit_rate": round(helpful / max(1, total), 2),
                    "experiment_type": exp_type,
                },
                skip_dedup=False,  # Allow dedup to merge with previous insights
            )

        return {
            "status": "analyzed",
            "feedback_count": total,
            "hit_rate": round(helpful / max(1, total), 2),
            "experiment_type": exp_type,
            "suggestion": suggestion[:200],
            "ran_at": datetime.now().isoformat(),
        }

    except Exception:
        logger.exception("auto_optimize LLM analysis failed")
        return {"error": "analysis failed", "ran_at": datetime.now().isoformat()}

# ──────────────────────────────────────────────
# Lesson classifier — tier-2 LLM pass to catch subtle lessons
# that the tier-1 SQL backfill (keyword + category + commit-prefix)
# missed. Idempotent: only processes memories without the `lesson`
# tag. Conservative: only applies the tag when is_lesson=True AND
# confidence>=4. See nobrainr memories tagged `lesson` for examples.
# ──────────────────────────────────────────────

async def lesson_classifier() -> dict:
    """Classify untagged memories for the `lesson` tag via qwen.

    `lesson` is the orthogonal axis to `confidence` — marks memories
    documenting a mistake surfaced / fix applied / correction / incident.
    Tier-1 (SQL backfill 2026-04-11) already tagged 8196 memories with
    exact markers. This tier-2 pass picks up subtle cases in categories
    that CAN contain lessons but don't use obvious keywords.
    """
    from nobrainr.db.pool import get_pool

    model = settings.scheduler_llm_model
    batch_size = settings.lesson_classifier_batch_size

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, content, summary, category, tags, source_type
            FROM memories
            WHERE NOT ('lesson' = ANY(tags))
              AND category IN (
                  'patterns','architecture','tooling','agent_learning','insight'
              )
              AND tier < 3
              AND (extraction_status = 'done' OR extraction_status IS NULL)
            ORDER BY importance DESC NULLS LAST, created_at DESC
            LIMIT $1
            """,
            batch_size,
        )

    if not rows:
        return {
            "status": "idle",
            "classified": 0,
            "tagged": 0,
            "ran_at": datetime.now().isoformat(),
        }

    classified = 0
    tagged = 0
    for row in rows:
        memory_id = str(row["id"])
        try:
            content_preview = (row["content"] or "")[:1500]
            category = row["category"] or "unknown"
            existing_tags = list(row["tags"] or [])[:10]

            result = await ollama_chat(
                system=(
                    "You classify memories in an engineering knowledge base. "
                    "A 'lesson' documents a mistake surfaced, a fix applied, "
                    "a correction of prior understanding, an incident and its "
                    "resolution, or a learning from an experience that went "
                    "wrong. Session logs, neutral architecture references, "
                    "business plans, research notes, and pure documentation "
                    "are NOT lessons. Be strict — false positives are worse "
                    "than false negatives. Only return is_lesson=true when "
                    "the memory clearly fits one of the categories above."
                ),
                user=(
                    f"Category: {category}\n"
                    f"Existing tags: {', '.join(existing_tags) or '(none)'}\n\n"
                    f"Content:\n{content_preview}\n\n"
                    "Is this a lesson?"
                ),
                schema=LESSON_CLASSIFIER_SCHEMA,
                model=model,
                timeout=600.0,
                think=False,
            )
            classified += 1

            if result.get("is_lesson") and int(result.get("confidence", 0)) >= 4:
                new_tags = existing_tags + ["lesson"]
                await queries.update_memory(
                    memory_id,
                    tags=new_tags,
                    _changed_by="scheduler:lesson_classifier",
                    _change_type="lesson_tag_tier2",
                    _change_reason=result.get("reason", "")[:200],
                )
                tagged += 1
        except Exception:
            logger.exception(
                "lesson_classifier failed for memory %s", memory_id[:8]
            )
        await _yield_to_live_requests()

    return {
        "classified": classified,
        "tagged": tagged,
        "batch_size": batch_size,
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Contextual-prefix backfill (Anthropic Contextual Retrieval)
# ──────────────────────────────────────────────

async def contextual_prefix_backfill() -> dict:
    """Backfill contextual prefixes + re-embed chunks that predate the feature.

    Anthropic's Contextual Retrieval research shows a 35-49% failure reduction
    when each chunk's embedding is prefixed with a short "where does this chunk
    live in the document" sentence. ``services/memory.py`` generates these
    prefixes for new chunked writes but a backlog of ~1200 chunks exists from
    before the feature was enabled. This job works through that backlog in
    batches and auto-stops when nothing is left.

    Runs every 2h with batch_size=25. Safe to re-run; idempotent on prefixes
    (checks metadata ? 'contextual_prefix').
    """
    from nobrainr.db.pool import get_pool
    from nobrainr.embeddings.ollama import embed_text
    from nobrainr.services.memory import _generate_chunk_context

    pool = await get_pool()
    batch_size = 25

    async with pool.acquire() as conn:
        # Chunks missing a contextual prefix
        candidates = await conn.fetch(
            """
            SELECT id, content, tags, category, metadata, source_ref
            FROM memories
            WHERE metadata ? 'chunk_index'
              AND metadata ? 'document_id'
              AND NOT (metadata ? 'contextual_prefix')
              AND tier < 3
            ORDER BY created_at DESC
            LIMIT $1
            """,
            batch_size,
        )

    if not candidates:
        return {"status": "idle", "processed": 0, "ran_at": datetime.now().isoformat()}

    import json as _json

    processed = 0
    failed = 0
    for row in candidates:
        memory_id = row["id"]
        content = row["content"]
        # asyncpg returns JSONB as a string; the rest of the codebase uses
        # json.loads(d["metadata"]) in _row_to_dict. Do the same here.
        raw_meta = row["metadata"]
        if isinstance(raw_meta, str):
            try:
                meta = _json.loads(raw_meta) or {}
            except Exception:
                meta = {}
        elif isinstance(raw_meta, dict):
            meta = dict(raw_meta)
        else:
            meta = {}
        doc_title = meta.get("document_title") or row["source_ref"] or "Document"

        try:
            # Build a document summary from the first chunk of the same document
            async with pool.acquire() as conn:
                first_chunk = await conn.fetchval(
                    """
                    SELECT content
                    FROM memories
                    WHERE metadata->>'document_id' = $1
                    ORDER BY (metadata->>'chunk_index')::int ASC
                    LIMIT 1
                    """,
                    meta["document_id"],
                )
            doc_summary = f"{doc_title}. {(first_chunk or content)[:500]}"

            prefix = await _generate_chunk_context(doc_summary, content)
            if not prefix:
                failed += 1
                continue

            # Re-embed in context-enriched form (mirrors store_memory_with_extraction)
            tags = list(row["tags"] or [])
            category = row["category"]
            embed_parts = [prefix]
            if category:
                embed_parts.append(category)
            if tags:
                embed_parts.append(", ".join(tags))
            embed_input = ". ".join(embed_parts) + ". " + content
            new_embedding = await embed_text(embed_input)

            meta["contextual_prefix"] = prefix
            # Contextual BM25 (2026-04-19): also push the prefix into
            # the dedicated fts_context column so the FTS GIN index
            # sees it — the embedding was already enriched above.
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE memories SET fts_context = $1 WHERE id = $2::uuid",
                    prefix, str(memory_id),
                )
            await queries.update_memory(
                str(memory_id),
                embedding=new_embedding,
                metadata=meta,
                _changed_by="scheduler:contextual_prefix_backfill",
                _change_type="contextual_prefix_backfill",
                _change_reason="Backfilled Anthropic-style contextual prefix and re-embedded",
            )
            processed += 1
        except Exception:
            logger.exception("Contextual prefix backfill failed for memory %s", memory_id)
            failed += 1

        await _yield_to_live_requests()

    return {
        "status": "processed",
        "processed": processed,
        "failed": failed,
        "batch_size": batch_size,
        "ran_at": datetime.now().isoformat(),
    }

async def conversation_embedding_backfill() -> dict:
    """Backfill embeddings on conversations_raw for two-layer commonplace.

    Embeds the title + first 4000 chars of message content per conversation.
    That window is what a user typically remembers ("the thread where I
    asked about X"). Full-conversation re-embed isn't worth the cost — the
    distilled memories already cover deep retrieval.

    Runs every 1h with batch=10. CPU embed is ~7s each, so 10 takes ~70s.
    With 2362 total conversations, full backfill takes ~4h.
    """
    from nobrainr.db.pool import get_pool
    from nobrainr.embeddings.ollama import embed_text

    pool = await get_pool()
    batch_size = 10

    async with pool.acquire() as conn:
        candidates = await conn.fetch(
            """
            SELECT id, title, messages
            FROM conversations_raw
            WHERE embedding IS NULL
            ORDER BY imported_at DESC
            LIMIT $1
            """,
            batch_size,
        )

        if not candidates:
            return {"status": "idle", "embedded": 0, "ran_at": datetime.now().isoformat()}

    embedded = 0
    failed = 0
    for row in candidates:
        try:
            title = row["title"] or ""
            msgs = row["messages"] or []
            # Concat first 4000 chars of all message content
            text_parts = [title] if title else []
            running = 0
            for m in msgs:
                if running >= 4000:
                    break
                content = (m.get("content") if isinstance(m, dict) else None) or ""
                if isinstance(content, list):
                    content = " ".join(str(p) for p in content if isinstance(p, (str, int, float)))
                content = str(content)[:4000 - running]
                if content:
                    text_parts.append(content)
                    running += len(content)
            text = "\n".join(text_parts).strip()
            if not text:
                # Mark as embedded with empty vector to skip on next pass
                async with pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE conversations_raw SET embedded_at = now() WHERE id = $1",
                        row["id"],
                    )
                continue

            emb = await embed_text(text[:8000])
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE conversations_raw
                    SET embedding = $1::vector, embedded_at = now(), title_text = $2
                    WHERE id = $3
                    """,
                    emb, title[:500], row["id"],
                )
            embedded += 1
        except Exception:
            logger.exception("conversation_embedding_backfill failed for %s", row["id"])
            failed += 1
        await _yield_to_live_requests()

    return {
        "status": "processed",
        "embedded": embedded,
        "failed": failed,
        "batch_size": batch_size,
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Observational Memory · Reflector job (Mastra-style)
# ──────────────────────────────────────────────

OBSERVATION_MERGE_SCHEMA = {
    "type": "object",
    "properties": {
        "merged_observation": {
            "type": "string",
            "description": "Single dense paraphrase combining the unique facts from the inputs",
        },
        "should_merge": {
            "type": "boolean",
            "description": "Whether the inputs are near-duplicates worth merging",
        },
    },
    "required": ["should_merge", "merged_observation"],
}

async def observation_consolidate() -> dict:
    """Reflector: consolidate near-duplicate observations per thread.

    For each thread with 5+ fresh observations, asks the LLM to merge the
    last batch into a single denser observation, marks the originals as
    superseded. Keeps the observation log compact and prefix-cacheable.
    See docs/proposals/MASTRA_OM_PROPOSAL.md.
    """
    model = settings.scheduler_llm_model
    threads = await queries.get_threads_with_fresh_observations(min_count=5)
    if not threads:
        return {"status": "idle", "ran_at": datetime.now().isoformat()}

    consolidated_threads = 0
    superseded_total = 0
    for t in threads:
        thread_id = t["thread_id"]
        try:
            log = await queries.fetch_observation_log(thread_id, limit=20)
            if len(log) < 5:
                continue
            joined = "\n".join(f"- {o['body']}" for o in log[:10])
            result = await ollama_chat(
                system=(
                    "You are a knowledge consolidator. Given a list of "
                    "observations from a single conversation thread, write a "
                    "single dense paraphrase (≤120 tokens) that captures all "
                    "unique facts, preferences, and goals. Drop redundant or "
                    "trivial observations. Do not invent details."
                ),
                user=f"Observations to consolidate:\n{joined}",
                schema=OBSERVATION_MERGE_SCHEMA,
                model=model,
                timeout=180.0,
                think=False,
            )
            if result.get("should_merge") and result.get("merged_observation"):
                merged = result["merged_observation"]
                emb = await embed_text(merged)
                parent_id = await queries.store_observation(
                    thread_id, merged, embedding=emb,
                    metadata={"reflector": True, "merged_from": len(log[:10])},
                )
                n = await queries.supersede_observations(
                    parent_id, [o["id"] for o in log[:10]],
                )
                superseded_total += n
                consolidated_threads += 1
            await _yield_to_live_requests()
        except Exception:
            logger.exception("observation_consolidate failed for thread %s", thread_id[:8])

    return {
        "consolidated_threads": consolidated_threads,
        "superseded": superseded_total,
        "candidates": len(threads),
        "ran_at": datetime.now().isoformat(),
    }

# ──────────────────────────────────────────────
# Memory observability (2026-07-05)
# ──────────────────────────────────────────────
# The 2026 survey (arxiv 2603.07670 §7) imports database-engineering
# practice into agent memory: analyze written-but-never-read records and
# consistently-empty queries to find write-path waste and retrieval
# blind spots. This job computes both and prunes old search traces.
async def memory_observability() -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        never_read = await conn.fetch("""
            SELECT source_type, count(*) AS n
            FROM memories
            WHERE tier < 3 AND access_count = 0
              AND inserted_at < now() - interval '14 days'
            GROUP BY source_type ORDER BY n DESC LIMIT 10
        """)
        empty_queries = await conn.fetch("""
            SELECT query, count(*) AS n
            FROM search_traces
            WHERE result_count = 0
              AND created_at > now() - interval '7 days'
            GROUP BY query ORDER BY n DESC LIMIT 15
        """)
        thin = await conn.fetchrow("""
            SELECT count(*) FILTER (WHERE result_count = 0) AS empty,
                   count(*) FILTER (WHERE quality_tier NOT IN ('A','B')) AS degraded,
                   count(*) AS total,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY elapsed_ms) AS p95_ms
            FROM search_traces
            WHERE created_at > now() - interval '7 days'
        """)
        pruned = await conn.fetchval(
            """
            WITH del AS (
                DELETE FROM search_traces
                WHERE created_at < now() - make_interval(days => $1)
                RETURNING 1
            ) SELECT count(*) FROM del
            """,
            settings.search_trace_retention_days,
        )
        # Retrieval concentration (2026-08-14): the memory-reward-trap
        # metric (RoMeRL, arxiv 2608.02508) as plain SQL — share of all
        # served results held by the 20 most-served memories over 7 days.
        # A rising share means a few "rewarding" memories crowd out corpus
        # coverage (our trust flywheel is exactly the loop this traps).
        concentration = await conn.fetchrow("""
            WITH served AS (
                SELECT unnest(top_ids) AS mid
                FROM search_traces
                WHERE created_at > now() - interval '7 days'
                  AND top_ids IS NOT NULL
            ), counts AS (
                SELECT mid, count(*) AS n FROM served GROUP BY mid
            )
            SELECT
              (SELECT count(*) FROM served) AS served_total,
              (SELECT count(*) FROM counts) AS distinct_memories,
              round(COALESCE(
                (SELECT sum(n) FROM (SELECT n FROM counts ORDER BY n DESC LIMIT 20) t)::numeric
                / NULLIF((SELECT count(*) FROM served), 0), 0)::numeric, 4)
                AS top20_share_7d
        """)
        # ASI06 posture (C2, 2026-07-14): memory-poisoning early warning.
        # sanitized_injections = crawled pages caught trying to program a
        # future agent; low_trust_served = fraction of recent retrievals
        # whose top hit was below the trust floor (rising = corpus being
        # diluted by untrusted content). Both should stay near zero.
        asi06 = await conn.fetchrow("""
            SELECT
              (SELECT count(*) FROM memories
               WHERE tags @> ARRAY['sanitized-injection']
                 AND inserted_at > now() - interval '7 days') AS sanitized_injections_7d,
              (SELECT count(*) FROM memories
               WHERE tags @> ARRAY['sanitized-injection']) AS sanitized_injections_total,
              (SELECT round(avg((top_score < 0.5)::int)::numeric, 3)
               FROM search_traces
               WHERE created_at > now() - interval '7 days'
                 AND top_score IS NOT NULL) AS low_trust_top_rate_7d
        """)
    # HEART metrics pulse (M4, 2026-07-24): the one row that answers
    # "is the knowledge base getting more correct?" — card accuracy,
    # staleness flow (gate + sweeper vs inflow), search latency, the
    # abstention rate from the latest eval run, and the feedback split
    # (post-H2: sparse-true explicit signals only).
    async with pool.acquire() as conn:
        heart = await conn.fetchrow("""
            SELECT
              (SELECT round(avg(published_accuracy)::numeric, 3)
               FROM context_cards WHERE published_accuracy IS NOT NULL) AS card_accuracy_avg,
              (SELECT count(*) FROM context_cards
               WHERE published_accuracy < 0.7) AS cards_below_bar,
              (SELECT count(*) FROM memories
               WHERE superseded_by IS NOT NULL
                 AND updated_at > now() - interval '7 days') AS superseded_7d,
              (SELECT count(*) FROM memories
               WHERE created_at > now() - interval '7 days') AS new_7d,
              (SELECT count(*) FROM memories
               WHERE superseded_by IS NOT NULL
                 AND metadata->>'superseded_reason' LIKE 'write-time contradiction gate%'
                 AND updated_at > now() - interval '7 days') AS gate_supersedes_7d,
              (SELECT round(percentile_cont(0.95) WITHIN GROUP (ORDER BY elapsed_ms)::numeric)
               FROM search_traces
               WHERE created_at > now() - interval '7 days') AS search_p95_ms_7d,
              (SELECT config->>'abstention_rate' FROM eval_runs
               ORDER BY ran_at DESC LIMIT 1) AS latest_abstention_rate,
              (SELECT count(*) FILTER (WHERE was_useful)
               FROM memory_outcomes
               WHERE created_at > now() - interval '7 days'
                 AND context NOT LIKE 'auto:%') AS explicit_useful_7d
        """)
    return {
        "never_read_by_source": {r["source_type"]: r["n"] for r in never_read},
        "empty_queries_7d": [dict(r) for r in empty_queries],
        "search_7d": dict(thin) if thin else {},
        "traces_pruned": int(pruned or 0),
        "concentration": dict(concentration) if concentration else {},
        "asi06": dict(asi06) if asi06 else {},
        "heart_metrics": dict(heart) if heart else {},
        "ran_at": datetime.now().isoformat(),
    }


async def memory_embedding_backfill() -> dict:
    """Embed memories stored without a vector (fast-lane writes, 12.12.2026).

    msg_send stores an agent message even when the embedder misses its budget
    (services.memory.store_memory_with_extraction(embed_budget_s=...)). This job
    embeds those rows later from the same input the write would have used
    (fts_context holds the situating prefix). Nothing is dropped: a failed row
    keeps embedding NULL, metadata.embed_attempts counts the tries, and the
    result reports how many are still pending. Not an "llm" job: embedding is
    not chat, so the LLM pause does not hold it back.
    """
    from nobrainr.services.memory import build_embed_input

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, content, fts_context, category, tags
            FROM memories
            WHERE embedding IS NULL
              AND extraction_status IS DISTINCT FROM 'record-only'
            -- rows that keep failing go last, so they never starve fresh messages
            ORDER BY COALESCE((metadata->>'embed_attempts')::int, 0) >= 5, created_at
            LIMIT $1
            """,
            settings.memory_embedding_backfill_batch,
        )

    embedded = failed = 0
    for row in rows:
        text = build_embed_input(
            row["content"], prefix=row["fts_context"], category=row["category"], tags=list(row["tags"] or []),
        )
        try:
            vec = await embed_text(text)
        except Exception as exc:
            failed += 1
            logger.warning("memory_embedding_backfill: %s failed: %s", row["id"], exc)
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE memories
                    SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{embed_attempts}',
                        to_jsonb(COALESCE((metadata->>'embed_attempts')::int, 0) + 1))
                    WHERE id = $1
                    """,
                    row["id"],
                )
            continue
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE memories SET embedding = $2, embedding_model = $3 WHERE id = $1 AND embedding IS NULL",
                row["id"],
                np.array(vec, dtype=np.float32),
                settings.embedding_model,
            )
        embedded += 1

    async with pool.acquire() as conn:
        pending = await conn.fetchval("SELECT count(*) FROM memories WHERE embedding IS NULL"
            " AND extraction_status IS DISTINCT FROM 'record-only'")
    if pending:
        logger.info("memory_embedding_backfill: embedded=%d failed=%d pending=%d", embedded, failed, pending)
    return {
        "status": "ok" if rows else "idle",
        "embedded": embedded,
        "failed": failed,
        "pending": int(pending or 0),
        "ran_at": datetime.now().isoformat(),
    }
