"""The candidate cap limits what is scored, not how many results come back."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.requests import Request

from nobrainr.config import settings
from nobrainr.dashboard import api
from nobrainr.services import reranker, retrieval, search_enhancements


@pytest.fixture(autouse=True)
def keine_pause(monkeypatch):
    monkeypatch.setattr(reranker, "_http_pause_until", 0.0)
    monkeypatch.setattr(reranker, "_http_skipped", 0)
    monkeypatch.setattr(reranker, "_http_pause_budget_s", 0.0)
    monkeypatch.setattr(reranker, "_RERANK_SEMAPHORE", None)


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


# ── A reranker that is too slow is left alone for a while


@pytest.fixture
def langsam(monkeypatch):
    """Count calls to a reranker that never answers in time."""
    rufe = []

    async def zu_langsam(query, results, limit):
        rufe.append(query)
        await asyncio.sleep(0.05)
        raise httpx.ReadTimeout("too slow")

    monkeypatch.setattr(reranker, "_rerank_http", zu_langsam)
    monkeypatch.setattr(settings, "reranker_backend", "http")
    monkeypatch.setattr(settings, "reranker_inprocess_fallback", False)
    monkeypatch.setattr(settings, "reranker_pause_min_run_s", 0.005)
    return rufe


async def test_failure_pauses_the_reranker_then_it_is_tried_again(langsam, monkeypatch):
    treffer = _treffer(5)
    assert await reranker.rerank("eins", treffer, limit=3) == treffer[:3]
    assert await reranker.rerank("zwei", treffer, limit=3) == treffer[:3]
    assert langsam == ["eins"]

    monkeypatch.setattr(reranker, "_http_pause_until", 0.0)  # pause is over
    await reranker.rerank("drei", treffer, limit=3)
    assert langsam == ["eins", "drei"]


async def test_callers_own_timeout_pauses_too(langsam):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(reranker.rerank("eins", _treffer(5), limit=3, budget_s=0.01), timeout=0.01)
    await reranker.rerank("zwei", _treffer(5), limit=3, budget_s=0.01)
    assert langsam == ["eins"]


async def test_queued_calls_skip_once_the_one_ahead_failed(langsam, monkeypatch):
    monkeypatch.setattr(settings, "reranker_concurrency", 1)
    await asyncio.gather(*(reranker.rerank(str(i), _treffer(5), limit=3) for i in range(4)))
    assert langsam == ["0"]


async def test_a_call_that_hardly_ran_does_not_pause(langsam, monkeypatch):
    monkeypatch.setattr(settings, "reranker_pause_min_run_s", 1.5)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(reranker.rerank("left early", _treffer(5), limit=3), timeout=0.01)
    await reranker.rerank("quick error", _treffer(5), limit=3)
    await reranker.rerank("next", _treffer(5), limit=3)
    assert langsam == ["left early", "quick error", "next"]


def test_brief_budget_is_long_enough_to_trigger_the_pause():
    assert settings.reranker_pause_min_run_s < api._BRIEF_RERANK_BUDGET_S < 3


async def test_pause_is_logged_once_with_the_skipped_calls(langsam, monkeypatch, caplog):
    for i in range(4):
        await reranker.rerank(str(i), _treffer(5), limit=3)
    monkeypatch.setattr(reranker, "_http_pause_until", 0.0)
    await reranker.rerank("neu", _treffer(5), limit=3)
    zeilen = [r.getMessage() for r in caplog.records if "skipped in the pause" in r.getMessage()]
    assert len(zeilen) == 2
    assert "3 calls skipped" in zeilen[1]


async def test_brief_stops_the_reranker_after_its_budget(monkeypatch):
    abgebrochen = asyncio.Event()

    async def haengt(query, results, limit):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            abgebrochen.set()
            raise

    monkeypatch.setattr(reranker, "_rerank_http", haengt)
    monkeypatch.setattr(settings, "reranker_backend", "http")
    monkeypatch.setattr(api, "_BRIEF_RERANK_BUDGET_S", 0.05)
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    treffer = [{"id": f"m{i}", "content": f"text {i}", "trust_score": 0.9} for i in range(6)]
    with (
        patch("nobrainr.db.pool.get_pool", AsyncMock(return_value=pool)),
        patch.object(api, "embed_text", AsyncMock(return_value=[0.0])),
        patch.object(api.queries, "search_memories", AsyncMock(return_value=treffer)),
    ):
        antwort = await asyncio.wait_for(
            api.api_brief(Request({"type": "http", "method": "GET", "headers": [], "query_string": b"q=was+war+das"})),
            timeout=5,
        )
    assert antwort.status_code == 200
    assert b"m0" in antwort.body
    assert abgebrochen.is_set()


async def test_an_impatient_caller_pauses_only_the_impatient(langsam):
    """/api/brief (2s) must not switch the reranker off for memory_search."""
    await reranker.rerank("brief", _treffer(5), limit=3, budget_s=2.0)
    await reranker.rerank("brief again", _treffer(5), limit=3, budget_s=2.0)
    await reranker.rerank("search", _treffer(5), limit=3)
    await reranker.rerank("search again", _treffer(5), limit=3)
    await reranker.rerank("brief later", _treffer(5), limit=3, budget_s=2.0)
    assert langsam == ["brief", "search"]


async def test_waiting_in_the_queue_does_not_count_as_patience(langsam, monkeypatch):
    """Most of the budget went into the queue, the call itself hardly ran."""

    async def hangs(query, results, limit):
        langsam.append(query)
        await asyncio.sleep(2 if query == "queued" else 0)
        raise httpx.ReadTimeout("too slow")

    monkeypatch.setattr(reranker, "_rerank_http", hangs)
    monkeypatch.setattr(settings, "reranker_concurrency", 1)
    sem = reranker._get_rerank_semaphore()
    await sem.acquire()
    ruf = asyncio.create_task(
        asyncio.wait_for(reranker.rerank("queued", _treffer(5), limit=3, budget_s=7.0), timeout=0.6)
    )
    await asyncio.sleep(0.2)
    sem.release()
    with pytest.raises(TimeoutError):
        await ruf
    assert reranker._http_pause_until > 0
    assert reranker._http_pause_budget_s < 1
    await reranker.rerank("patient", _treffer(5), limit=3)
    assert langsam == ["queued", "patient"]


async def test_search_tells_the_reranker_its_remaining_budget(monkeypatch):
    gesehen = []

    async def merken(query, results, *, limit, budget_s=None):
        gesehen.append(budget_s)
        return results[:limit]

    monkeypatch.setattr(reranker, "rerank", merken)
    for name, wert in {
        "reranker_enabled": True, "search_hard_timeout_s": 4.0, "rerank_skip_when_dominant": False,
        "chunk_context_window": 0, "interest_tracking_enabled": False, "auto_negative_outcomes_enabled": False,
    }.items():
        monkeypatch.setattr(settings, name, wert)
    with (
        patch.object(retrieval.ollama_embed, "embed_batch", AsyncMock(return_value=[[0.1]])),
        patch.object(retrieval.queries, "search_memories", AsyncMock(return_value=_treffer(5))),
        patch.object(retrieval, "persist_search_trace", AsyncMock()),
    ):
        out = await retrieval.search_memories_pipeline("wo laeuft der reranker", auto_route=False)
    assert len(gesehen) == 1
    assert 0.5 <= gesehen[0] <= 4.0
    assert out[0]["quality_tier"] == "C"  # merken() scored nothing
