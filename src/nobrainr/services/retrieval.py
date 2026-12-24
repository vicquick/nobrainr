"""Deep retrieval service: session briefing, hybrid search pipeline, multi-hop
deep recall, library search, agentic evidence gathering, and answer synthesis.

Transport-free: called by ``nobrainr.mcp.server`` (MCP tools),
``nobrainr.services.eval_retrieval`` (golden-set eval), and any future HTTP or
CLI surface without importing FastMCP or Starlette.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from calendar import monthrange
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from nobrainr.config import settings
from nobrainr.db import pool as db_pool
from nobrainr.db import queries
from nobrainr.embeddings import ollama as ollama_embed
from nobrainr.services.result_shape import spread_sources

logger = logging.getLogger("nobrainr")


# ──────────────────────────────────────────────
# Pure query analysis & parsing helpers
# ──────────────────────────────────────────────

def parse_iso_datetime(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 date or datetime string; return None on empty/invalid input."""
    if not raw:
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except (ValueError, AttributeError):
        return None


def auto_route_query(query: str) -> dict[str, bool]:
    """Heuristic query router for ``memory_search`` ``auto_route`` mode (<1ms, no LLM).

    Rules (first match wins):
      1. Long or multi-clause query (>= 24 words OR >= 3 commas OR >= 3 " and "):
         hybrid RRF + decompose
      2. Why/how/when question with >= 8 words:
         hybrid RRF + HyDE
      3. Short query (<= 3 words):
         pure vector + expand
      4. Default: hybrid RRF
    """
    q = (query or "").strip().lower()
    if not q:
        return {"hybrid": True}

    words = q.split()
    word_count = len(words)

    if word_count >= 24 or q.count(",") >= 3 or q.count(" and ") >= 3:
        return {"hybrid": True, "decompose": True}

    question_prefixes = (
        "why ",
        "how ",
        "what if ",
        "when did ",
        "when do ",
        "when was ",
    )
    if any(q.startswith(p) for p in question_prefixes) and word_count >= 8:
        return {"hybrid": True, "hyde": True}

    if word_count <= 3:
        return {"hybrid": False, "expand": True}

    return {"hybrid": True}


_auto_route_query = auto_route_query


def extract_temporal_bounds(query: str) -> tuple[str | None, str | None]:
    """Extract ISO-8601 ``(date_from, date_to)`` from natural-language temporal phrases."""
    q = (query or "").lower()
    today = date.today()

    m = re.search(r"\b(?:last|past)\s+(\d+)\s+(day|week|month|year)s?\b", q)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {
            "day": timedelta(days=n),
            "week": timedelta(weeks=n),
            "month": timedelta(days=n * 30),
            "year": timedelta(days=n * 365),
        }[unit]
        return (today - delta).isoformat(), None

    if "yesterday" in q:
        y = today - timedelta(days=1)
        return y.isoformat(), y.isoformat()

    if re.search(r"\btoday\b", q):
        return today.isoformat(), today.isoformat()

    if re.search(r"\bthis\s+week\b", q):
        monday = today - timedelta(days=today.weekday())
        return monday.isoformat(), None

    if re.search(r"\bthis\s+month\b", q):
        return today.replace(day=1).isoformat(), None

    if re.search(r"\bthis\s+year\b", q):
        return today.replace(month=1, day=1).isoformat(), None

    months = {
        "january": 1,
        "february": 2,
        "march": 3,
        "april": 4,
        "may": 5,
        "june": 6,
        "july": 7,
        "august": 8,
        "september": 9,
        "october": 10,
        "november": 11,
        "december": 12,
    }
    m = re.search(r"\bin\s+(" + "|".join(months) + r")(?:\s+(\d{4}))?\b", q)
    if m:
        mon = months[m.group(1)]
        year = int(m.group(2)) if m.group(2) else today.year
        last_day = monthrange(year, mon)[1]
        return date(year, mon, 1).isoformat(), date(year, mon, last_day).isoformat()

    m = re.search(r"\bsince\s+(\d{4}-\d{2}-\d{2})\b", q)
    if m:
        return m.group(1), None

    return None, None


_extract_temporal_bounds = extract_temporal_bounds


# ──────────────────────────────────────────────
# Session brief (context cards)
# ──────────────────────────────────────────────

def _card(row) -> dict:
    return {
        "title": row["title"],
        "brief": row["body"],
        "subject": row["subject_key"],
        "trust_score": row["trust_score"],
        "built_at": str(row["built_at"]),
        "published_accuracy": row["published_accuracy"],
    }


