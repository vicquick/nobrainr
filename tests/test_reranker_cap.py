"""The candidate cap limits what is scored, not how many results come back."""

import httpx
import pytest

from nobrainr.config import settings
from nobrainr.services import reranker


@pytest.fixture
def sidecar(monkeypatch):
    """Fake /v1/rerank that ranks the documents in reverse order."""
    gesehen = []
    echter_client = httpx.AsyncClient

    def antwort(request: httpx.Request) -> httpx.Response:
        import json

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
