"""/api/brief?project=: foreign and unassigned memories never reach the answer."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request

from nobrainr.dashboard import api

_TREFFER = [
    {"id": "eigen", "content": "bimavo Deploy", "trust_score": 0.9},
    {"id": "ohne-projekt", "content": "Synthesis: Raspberry Pi", "trust_score": 0.9},
]


async def _brief(query: bytes, ids, monkeypatch, conn=None):
    if conn is None:
        conn = AsyncMock()
        # only "eigen" is filed under the project; the other queries return nothing
        conn.fetch = AsyncMock(
            side_effect=lambda sql, *a: [{"id": "eigen"}] if "SELECT id FROM memories" in sql else [])
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    suche = AsyncMock(return_value=[dict(t) for t in _TREFFER])
    monkeypatch.setattr(api, "_rerank_im_budget", AsyncMock(side_effect=lambda q, hits, n, budget: hits[:n]))
    with (
        patch("nobrainr.db.pool.get_pool", AsyncMock(return_value=pool)),
        patch("nobrainr.services.projects.filter_ids", AsyncMock(return_value=ids)),
        patch.object(api, "embed_text", AsyncMock(return_value=[0.0])),
        patch.object(api.queries, "search_memories", suche),
    ):
        antwort = await api.api_brief(
            Request({"type": "http", "method": "GET", "headers": [], "query_string": query})
        )
    assert antwort.status_code == 200
    return antwort.body, suche.await_args_list[0].kwargs  # memory lane runs first


async def test_project_drops_unassigned_memories(monkeypatch):
    body, kwargs = await _brief(b"q=deploy&project=bimavo", ["p1"], monkeypatch)
    assert kwargs["project_ids"] == ["p1"]
    assert b"eigen" in body
    assert b"ohne-projekt" not in body


async def test_without_project_nothing_is_filtered(monkeypatch):
    body, kwargs = await _brief(b"q=deploy", None, monkeypatch)
    assert kwargs["project_ids"] is None
    assert b"ohne-projekt" in body


@pytest.mark.parametrize("query, ids", [(b"q=deploy&project=bimavo", ["p1"]), (b"q=deploy", None)])
async def test_cards_query_gets_project_ids(query, ids, monkeypatch):
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await _brief(query, ids, monkeypatch, conn)
    sql, *args = conn.fetch.await_args_list[0].args
    assert "FROM context_cards" in sql and "context_cards.source_ids" in sql
    assert args[-1] == ids