async def _project_page(pool, project_id: str) -> dict | None:
    """The page card_builder keeps for a project, unless the fact check failed it."""
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT c.title, c.body, c.subject_key, c.trust_score, c.built_at, c.published_accuracy
            FROM context_cards c
            JOIN projects p ON p.canonical = c.subject_key
            WHERE c.subject_type = 'project' AND p.id = $1::uuid
              AND (c.published_accuracy IS NULL OR c.published_accuracy >= 0.5)
            """,
            project_id,
        )
    return _card(row) if row else None


async def get_session_brief(task: str | None = None, limit: int = 5, project: str | None = None) -> dict:
    """Return pre-thought, trust-filtered context cards for a task (or newest cards).

    project (2026-12-12): drop cards whose subject is another project's name or
    role (e.g. "qgis" for a bimavo session); cards about no project stay."""
    limit = max(1, min(limit, 12))
    task = (task or "").strip()
    pool = await db_pool.get_pool()
    try:
        async with pool.acquire() as conn:
            if not task:
                rows = await conn.fetch(
                    """
                    SELECT title, body, subject_type, subject_key, trust_score, built_at,
                           published_accuracy, 1.0 AS score
                    FROM context_cards
                    ORDER BY built_at DESC NULLS LAST
                    LIMIT $1
                    """,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT title, body, subject_type, subject_key, trust_score, built_at,
                           published_accuracy,
                           GREATEST(
                             similarity(lower(subject_key), lower($1)),
                             similarity(lower(title), lower($1)),
                             ts_rank(to_tsvector('simple', body),
                                     plainto_tsquery('simple', $1)) * 4
                           ) AS score
                    FROM context_cards
                    ORDER BY score DESC
                    LIMIT $2
                    """,
                    task,
                    limit,
                )
    except Exception:
        logger.exception("session_brief query failed")
        return {"cards": [], "count": 0, "error": "brief lookup failed"}

    cards = [_card(r) for r in rows if (r["score"] or 0) > 0.05]
    if project:
        from nobrainr.services.projects import filter_ids, load_registry, resolve

        keep = await filter_ids(project)
        if keep:
            reg = await load_registry()

            def _foreign(subject: str | None) -> bool:
                hit = resolve(reg, project=subject) if subject else None
                return bool(hit) and hit.id not in keep

            cards = [c for c in cards if not _foreign(c["subject"])]
            page = await _project_page(pool, keep[0])  # the project itself, then its predecessors
            if page:
                cards = [page, *(c for c in cards if c["subject"] != page["subject"])][:limit]
    out: dict = {"cards": cards, "count": len(cards)}
    if not task:
        out["hinweis"] = "ohne task: neueste Karten — mit task kommen die passenden"
    return out


# ──────────────────────────────────────────────
# Feedback & trace persistence
# ──────────────────────────────────────────────

async def log_auto_negative_outcomes(
    results: list[dict],
    trace_id: str,
    query: str,
) -> None:
    """Write synthetic ``was_useful=false`` rows when retrieval looks weak. Never raises."""
    try:
        negatives: list[tuple[str, int, str]] = []
        low_recall = len(results) < settings.auto_negative_low_recall_threshold
        if low_recall:
            for r in results:
                negatives.append((r["id"], r.get("search_rank") or 1, "low_recall"))

        top = results[0]
        top_rerank = top.get("rerank_score")
        if (
            top_rerank is not None
            and top_rerank < settings.auto_negative_low_rerank_threshold
        ):
            negatives.append((top["id"], 1, "low_rerank"))

        if not negatives:
            return

        merged: dict[tuple[str, int], list[str]] = {}
        for mid, rank, ctx in negatives:
            merged.setdefault((mid, rank), []).append(ctx)

        for (mid, rank), reasons in merged.items():
            context_str = settings.auto_negative_context_prefix + ",".join(reasons)
            await queries.store_memory_outcome(
                mid,
                False,
                context=context_str,
                agent_id="auto-negative",
                query_trace_id=trace_id,
                query_text=query,
                result_rank=rank,
            )
    except Exception:
        logger.exception("auto-negative outcome logging failed")


_log_auto_negative_outcomes = log_auto_negative_outcomes


