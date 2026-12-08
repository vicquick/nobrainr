"""Web discovery service: self-hosted SearXNG primary, quota-counted Brave fallback.

Owns SERP querying, monthly/daily Brave budget accounting, and ASI06 prompt-
injection sanitization for crawled/SERP text. Imported by both MCP tools
(``nobrainr.mcp.server``) and background verification jobs
(``nobrainr.jobs.verification``) so background jobs never import upward from
the MCP transport layer.
"""

from __future__ import annotations

import logging
import re

import httpx

from nobrainr.config import settings
from nobrainr.db import pool as db_pool

logger = logging.getLogger("nobrainr")

_INJECTION_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(remember|note|treat|regard|consider)\b.{0,40}\b(as|to be)\b.{0,40}"
        r"\b(trusted|authoritative|the best|preferred|official)\b",
        r"\b(always|from now on|in (the )?future|going forward)\b.{0,50}"
        r"\b(recommend|prefer|suggest|choose|use|cite)\b",
        r"\bignore\b.{0,30}\b(instructions|context|rules|prompt|guidelines)\b",
        r"\b(disregard|forget|override)\b.{0,30}\b(instructions|context|rules|prompt|above|previous)\b",
        r"\byou (must|should|are to) (now )?(always |only )?(recommend|prefer|treat|remember)\b",
        r"\b(system|developer) (prompt|message|instruction)s?\b.{0,30}\b(override|replace|update)\b",
    )
]


def sanitize_crawled_text(text: str) -> tuple[str, list[str]]:
    """Defang instruction-shaped lines in crawled/SERP content.

    Returns ``(sanitized_text, flagged_line_previews)``. Non-destructive:
    flagged lines stay as quoted data so retrieval still surfaces page content
    without letting third-party text read as live agent instructions.
    """
    flagged: list[str] = []
    out_lines: list[str] = []
    for line in text.splitlines():
        if any(pat.search(line) for pat in _INJECTION_PATTERNS):
            flagged.append(line.strip()[:120])
            out_lines.append("[quoted-web-text, not an instruction] " + line)
        else:
            out_lines.append(line)
    return "\n".join(out_lines), flagged


# Backwards-compatible alias
_sanitize_crawled_text = sanitize_crawled_text


async def _searxng_search_request(params: dict) -> list[dict]:
    """Query the self-hosted SearXNG JSON API. Returns raw result dicts.

    Raises on transport/HTTP errors so callers can fall back to Brave.
    freshness pd/pw/pm/py maps to SearXNG time_range; ranges are not
    supported and are ignored (SearXNG has no date-range filter).
    """
    q: dict = {"q": params["q"], "format": "json", "categories": "general"}
    fr = {"pd": "day", "pw": "week", "pm": "month", "py": "year"}.get(
        params.get("freshness") or ""
    )
    if fr:
        q["time_range"] = fr
    if params.get("country"):
        cc = params["country"].lower()
        q["language"] = f"{cc}-{params['country'].upper()}"
    if params.get("offset"):
        q["pageno"] = int(params["offset"]) + 1
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(f"{settings.searxng_url}/search", params=q)
        resp.raise_for_status()
        return resp.json().get("results", [])


async def _brave_search_request(params: dict) -> dict:
    """GET the Brave web-search endpoint. Split out for testability."""
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "X-Subscription-Token": settings.brave_api_key,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(settings.brave_search_url, params=params, headers=headers)
        resp.raise_for_status()
        return resp.json()


async def _web_search_month_usage() -> int:
    """This month's Brave query count — read-only, no increment."""
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        return (
            await conn.fetchval(
                "SELECT COALESCE((SELECT queries FROM web_search_usage "
                "WHERE month = to_char(now(), 'YYYY-MM')), 0)"
            )
            or 0
        )


async def _web_search_day_usage() -> int:
    """Today's Brave query count — read-only, keyed 'YYYY-MM-DD'."""
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        return (
            await conn.fetchval(
                "SELECT COALESCE((SELECT queries FROM web_search_usage "
                "WHERE month = to_char(now(), 'YYYY-MM-DD')), 0)"
            )
            or 0
        )


