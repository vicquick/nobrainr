"""How a ranked result list is arranged before a reader sees it.

Two findings from the memory literature, both confirmed on our own data:
repeated records of one source crowd out other sources (22 % of the top-10
slots of the 2026-12-24 eval went to a source already listed), and agents act
on an outdated fact although the current one is in the list, unless the list
is in chronological order.
"""

from __future__ import annotations

from datetime import datetime


def source_family(row: dict) -> str:
    """Rows with the same family report the same source. No source: a family of its own."""
    ref = (row.get("source_ref") or "").split("#", 1)[0].strip()
    return f"ref:{ref}" if ref else f"id:{row.get('id')}"


def spread_sources(results: list[dict], per_source: int) -> list[dict]:
    """Move all but the best ``per_source`` rows of each source behind the others.

    Nothing is dropped, so a query about one source still gets all of it.
    ``per_source`` < 1 keeps the list as it is.
    """
    if per_source < 1:
        return results
    seen: dict[str, int] = {}
    first: list[dict] = []
    rest: list[dict] = []
    for row in results:
        family = source_family(row)
        seen[family] = seen.get(family, 0) + 1
        (first if seen[family] <= per_source else rest).append(row)
    return first + rest


def oldest_first(results: list[dict]) -> list[dict]:
    """Chronological order for text that goes straight into a prompt; newest last."""

    def when(row: dict) -> float:
        value = row.get("created_at")
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return 0.0
        return value.timestamp() if isinstance(value, datetime) else 0.0

    return sorted(results, key=when)