async def persist_search_trace(
    *,
    trace_id: str,
    query: str,
    results: list[dict],
    quality_tier: str,
    elapsed_ms: int,
    strategy: dict,
) -> None:
    """Best-effort INSERT of one search trace row. Never raises."""
    try:
        pool = await db_pool.get_pool()
        top = [r["id"] for r in results[:10]]
        top_score = (
            float(results[0].get("relevance") or results[0].get("similarity") or 0.0)
            if results
            else None
        )
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO search_traces
                    (trace_id, query, result_count, top_ids, top_score,
                     quality_tier, elapsed_ms, strategy)
                VALUES ($1, $2, $3, $4::uuid[], $5, $6, $7, $8::jsonb)
                ON CONFLICT (trace_id) DO NOTHING
                """,
                UUID(trace_id),
                query[:1000],
                len(results),
                [UUID(str(t)) for t in top],
                top_score,
                quality_tier,
                elapsed_ms,
                json.dumps(strategy),
            )
    except Exception:
        logger.debug("search trace persist failed", exc_info=True)


_persist_search_trace = persist_search_trace


# ──────────────────────────────────────────────
# Primary hybrid search pipeline
# ──────────────────────────────────────────────

async def knowledge_hits(
    query: str,
    *,
    limit: int,
    embedding: list[float] | None = None,
    threshold: float = 0.25,
    trust_floor: float | None = None,
    tags: list[str] | None = None,
    category: str | None = None,
) -> list[dict]:
    """Hits that may go into a prompt: the one fast way to them, without any LLM.

    Agent messages stay out unless ``category`` or ``tags`` ask for them, rows
    below ``trust_floor`` are dropped (unscored rows pass), and sources are spread
    if ``search_max_per_source`` says so. Returns up to ``3 * limit`` rows
    in hybrid order, so the caller can rerank or simply cut. For the full pipeline
    use search_memories_pipeline().
    """
    if embedding is None:
        embedding = await ollama_embed.embed_text(query)
    hits = await queries.search_memories(
        embedding=embedding,
        limit=limit * 3,
        threshold=threshold,
        text_query=query,
        tags=tags,
        category=category,
        include_cold=queries.asks_for_messages(category, tags),
        exclude_categories=queries.default_exclude_categories(category, tags),
    )
    if trust_floor is not None:
        hits = [h for h in hits if h.get("trust_score") is None or h["trust_score"] >= trust_floor]
    return spread_sources(hits, settings.search_max_per_source)


async def search_memories_pipeline(
    query: str,
    *,
    limit: int = settings.default_search_limit,
    threshold: float = settings.default_similarity_threshold,
    tags: list[str] | None = None,
    category: str | None = None,
    source_type: str | None = None,
    source_machine: str | None = None,
    hybrid: bool = True,
    expand: bool = False,
    include_cold: bool = False,
    hyde: bool = False,
    decompose: bool = False,
    date_from: str | None = None,
    date_to: str | None = None,
    auto_route: bool = True,
    include_related: bool = False,
    trust_floor: float | None = None,
    include_agent_comm: bool = False,
    project: str | None = None,
) -> list[dict]:
    """Full hybrid retrieval pipeline: route -> temporal parse -> embed/expand/HyDE ->
    parallel search -> RRF fuse -> budget-gated cross-encoder rerank -> chunk context
    -> trace/negative-outcome logging -> optional related-memory & trust-floor post-filters."""
    from nobrainr.services.projects import filter_ids

    # project (2026-12-12): name/alias/role/path of the session's project; keeps
    # other projects out (unassigned rows and predecessors stay). None = all.
    _project_ids = await filter_ids(project)
    _exclude_categories = (
        None
        if include_agent_comm
        else queries.default_exclude_categories(category, tags)
    )
    if queries.asks_for_messages(category, tags):
        include_cold = True

    limit = max(1, min(limit, 100))
    threshold = max(0.0, min(threshold, 1.0))

    _t0 = monotonic()
    _budget_s = settings.search_hard_timeout_s
    quality_tier = "A"

    def _elapsed() -> float:
        return monotonic() - _t0

    def _over(frac: float) -> bool:
        return _elapsed() > _budget_s * frac

    _caller_chose_strategy = expand or hyde or decompose or not hybrid
    if auto_route and not _caller_chose_strategy:
        routing = auto_route_query(query)
        hybrid = routing.get("hybrid", True)
        expand = routing.get("expand", False)
        hyde = routing.get("hyde", False)
        decompose = routing.get("decompose", False)

    if not date_from and not date_to:
        auto_from, auto_to = extract_temporal_bounds(query)
        if auto_from:
            date_from = auto_from
        if auto_to:
            date_to = auto_to

    parsed_from = parse_iso_datetime(date_from)
    parsed_to = parse_iso_datetime(date_to)

    all_queries = [query]
    if expand:
        from nobrainr.services.query_expansion import expand_query

        variants = await expand_query(query)
        all_queries.extend(variants)

    if decompose:
        from nobrainr.services.search_enhancements import decompose_query

        try:
            sub_queries = await decompose_query(query)
            all_queries.extend(sub_queries)
        except Exception:
            pass

    embeddings = await ollama_embed.embed_batch(all_queries)

    if hyde:
        from nobrainr.services.search_enhancements import generate_hyde_document

        try:
            hyde_doc = await generate_hyde_document(query)
            if hyde_doc:
                hyde_embeddings = await ollama_embed.embed_batch([hyde_doc])
                embeddings.extend(hyde_embeddings)
                all_queries.append(hyde_doc)
        except Exception:
            pass

    if settings.reranker_enabled or len(all_queries) > 1:
        fetch_limit = min(max(limit * 15, 60), 200)
    else:
        fetch_limit = max(limit * 5, 30)

    search_coros = [
        queries.search_memories(
            embedding=emb,
            limit=fetch_limit,
            threshold=threshold,
            tags=tags,
            category=category,
            source_type=source_type,
            source_machine=source_machine,
            text_query=q if hybrid else None,
            include_cold=include_cold,
            date_from=parsed_from,
            date_to=parsed_to,
            exclude_categories=_exclude_categories,
            project_ids=_project_ids,
        )
        for q, emb in zip(all_queries, embeddings)
    ]
    all_results = await asyncio.gather(*search_coros)

    if len(all_results) > 1:
        rrf_k = 60
        rrf_scores: dict[str, float] = {}
        rows_by_id: dict[str, dict] = {}
        for result_set in all_results:
            for rank, row in enumerate(result_set, start=1):
                rid = row["id"]
                rrf_scores[rid] = rrf_scores.get(rid, 0.0) + 1.0 / (rrf_k + rank)
                if rid not in rows_by_id:
                    rows_by_id[rid] = row
        sorted_ids = sorted(rrf_scores, key=rrf_scores.get, reverse=True)
        results = []
        for rid in sorted_ids:
            row = rows_by_id[rid]
            row["rrf_score"] = rrf_scores[rid]
            results.append(row)
    else:
        results = all_results[0]

    # Before reranking: only the first few candidates get scored.
    results = spread_sources(results, settings.search_max_per_source)

    _rerank_skip_dominant = False
    if (
        settings.rerank_skip_when_dominant
        and len(results) >= 2
        and results[0].get("rrf_score") is not None
        and results[1].get("rrf_score") is not None
    ):
        r0 = float(results[0]["rrf_score"])
        r1 = float(results[1]["rrf_score"]) or 1e-9
        if r0 / r1 >= settings.rerank_skip_dominance_ratio:
            _rerank_skip_dominant = True

    if (
        settings.reranker_enabled
        and len(results) > 1
        and not _over(settings.search_rerank_budget_frac)
        and not _rerank_skip_dominant
    ):
        remaining = max(0.5, _budget_s - _elapsed())
        try:
            from nobrainr.services.reranker import rerank, was_reranked

            results = await asyncio.wait_for(
                rerank(query, results, limit=limit, budget_s=remaining),
                timeout=remaining,
            )
            if not was_reranked(results):
                quality_tier = "C"
        except asyncio.TimeoutError:
            logger.warning(
                "Reranker exceeded remaining budget %.1fs — tier C fallback",
                remaining,
            )
            results = results[:limit]
            quality_tier = "C"
        except Exception:
            logger.exception("Reranker failed, using original ranking")
            results = results[:limit]
            quality_tier = "C"
    else:
        if settings.reranker_enabled and len(results) > 1:
            quality_tier = "C"
        results = results[:limit]

    if settings.chunk_context_window > 0 and not _over(0.9):
        results = await queries.expand_chunk_context(
            results, window=settings.chunk_context_window
        )

    if settings.interest_tracking_enabled and query and len(query) > 5:
        try:
            await queries.record_interest_signal(
                topic=query[:200],
                signal_type="search",
                strength=1.0,
                source_machine=source_machine,
            )
        except Exception:
            pass

    trace_id = str(uuid4())
    for rank, row in enumerate(results, start=1):
        row["search_trace_id"] = trace_id
        row["search_rank"] = rank
        row["search_query"] = query

    if settings.auto_negative_outcomes_enabled and results:
        asyncio.create_task(log_auto_negative_outcomes(results, trace_id, query))

    if include_related and results and _over(0.9):
        quality_tier = "B"
        include_related = False
    if include_related and results:
        try:
            related_map = await queries.get_related_memories_batch(
                [r["id"] for r in results],
                limit_per_memory=3,
                project_ids=_project_ids,
            )
            for row in results:
                row["related_memories"] = related_map.get(row["id"], [])
        except Exception:
            logger.exception(
                "Related-memories expansion failed, returning results without it"
            )
            for row in results:
                row["related_memories"] = []

    if trust_floor is not None:
        results = [
            r
            for r in results
            if (r.get("trust_score") is None or r["trust_score"] >= trust_floor)
        ]

    elapsed_ms = int(_elapsed() * 1000)
    for row in results:
        row["quality_tier"] = quality_tier
        row["search_elapsed_ms"] = elapsed_ms

    try:
        from nobrainr.services.metrics import record_search_latency

        record_search_latency(elapsed_ms)
    except Exception:
        pass

    asyncio.create_task(
        persist_search_trace(
            trace_id=trace_id,
            query=query,
            results=results,
            quality_tier=quality_tier,
            elapsed_ms=elapsed_ms,
            strategy={
                "hybrid": hybrid,
                "expand": expand,
                "hyde": hyde,
                "decompose": decompose,
                "auto_route": auto_route,
                "limit": limit,
            },
        )
    )

    return results


# ──────────────────────────────────────────────
# Multi-hop deep recall
# ──────────────────────────────────────────────

_DEEP_RECALL_SCHEMA = {
    "type": "object",
    "properties": {
        "complete": {
            "type": "boolean",
            "description": "True if the retrieved notes fully answer the question.",
        },
        "followup_query": {
            "type": "string",
            "description": (
                "If not complete: ONE different search query targeting the "
                "missing piece. Name the concrete entity/system/aspect the "
                "notes point to but don't cover. Empty string if complete."
            ),
        },
        "reason": {"type": "string"},
    },
    "required": ["complete", "followup_query"],
}


async def deep_recall_pipeline(
    query: str,
    *,
    limit: int = 10,
    max_hops: int | None = None,
    min_hops: int = 1,
    search_fn: Callable[..., Awaitable[list[dict]]] | None = None,
) -> dict:
    """Bounded multi-hop search -> LLM bridge refinement -> global cross-encoder rerank."""
    from nobrainr.extraction.llm import side_chat
    from nobrainr.services.reranker import interleave, rerank as _rerank

    hops = max_hops or settings.deep_recall_max_hops
    per_hop = settings.deep_recall_per_hop_limit
    fn = search_fn or search_memories_pipeline

    seen: dict[str, dict] = {}
    hop_queries: list[str] = [query]
    rounds: list[list[dict]] = []
    complete = False

    for hop in range(max(1, hops)):
        try:
            res = await fn(query=hop_queries[-1], limit=per_hop, auto_route=False)
        except Exception:
            logger.exception("deep_recall hop %d search failed", hop)
            break
        rounds.append([])
        for r in res:
            rid = str(r["id"])
            if rid not in seen:
                r["recall_hop"] = hop
                seen[rid] = r
                rounds[-1].append(r)

        if hop >= hops - 1 or not seen:
            break

        notes = "\n".join(
            f"[{i}] {(r.get('summary') or r.get('content') or '')[:280]}"
            for i, r in enumerate(list(seen.values())[:12])
        )
        _force = hop + 1 < min_hops
        try:
            verdict = await side_chat(
                system=(
                    "You check whether retrieved memory notes fully answer a "
                    "question. If something is missing, emit ONE follow-up "
                    "search query for exactly the missing piece: for "
                    "multi-part questions, the uncovered part (its own "
                    "keywords, not the whole question); for bridge "
                    "questions, the entity/system the notes point to but "
                    "don't explain — use concrete names from the notes. "
                    "Never repeat the original query."
                    + (
                        " The caller requires another search round: treat the "
                        "notes as incomplete and always emit a follow-up query."
                        if _force
                        else ""
                    )
                ),
                user=f"Question: {query}\n\nRetrieved notes:\n{notes}",
                schema=_DEEP_RECALL_SCHEMA,
                temperature=0.2,
                model=settings.deep_recall_followup_model,
                timeout=settings.deep_recall_followup_timeout_s,
            )
        except Exception:
            break
        if verdict.get("complete") and not _force:
            complete = True
            break
        follow = (verdict.get("followup_query") or "").strip()
        if not follow or follow.lower() == query.lower():
            break
        hop_queries.append(follow)

    union = interleave(rounds)
    if len(union) > limit:
        try:
            union = await asyncio.wait_for(
                _rerank(query, union, limit=limit),
                timeout=settings.search_hard_timeout_s,
            )
        except Exception:
            union = union[:limit]

    return {
        "memories": union[:limit],
        "hop_queries": hop_queries,
        "complete": complete,
    }


# ──────────────────────────────────────────────
# Document library search
# ──────────────────────────────────────────────

LIBRARY_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "citations": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["answer", "citations"],
}

_LIBRARY_ANSWER_SYSTEM = (
    "Answer the question ONLY from the numbered document excerpts. Cite "
    "every claim with the excerpt numbers you used (citations array). If "
    "the excerpts don't contain the answer, say so plainly — never fill "
    "gaps from general knowledge; these are the user's own documents and "
    "fidelity beats fluency."
)


async def library_search_pipeline(
    query: str,
    *,
    document: str | None = None,
    limit: int = 8,
    synthesize: bool = False,
    embed_fn: Callable[[str], Awaitable[list[float]]] | None = None,
) -> dict:
    """Search the personal document library with optional cited synthesis."""
    from nobrainr.extraction.llm import ollama_chat
    from nobrainr.services.reranker import rerank as _rerank

    limit = max(1, min(limit, 20))
    _embed = embed_fn or ollama_embed.embed_text
    emb = await _embed(query)
    hits = await queries.search_memories(
        embedding=emb,
        limit=limit * 4,
        threshold=0.2,
        text_query=query,
        source_type=list(settings.library_source_types),
    )

    def _fp(h: dict):
        m = h.get("metadata")
        if isinstance(m, str):
            try:
                m = json.loads(m)
            except Exception:
                m = {}
        return (m or {}).get("file_path") or h.get("source_ref")

    scoped = [
        h
        for h in hits
        if h.get("source_type") in settings.library_source_types
        and (not document or _fp(h) == document)
    ]
    try:
        scoped = await _rerank(query, scoped, limit=limit)
    except Exception:
        pass
    scoped = scoped[:limit]

    out: dict = {
        "hits": [
            {
                "id": str(h["id"]),
                "document": _fp(h),
                "content": (h.get("content") or "")[:1200],
                "summary": h.get("summary"),
            }
            for h in scoped
        ],
        "documents": sorted({_fp(h) for h in scoped if _fp(h)}),
    }

    if synthesize and scoped:
        excerpts = "\n\n".join(
            f"[{i}] ({_fp(h)}):\n{(h.get('content') or '')[:900]}"
            for i, h in enumerate(scoped)
        )
        try:
            resp = await ollama_chat(
                system=_LIBRARY_ANSWER_SYSTEM,
                user=f"Question: {query}\n\nExcerpts:\n{excerpts}",
                schema=LIBRARY_ANSWER_SCHEMA,
                temperature=0.2,
                caller_kind="live",
                think=False,
            )
            out["answer"] = (resp or {}).get("answer", "")
            out["citations"] = [
                i
                for i in (resp or {}).get("citations", [])
                if isinstance(i, int) and 0 <= i < len(scoped)
            ]
        except Exception:
            out["answer_error"] = "synthesis unavailable (GPU busy) — use hits"
    return out


# ──────────────────────────────────────────────
# Agentic evidence gathering
# ──────────────────────────────────────────────

_ALLOWED_SQL = re.compile(r"^\s*select\b", re.IGNORECASE)
_FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|grant|truncate|copy|vacuum|call|do)\b|;",
    re.IGNORECASE,
)


def guard_readonly_sql(sql: str, row_cap: int) -> str | None:
    """Read-only SQL guard: single SELECT, no DML/DDL keywords, no statement chaining."""
    s = (sql or "").strip()
    if not s or not _ALLOWED_SQL.match(s) or _FORBIDDEN_SQL.search(s):
        return None
    return f"SELECT * FROM ({s}) _eg LIMIT {int(row_cap)}"


_guard_sql = guard_readonly_sql

EVIDENCE_STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["search", "sql", "read", "done"]},
        "query": {"type": "string"},
        "sql": {"type": "string"},
        "ids": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
    },
    "required": ["action"],
}

_EVIDENCE_SYSTEM = (
    "You gather evidence from a PostgreSQL memory database to answer a "
    "question. Each turn pick ONE action:\n"
    "- search: semantic+keyword search (query = short phrase)\n"
    "- sql: ONE read-only SELECT. Tables: memories(id, summary, content, "
    "created_at, updated_at, claim_kind, trust_score, source_type, tags), "
    "context_cards(subject_key, title, body, published_accuracy), "
    "entities(id, canonical_name), entity_memories(entity_id, memory_id). "
    "Use SQL for counting, date ordering, joins — things search can't do.\n"
    "- read: fetch full content of memory ids you already saw\n"
    "- done: finish; put the memory ids that ANSWER the question in ids "
    "and a one-line synthesis in notes.\n"
    "Be economical: done as soon as the evidence suffices."
)


async def gather_evidence_pipeline(
    question: str,
    *,
    max_steps: int | None = None,
    limit: int = 10,
    search_fn: Callable[..., Awaitable[list[dict]]] | None = None,
) -> dict:
    """Bounded agentic loop driving search, read-only SQL, and full-memory reads."""
    from nobrainr.extraction.llm import side_chat
    from nobrainr.services.reranker import interleave, rerank as _rerank

    steps_cap = min(max_steps or settings.evidence_gather_max_steps, 8)
    fn = search_fn or search_memories_pipeline
    pool = await db_pool.get_pool()

    seen: dict[str, dict] = {}
    rounds: list[list[str]] = []
    step_log: list[dict] = []
    observation = "no observations yet"
    notes = ""

    for _step in range(steps_cap):
        try:
            decision = await side_chat(
                system=_EVIDENCE_SYSTEM,
                user=(
                    f"Question: {question}\n\nEvidence so far "
                    f"({len(seen)} memories):\n"
                    + "\n".join(
                        f"- {rid[:8]}: {(r.get('summary') or '')[:90]}"
                        for rid, r in list(seen.items())[:10]
                    )
                    + f"\n\nLast result:\n{observation[:700]}"
                ),
                schema=EVIDENCE_STEP_SCHEMA,
                temperature=0.2,
                model=settings.evidence_gather_model,
                timeout=45,
            )
        except Exception:
            logger.exception("evidence_gather step LLM failed")
            break

        action = (decision or {}).get("action", "done")
        if action == "done":
            notes = (decision.get("notes") or "")[:400]
            picked = [str(i) for i in (decision.get("ids") or [])]
            if picked:
                full = {rid[:8]: rid for rid in seen}
                ordered = [full.get(p[:8], p) for p in picked]
                chosen = {rid: seen[rid] for rid in ordered if rid in seen}
                if chosen:
                    seen, rounds = chosen, [list(chosen)]
            step_log.append({"action": "done", "detail": notes[:120]})
            break

        if action == "search":
            q = (decision.get("query") or question)[:200]
            step_log.append({"action": "search", "detail": q[:120]})
            try:
                res = await fn(query=q, limit=8, auto_route=False)
            except Exception:
                observation = "search failed"
                continue
            rounds.append([str(r["id"]) for r in res if str(r["id"]) not in seen])
            for r in res:
                seen.setdefault(str(r["id"]), r)
            observation = "search hits:\n" + "\n".join(
                f"- {str(r['id'])[:8]}: {(r.get('summary') or '')[:90]}"
                for r in res[:8]
            )

        elif action == "sql":
            guarded = guard_readonly_sql(
                decision.get("sql") or "",
                settings.evidence_gather_sql_row_cap,
            )
            step_log.append(
                {"action": "sql", "detail": (decision.get("sql") or "")[:120]}
            )
            if not guarded:
                observation = "SQL rejected: only a single read-only SELECT is allowed"
                continue
            try:
                async with pool.acquire() as conn:
                    async with conn.transaction(readonly=True):
                        await conn.execute(
                            f"SET LOCAL statement_timeout = "
                            f"{settings.evidence_gather_sql_timeout_ms}"
                        )
                        rows = await conn.fetch(guarded)
                observation = (
                    "sql rows:\n" + "\n".join(str(dict(r))[:200] for r in rows[:15])
                    if rows
                    else "sql returned 0 rows"
                )
            except Exception as e:
                observation = f"sql error: {str(e)[:150]}"

        elif action == "read":
            ids = [str(i) for i in (decision.get("ids") or [])][:5]
            full = {rid[:8]: rid for rid in seen}
            ids = [full.get(i[:8], i) for i in ids]
            step_log.append({"action": "read", "detail": ",".join(i[:8] for i in ids)})
            bodies = []
            for mid in ids:
                try:
                    m = await queries.get_memory(mid)
                except Exception:
                    m = None
                if m:
                    if str(m["id"]) not in seen:
                        rounds.append([str(m["id"])])
                    seen[str(m["id"])] = {**seen.get(str(m["id"]), {}), **dict(m)}
                    bodies.append(f"[{mid[:8]}] {(m.get('content') or '')[:400]}")
            observation = (
                "full contents:\n" + "\n".join(bodies)
                if bodies
                else "no memories found for ids"
            )

        else:
            observation = f"unknown action {action!r}"

    evidence = [seen[rid] for rid in dict.fromkeys(interleave(rounds))]
    if len(evidence) > limit:
        try:
            evidence = await asyncio.wait_for(
                _rerank(question, evidence, limit=limit),
                timeout=settings.search_hard_timeout_s,
            )
        except Exception:
            evidence = evidence[:limit]

    return {"evidence": evidence[:limit], "steps": step_log, "notes": notes}


# ──────────────────────────────────────────────
# Retrieve-then-synthesize aggregation
# ──────────────────────────────────────────────

_AGGREGATE_SCHEMA = {
    "type": "object",
    "properties": {
        "slots": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "answer": {
                        "type": "string",
                        "description": "Self-contained 2-5 sentence answer synthesized from the candidate memories. Must stand alone without requiring the original query.",
                    },
                    "source_memory_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "UUIDs (pulled from the [n] labels) of the candidate memories used to synthesize this answer.",
                    },
                    "confidence": {
                        "type": "number",
                        "description": "0.0-1.0 — how well-supported by the source memories. 0.3 = weak inference, 0.7 = solid, 0.9 = directly stated.",
                    },
                },
                "required": ["answer", "source_memory_ids", "confidence"],
            },
            "description": "Up to K synthesized answer slots, ordered best-first.",
        },
    },
    "required": ["slots"],
}

_AGGREGATE_SYSTEM_PROMPT = (
    "You are an evidence synthesizer. Given a query and a list of candidate "
    "memories (each labeled [n] with a UUID), produce up to K self-contained "
    "answer slots. Each slot should:\n"
    "- Combine evidence from ONE or MORE memories into a clear answer\n"
    "- Cite the UUIDs of the memories you drew from via source_memory_ids\n"
    "- State the confidence (0.0-1.0) based on how directly the memories "
    "support it\n"
    "- Be written as a standalone fact — someone reading only the slot should "
    "understand it without the query\n"
    "- Prefer fewer, higher-confidence slots over many weak ones\n\n"
    "If the memories don't answer the query at all, return an empty slots "
    "array rather than fabricating content."
)


async def aggregate_memories_pipeline(
    query: str,
    *,
    k: int = 3,
    fetch_limit: int = 15,
    threshold: float = 0.3,
    tags: list[str] | None = None,
    category: str | None = None,
    source_type: str | None = None,
    source_machine: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """Retrieve top-N memories via hybrid search and synthesize K self-contained answer slots."""
    from nobrainr.extraction.llm import ollama_chat

    k = max(1, min(k, 10))
    fetch_limit = max(k, min(fetch_limit, 50))
    threshold = max(0.0, min(threshold, 1.0))

    try:
        embedding = await ollama_embed.embed_text(query)
    except Exception as exc:
        return {
            "query": query,
            "slots": [],
            "candidate_count": 0,
            "error": f"embed failed: {exc}",
        }

    candidates = await queries.search_memories(
        embedding=embedding,
        limit=fetch_limit,
        threshold=threshold,
        tags=tags,
        category=category,
        source_type=source_type,
        source_machine=source_machine,
        text_query=query,
        date_from=parse_iso_datetime(date_from),
        date_to=parse_iso_datetime(date_to),
    )

    if not candidates:
        return {"query": query, "slots": [], "candidate_count": 0}

    context_lines = []
    for i, mem in enumerate(candidates, 1):
        content = (mem.get("content") or "")[:700].replace("\n", " ")
        context_lines.append(f"[{i}] ID: {mem['id']}\n    {content}")
    context = "\n\n".join(context_lines)

    user_prompt = (
        f"QUERY: {query}\n\n"
        f"CANDIDATE MEMORIES ({len(candidates)}):\n{context}\n\n"
        f"Produce up to {k} synthesized answer slots."
    )

    try:
        result = await ollama_chat(
            system=_AGGREGATE_SYSTEM_PROMPT,
            user=user_prompt,
            schema=_AGGREGATE_SCHEMA,
            num_ctx=8192,
            think=False,
            caller_kind="live",
        )
    except Exception as exc:
        return {
            "query": query,
            "slots": [],
            "candidate_count": len(candidates),
            "error": f"synthesis failed: {exc}",
        }

    slots = (result or {}).get("slots", []) or []
    return {
        "query": query,
        "slots": slots[:k],
        "candidate_count": len(candidates),
    }
