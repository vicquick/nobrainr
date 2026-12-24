"""Notice when search gets worse, and tell somebody.

The weekly eval recorded an MRR drop from 0.58 to 0.36 on 2026-12-16 and nobody
saw it for eight days: the reranker had become too slow and every search fell
back to the plain hybrid order.
"""

from __future__ import annotations

import logging
from statistics import median

from nobrainr.config import settings

logger = logging.getLogger("nobrainr")


def eval_drop(runs: list[dict], allowed: float) -> str | None:
    """``runs`` newest first. Compares with the median of up to four earlier runs."""
    if len(runs) < 2:
        return None
    now, before = runs[0], [r for r in runs[1:5] if r["query_count"] == runs[0]["query_count"]]
    if not before:
        return None
    parts = []
    for key, label in (("recall_at_10", "Recall@10"), ("mrr", "MRR")):
        usual = median(float(r[key] or 0) for r in before)
        value = float(now[key] or 0)
        if usual - value > allowed:
            parts.append(f"{label} {value:.2f} statt {usual:.2f}")
    return "Prüflauf der Suche schlechter: " + ", ".join(parts) if parts else None


def fallback_share(total: int, fallback: int, *, at_least: int, allowed: float) -> str | None:
    if total < at_least or fallback / total <= allowed:
        return None
    return (
        f"Reranker fällt aus: {fallback} von {total} Suchen der letzten 24 h "
        "liefen ohne ihn (Stufe C)"
    )


async def check_search_quality(pool) -> list[str]:
    async with pool.acquire() as conn:
        runs = await conn.fetch(
            "SELECT query_count, recall_at_10, mrr FROM eval_runs ORDER BY ran_at DESC LIMIT 5"
        )
        traces = await conn.fetchrow(
            "SELECT count(*) AS total, count(*) FILTER (WHERE quality_tier = 'C') AS fallback"
            " FROM search_traces WHERE created_at > now() - interval '24 hours'"
        )
    found = [
        eval_drop([dict(r) for r in runs], settings.quality_alert_drop),
        fallback_share(
            traces["total"],
            traces["fallback"],
            at_least=settings.quality_alert_min_searches,
            allowed=settings.quality_alert_fallback_share,
        ),
    ]
    return [f for f in found if f]


async def alert_search_quality() -> list[str]:
    """Send new findings to the configured agents, at most once a day in total."""
    from nobrainr.db.pool import get_pool
    from nobrainr.services import comms

    pool = await get_pool()
    warnings = await check_search_quality(pool)
    if not warnings or not settings.quality_alert_recipients:
        return warnings
    async with pool.acquire() as conn:
        sent = await conn.fetchval(
            "SELECT 1 FROM memories WHERE category = 'agent-comm'"
            " AND tags @> ARRAY['from:nobrainr-guete']"
            " AND created_at > now() - interval '24 hours' LIMIT 1"
        )
    if not sent:
        result = await comms.send_message(
            settings.quality_alert_recipients,
            "nobrainr: Suche schlechter als sonst",
            "\n".join(f"- {w}" for w in warnings)
            + "\nWerte: Tabellen eval_runs und search_traces. Nächste Meldung frühestens in 24 h.",
            "nobrainr-guete",
        )
        if result.get("error"):
            logger.error("search quality alert not sent: %s", result["error"])
    return warnings
