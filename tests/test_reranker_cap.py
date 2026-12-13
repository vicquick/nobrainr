"""The candidate cap limits what is scored, not how many results come back."""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from nobrainr.config import settings
from nobrainr.services import reranker, retrieval, search_enhancements


@pytest.fixture
def sidecar(monkeypatch):
    """Fake /v1/rerank that ranks the documents in reverse order."""
    gesehen = []
    echter_client = httpx.AsyncClient

    def antwort(request: httpx.Request) -> httpx.Response:
        docs = json.loads(request.content)["documents"]
        gesehen.append(len(docs))
        n = len(docs)
        return httpx.Response(
            200, json={"results": [{"index": i, "relevance_score": i / n} for i in reversed(range(n))]}
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: echter_client(transport=httpx.MockTransport(antwort), **kw)
    )
    monkeypatch.setattr(settings, "reranker_max_candidates", 8)
    return gesehen


def _treffer(n):
    return [{"id": i, "content": f"text {i}"} for i in range(n)]


@pytest.mark.parametrize(
    "anzahl, limit, erwartet",
    [
        (30, 20, [7, 6, 5, 4, 3, 2, 1, 0, *range(8, 20)]),  # tail keeps its original order
        (30, 5, [7, 6, 5, 4, 3]),
        (6, 20, [5, 4, 3, 2, 1, 0]),
    ],
)
async def test_cap_limits_scoring_not_the_answer(sidecar, anzahl, limit, erwartet):
    ergebnis = await reranker._rerank_http("frage", _treffer(anzahl), limit)
    assert [r["id"] for r in ergebnis] == erwartet
    assert sidecar == [min(anzahl, 8)]


def test_default_cap_fits_a_cpu_reranker():
    assert type(settings).model_fields["reranker_max_candidates"].default == 8


# ── Callers that join several searches: the best hit of a later one must be scored


@pytest.fixture
def best_wins(monkeypatch):
    """Fake /v1/rerank that scores the document containing BEST highest."""
    echter_client = httpx.AsyncClient

    def antwort(request: httpx.Request) -> httpx.Response:
        docs = json.loads(request.content)["documents"]
        rang = sorted(range(len(docs)), key=lambda i: "BEST" not in docs[i])
        return httpx.Response(
            200, json={"results": [{"index": i, "relevance_score": 1 / (n + 1)} for n, i in enumerate(rang)]}
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: echter_client(transport=httpx.MockTransport(antwort), **kw)
    )
    monkeypatch.setattr(settings, "reranker_backend", "http")
    monkeypatch.setattr(settings, "reranker_enabled", True)
    monkeypatch.setattr(settings, "reranker_max_candidates", 8)


ERSTE = [{"id": f"a{i}", "content": f"first {i}"} for i in range(8)]
ZWEITE = [{"id": "best", "content": "BEST"}, *({"id": f"b{i}", "content": f"second {i}"} for i in range(7))]


def _suche():
    runden = iter([ERSTE, ZWEITE])

    async def suche(**_kw):
        return [dict(r) for r in next(runden)]

    return suche


async def test_deep_recall_scores_the_followup_round(best_wins):
    chat = AsyncMock(return_value={"complete": False, "followup_query": "the missing piece"})
    with patch("nobrainr.extraction.llm.side_chat", chat):
        out = await retrieval.deep_recall_pipeline("frage", limit=8, max_hops=2, search_fn=_suche())
    assert out["memories"][0]["id"] == "best"


async def test_evidence_scores_the_second_search(best_wins):
    chat = AsyncMock(
        side_effect=[{"action": "search", "query": "eins"}, {"action": "search", "query": "zwei"}, {"action": "done"}]
    )
    with (
        patch("nobrainr.extraction.llm.side_chat", chat),
        patch("nobrainr.db.pool.get_pool", AsyncMock()),
    ):
        out = await retrieval.gather_evidence_pipeline("frage", limit=8, search_fn=_suche())
    assert out["evidence"][0]["id"] == "best"


async def test_graph_search_scores_every_entity(best_wins):
    je_entitaet = {"e1": ERSTE, "e2": ZWEITE}
    with (
        patch("nobrainr.embeddings.ollama.embed_text", AsyncMock(return_value=[0.0])),
        patch(
            "nobrainr.db.queries.search_entities",
            AsyncMock(return_value=[{"id": e, "name": e, "similarity": 0.9} for e in je_entitaet]),
        ),
        patch("nobrainr.db.queries.get_entity_graph", AsyncMock(return_value={})),
        patch("nobrainr.db.queries.get_entity_memories", AsyncMock(side_effect=lambda e: je_entitaet[e])),
    ):
        out = await search_enhancements.graph_search("frage", limit=8)
    assert out["memories"][0]["id"] == "best"
