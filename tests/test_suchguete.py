"""Result order and the alarm for a search that got worse."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from nobrainr.services import search_quality as sq
from nobrainr.services.result_shape import oldest_first, spread_sources


def _row(i, ref=None, day=1):
    return {"id": i, "source_ref": ref, "created_at": datetime(2026, 12, day, tzinfo=timezone.utc)}


def test_siblings_of_a_source_move_back_but_none_is_lost():
    rows = [_row(1, "chat#1"), _row(2, "chat#2"), _row(3, "pdf"), _row(4), _row(5), _row(6, "chat#3")]
    assert [r["id"] for r in spread_sources(rows, 1)] == [1, 3, 4, 5, 2, 6]
    assert [r["id"] for r in spread_sources(rows, 2)] == [1, 2, 3, 4, 5, 6]
    assert spread_sources(rows, 0) == rows


def test_rows_without_a_source_never_count_as_siblings():
    rows = [_row(1), _row(2, ""), _row(3)]
    assert spread_sources(rows, 1) == rows


def test_prompt_order_puts_the_newest_fact_last():
    rows = [_row(1, day=9), {**_row(2), "created_at": "2026-12-03T08:00:00Z"}, _row(3, day=5)]
    assert [r["id"] for r in oldest_first(rows)] == [2, 3, 1]


def _run(recall, mrr, n=460):
    return {"query_count": n, "recall_at_10": recall, "mrr": mrr}


def test_the_drop_of_december_2026_raises_an_alarm():
    before = [_run(0.628, 0.581), _run(0.652, 0.600), _run(0.647, 0.596), _run(0.672, 0.612)]
    text = sq.eval_drop([_run(0.572, 0.358), *before], 0.05)
    assert "MRR 0.36 statt 0.60" in text and "Recall@10 0.57 statt 0.65" in text
    assert sq.eval_drop(before, 0.05) is None


def test_runs_with_another_golden_set_are_not_compared():
    assert sq.eval_drop([_run(0.5, 0.5, 460), _run(0.9, 0.9, 30)], 0.05) is None
    assert sq.eval_drop([], 0.05) is None


def test_fallback_needs_enough_searches():
    assert sq.fallback_share(19, 19, at_least=20, allowed=0.5) is None
    assert sq.fallback_share(100, 50, at_least=20, allowed=0.5) is None
    assert "90 von 100" in sq.fallback_share(100, 90, at_least=20, allowed=0.5)


async def _alert(already_sent):
    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=already_sent)
    pool = MagicMock()
    pool.acquire.return_value = MagicMock(
        __aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock(return_value=False)
    )
    send = AsyncMock(return_value={"status": "stored"})
    with (
        patch("nobrainr.db.pool.get_pool", AsyncMock(return_value=pool)),
        patch.object(sq, "check_search_quality", AsyncMock(return_value=["schlechter"])),
        patch("nobrainr.services.comms.send_message", send),
    ):
        found = await sq.alert_search_quality()
    return found, send


async def test_alert_is_sent_once_a_day():
    found, send = await _alert(None)
    assert found == ["schlechter"] and send.await_count == 1
    found, send = await _alert(1)
    assert found == ["schlechter"] and send.await_count == 0


async def test_prompt_hits_leave_out_messages_distrusted_rows_and_repeated_sources(monkeypatch):
    from nobrainr.services import retrieval

    rows = [
        {**_row(1, "chat#1"), "trust_score": 0.9},
        {**_row(2, "chat#2"), "trust_score": 0.9},
        {**_row(3), "trust_score": 0.2},
        {**_row(4), "trust_score": None},
    ]
    search = AsyncMock(return_value=rows)
    with patch.object(retrieval.queries, "search_memories", search):
        hits = await retrieval.knowledge_hits("q", embedding=[0.1], limit=2, trust_floor=0.6)
        assert [h["id"] for h in hits] == [1, 2, 4], "source spreading is off by default"
        monkeypatch.setattr(retrieval.settings, "search_max_per_source", 1)
        hits = await retrieval.knowledge_hits("q", embedding=[0.1], limit=2, trust_floor=0.6)
        assert [h["id"] for h in hits] == [1, 4, 2]
        assert search.await_args.kwargs["exclude_categories"] == ["agent-comm"]
        assert search.await_args.kwargs["include_cold"] is False
        await retrieval.knowledge_hits("q", embedding=[0.1], limit=2, category="agent-comm")
        assert search.await_args.kwargs["include_cold"] is True
        assert search.await_args.kwargs["exclude_categories"] is None


def test_similarity_decides_between_close_ranks_but_not_over_literal_hits():
    from nobrainr.db.queries import _with_similarity

    rrf = {"near": 1 / 62, "far": 1 / 61, "literal": 1 / 61, "message": 1 / 61}
    rows = {"near": {"similarity": 0.8}, "far": {"similarity": 0.4}, "literal": {"similarity": 0.1},
            "message": {"similarity": None}}
    branches = {"literal": [{"branch": "id", "rank": 1}]}
    fused = _with_similarity(rrf, rows, branches, 0.1)
    assert sorted(fused, key=fused.get, reverse=True) == ["literal", "near", "message", "far"]
    assert _with_similarity(rrf, rows, branches, 0.0) == rrf