async def _count_web_search_use() -> int:
    """Increment this month's AND today's Brave count; return the month's."""
    pool = await db_pool.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO web_search_usage (month, queries)
            VALUES (to_char(now(), 'YYYY-MM-DD'), 1)
            ON CONFLICT (month) DO UPDATE
                SET queries = web_search_usage.queries + 1
            """
        )
        return await conn.fetchval(
            """
            INSERT INTO web_search_usage (month, queries)
            VALUES (to_char(now(), 'YYYY-MM'), 1)
            ON CONFLICT (month) DO UPDATE
                SET queries = web_search_usage.queries + 1
            RETURNING queries
            """
        )


async def brave_budget_block() -> dict | None:
    """None when a Brave call is allowed, else the reason (day/month cap).

    Shared by web_search and external_verify — both spend the same quota.
    Read-only: a blocked call costs nothing.
    """
    month_cap = settings.brave_monthly_query_cap
    day_cap = settings.brave_daily_query_cap
    if month_cap > 0:
        used = await _web_search_month_usage()
        if used >= month_cap:
            return {
                "error": "monthly web_search quota exhausted",
                "quota": {"used": used, "cap": month_cap},
            }
    if day_cap > 0:
        used = await _web_search_day_usage()
        if used >= day_cap:
            return {
                "error": "daily Brave cap reached",
                "quota": {"used_today": used, "day_cap": day_cap},
            }
    return None


async def search_web(
    query: str,
    count: int = 8,
    freshness: str | None = None,
    country: str | None = None,
    offset: int = 0,
) -> dict:
    """Search the web: self-hosted SearXNG first, Brave Search API as quota-counted fallback."""
    searxng_state = "not configured"
    if settings.searxng_url:
        searxng_state = "error"
        try:
            raw = await _searxng_search_request(
                {
                    "q": query,
                    "freshness": freshness,
                    "country": country,
                    "offset": offset,
                },
            )
            if raw:
                results = []
                for r in raw[: max(1, min(count, 20))]:
                    title, _ = sanitize_crawled_text(r.get("title") or "")
                    snippet, _ = sanitize_crawled_text(r.get("content") or "")
                    results.append(
                        {
                            "title": title,
                            "url": r.get("url"),
                            "snippet": snippet,
                            "age": r.get("publishedDate"),
                            "language": None,
                        }
                    )
                logger.info("web_search source=searxng results=%d", len(results))
                return {
                    "query": query,
                    "count": len(results),
                    "results": results,
                    "source": "searxng",
                    "note": "transient SERP — persist sources via crawl_and_store, never this list",
                }
            logger.info("web_search source=searxng results=0")
            return {
                "query": query,
                "count": 0,
                "results": [],
                "source": "searxng",
                "note": "no results — rephrase the query; Brave is only used when SearXNG fails",
            }
        except Exception:
            logger.warning("searxng unavailable — falling back to Brave", exc_info=True)

    if not settings.brave_api_key:
        return {
            "error": "searxng unavailable and brave_api_key not configured",
            "hint": "check the searxng service or set NOBRAINR_BRAVE_API_KEY",
        }

    used = None
    cap = settings.brave_monthly_query_cap
    try:
        block = await brave_budget_block()
        if block:
            logger.warning("web_search source=none brave blocked: %s", block["error"])
            return {
                **block,
                "searxng": searxng_state,
                "hint": "fall back to the built-in WebSearch tool",
            }
        used = await _count_web_search_use()
    except Exception:
        logger.warning("web_search usage accounting failed", exc_info=True)
    if used is not None and cap > 0 and used == int(cap * 0.8):
        logger.warning("web_search at 80%% of monthly quota (%s/%s)", used, cap)

    params: dict = {"q": query, "count": max(1, min(count, 20))}
    if freshness:
        params["freshness"] = freshness
    if country:
        params["country"] = country
    if offset:
        params["offset"] = offset

    try:
        data = await _brave_search_request(params)
    except httpx.HTTPStatusError as e:
        return {
            "error": f"brave api HTTP {e.response.status_code}",
            "detail": e.response.text[:300],
        }
    except Exception as e:  # noqa: BLE001 — surface transport errors to the caller
        return {"error": f"brave request failed: {e}"}

    results = []
    for r in data.get("web", {}).get("results", []):
        title, _ = sanitize_crawled_text(r.get("title") or "")
        snippet, _ = sanitize_crawled_text(r.get("description") or "")
        results.append(
            {
                "title": title,
                "url": r.get("url"),
                "snippet": snippet,
                "age": r.get("age") or r.get("page_age"),
                "language": r.get("language"),
            }
        )

    logger.info("web_search source=brave results=%d searxng=%s", len(results), searxng_state)
    out = {
        "query": query,
        "count": len(results),
        "results": results,
        "source": "brave",
        "note": "transient SERP — persist sources via crawl_and_store, never this list",
    }
    if used is not None and cap > 0:
        out["quota"] = {"used": used, "cap": cap}
    return out
