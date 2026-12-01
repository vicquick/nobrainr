"""T4 write-time contradiction gate: candidate banding, verdict fold,
canonical supersede via the column, and never-blocks-the-write."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from nobrainr.config import settings
from nobrainr.extraction import contradiction
from nobrainr.extraction.contradiction import check_and_supersede


def _mock_pool(rows):
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=rows)
    pool = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=cm)
    return pool, conn


NEW_ID = "99999999-aaaa-bbbb-cccc-000000000009"
OLD = {
    "id": "11111111-aaaa-bbbb-cccc-000000000001",
    "summary": "current LLM is gemma3",
    "content": "The extraction LLM is gemma3:12b via Ollama",
    "claim_kind": "infra-state",
    "trust_score": 0.9,
    "similarity": 0.64,
}


async def test_supersedes_verdict_calls_canonical_op():
    pool, _ = _mock_pool([OLD])
    resp = {"verdicts": [{"i": 0, "verdict": "supersedes", "reason": "migrated to qwen"}]}
    sup = AsyncMock(return_value=True)
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(return_value=resp)),
        patch("nobrainr.db.queries.supersede_memory", sup),
    ):
        out = await check_and_supersede(NEW_ID, "we migrated extraction to qwen3.6-27b", [0.1] * 4)
    assert out == [{"id": OLD["id"], "reason": "migrated to qwen"}]
    sup.assert_awaited_once()
    args = sup.await_args
    assert args.args == (OLD["id"], NEW_ID)
    assert "contradiction gate" in args.kwargs["reason"]


async def test_compatible_and_unrelated_do_nothing():
    pool, _ = _mock_pool([OLD])
    resp = {"verdicts": [{"i": 0, "verdict": "compatible"}]}
    sup = AsyncMock()
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(return_value=resp)),
        patch("nobrainr.db.queries.supersede_memory", sup),
    ):
        out = await check_and_supersede(NEW_ID, "extra detail about ollama", [0.1] * 4)
    assert out == []
    sup.assert_not_awaited()


async def test_no_candidates_skips_llm():
    pool, _ = _mock_pool([])
    llm = AsyncMock()
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", llm),
    ):
        out = await check_and_supersede(NEW_ID, "totally new topic", [0.1] * 4)
    assert out == []
    llm.assert_not_awaited()


async def test_gate_failure_never_raises():
    with patch.object(contradiction, "get_pool", AsyncMock(side_effect=RuntimeError("db down"))):
        out = await check_and_supersede(NEW_ID, "anything", [0.1] * 4)
    assert out == []


async def test_disabled_via_config():
    llm = AsyncMock()
    with (
        patch.object(settings, "contradiction_gate_enabled", False),
        patch.object(contradiction, "ollama_chat", llm),
    ):
        out = await check_and_supersede(NEW_ID, "anything", [0.1] * 4)
    assert out == []
    llm.assert_not_awaited()


async def test_bad_index_ignored():
    pool, _ = _mock_pool([OLD])
    resp = {"verdicts": [{"i": 7, "verdict": "supersedes", "reason": "hallucinated index"}]}
    sup = AsyncMock()
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(return_value=resp)),
        patch("nobrainr.db.queries.supersede_memory", sup),
    ):
        out = await check_and_supersede(NEW_ID, "x", [0.1] * 4)
    assert out == []
    sup.assert_not_awaited()


async def test_candidate_query_uses_band_and_kinds():
    pool, conn = _mock_pool([])
    with patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)):
        await check_and_supersede(NEW_ID, "x", [0.1] * 4)
    sql = conn.fetch.await_args.args[0]
    assert "BETWEEN" in sql and "claim_kind = ANY" in sql
    args = conn.fetch.await_args.args
    assert args[2] == settings.contradiction_gate_sim_min
    assert args[3] == settings.contradiction_gate_sim_max


# ── 2026-12-01 (#192): bounded park on the write path + catch-up ─────────


def _mock_pool_seq(fetch_rows, fetchval_values=(0, 0)):
    """Pool whose conn records execute() calls (marker / metrics writes)."""
    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=fetch_rows)
    conn.fetchval = AsyncMock(side_effect=list(fetchval_values))
    conn.execute = AsyncMock()
    pool = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=cm)
    return pool, conn


def _executed(conn):
    return [c.args[0] for c in conn.execute.await_args_list]


async def test_write_path_gpu_busy_marks_pending_within_park_limit():
    """Live GPU busy for longer than park_max_s → write path returns after
    ~park_max_s (not 1800 s), no LLM call, row marked pending + skip counted."""
    import time as _time

    pool, conn = _mock_pool_seq([OLD])
    llm = AsyncMock()
    with (
        patch.object(settings, "contradiction_gate_park_max_s", 0.3),
        patch.object(settings, "gpu_yield_poll_s", 0.1),
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", llm),
        patch("nobrainr.extraction.llm._live_model_active", AsyncMock(return_value=True)),
        patch("nobrainr.extraction.llm.gpu_lease_held", MagicMock(return_value=False)),
    ):
        t0 = _time.monotonic()
        out = await check_and_supersede(NEW_ID, "x", [0.1] * 4)
        took = _time.monotonic() - t0
    assert out == []
    assert took < 0.3 + 0.7  # bounded by park_max_s (+ slack), never gpu_yield_max_wait_s
    sqls = _executed(conn)
    assert any("INSERT INTO contradiction_gate_pending" in q for q in sqls)
    assert any("contradiction-gate-skip" in q for q in sqls)
    pending_call = next(c for c in conn.execute.await_args_list
                        if "contradiction_gate_pending" in c.args[0])
    assert pending_call.args[1:] == (NEW_ID, "gpu-busy")


async def test_write_path_gpu_lease_marks_pending():
    pool, conn = _mock_pool_seq([OLD])
    with (
        patch.object(settings, "contradiction_gate_park_max_s", 0.0),
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock()),
        patch("nobrainr.extraction.llm._live_model_active", AsyncMock(return_value=False)),
        patch("nobrainr.extraction.llm.gpu_lease_held", MagicMock(return_value=True)),
    ):
        out = await check_and_supersede(NEW_ID, "x", [0.1] * 4)
    assert out == []
    assert any("INSERT INTO contradiction_gate_pending" in q for q in _executed(conn))


async def test_write_path_gpu_quiet_runs_gate_without_marker():
    pool, conn = _mock_pool_seq([OLD])
    resp = {"verdicts": [{"i": 0, "verdict": "compatible"}]}
    llm = AsyncMock(return_value=resp)
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", llm),
        patch("nobrainr.extraction.llm._live_model_active", AsyncMock(return_value=False)),
        patch("nobrainr.extraction.llm.gpu_lease_held", MagicMock(return_value=False)),
    ):
        out = await check_and_supersede(NEW_ID, "x", [0.1] * 4)
    assert out == []
    llm.assert_awaited_once()
    assert not any("contradiction_gate_pending" in q for q in _executed(conn))


async def test_write_path_call_timeout_marks_pending():
    import asyncio as _asyncio

    pool, conn = _mock_pool_seq([OLD])

    async def slow(**_kw):
        await _asyncio.sleep(5)
        return {"verdicts": []}

    with (
        patch.object(settings, "contradiction_gate_call_timeout_s", 0.2),
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", slow),
        patch("nobrainr.extraction.llm._live_model_active", AsyncMock(return_value=False)),
        patch("nobrainr.extraction.llm.gpu_lease_held", MagicMock(return_value=False)),
    ):
        out = await check_and_supersede(NEW_ID, "x", [0.1] * 4)
    assert out == []
    call = next(c for c in conn.execute.await_args_list
                if "contradiction_gate_pending" in c.args[0])
    assert call.args[1:] == (NEW_ID, "call-timeout")


async def test_response_without_verdicts_is_a_failure_and_marks_pending():
    pool, conn = _mock_pool_seq([OLD])
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(return_value=None)),
        patch("nobrainr.extraction.llm._live_model_active", AsyncMock(return_value=False)),
        patch("nobrainr.extraction.llm.gpu_lease_held", MagicMock(return_value=False)),
    ):
        out = await check_and_supersede(NEW_ID, "x", [0.1] * 4)
    assert out == []
    call = next(c for c in conn.execute.await_args_list
                if "contradiction_gate_pending" in c.args[0])
    assert call.args[1:] == (NEW_ID, "error")


def _catchup_pool(pending_rows, gate_rows, open_before=1, open_after=0):
    """conn.fetch: 1st call = pending rows (catch-up), later = gate candidates."""
    conn = AsyncMock()
    conn.fetch = AsyncMock(side_effect=[pending_rows] + [gate_rows] * 10)
    conn.fetchval = AsyncMock(side_effect=[open_before, open_after])
    conn.execute = AsyncMock()
    pool = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=cm)
    return pool, conn


PENDING = {"memory_id": NEW_ID, "content": "we migrated to qwen", "embedding": [0.1] * 4,
           "superseded_by": None}


async def test_catchup_judges_pending_and_clears_marker():
    pool, conn = _catchup_pool([PENDING], [OLD])
    resp = {"verdicts": [{"i": 0, "verdict": "supersedes", "reason": "migrated"}]}
    sup = AsyncMock(return_value=True)
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(return_value=resp)),
        patch("nobrainr.db.queries.supersede_memory", sup),
    ):
        out = await contradiction.catch_up_pending(10)
    assert out["checked"] == 1 and out["superseded"] == 1 and out["failed"] == 0
    sup.assert_awaited_once()
    sqls = _executed(conn)
    assert any(q.startswith("DELETE FROM contradiction_gate_pending") for q in sqls)
    assert any("contradiction-gate-catchup" in q for q in sqls)


async def test_catchup_failure_keeps_marker_and_counts_attempt():
    pool, conn = _catchup_pool([PENDING], [OLD], open_after=1)
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(side_effect=RuntimeError("404"))),
    ):
        out = await contradiction.catch_up_pending(10)
    assert out["failed"] == 1 and out["checked"] == 0 and out["open_after"] == 1
    sqls = _executed(conn)
    assert not any(q.startswith("DELETE FROM contradiction_gate_pending") for q in sqls)
    assert any("attempts = attempts + 1" in q for q in sqls)


async def test_catchup_drops_marker_for_gone_or_superseded_memory():
    gone = {"memory_id": NEW_ID, "content": None, "embedding": None, "superseded_by": None}
    pool, conn = _catchup_pool([gone], [])
    llm = AsyncMock()
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", llm),
    ):
        out = await contradiction.catch_up_pending(10)
    assert out["gone"] == 1
    llm.assert_not_awaited()


async def test_catchup_query_skips_exhausted_rows():
    pool, conn = _catchup_pool([], [], open_before=0)
    with patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)):
        await contradiction.catch_up_pending(7)
    args = conn.fetch.await_args_list[0].args
    assert "attempts < $2" in args[0]
    assert args[1:] == (7, contradiction.CATCHUP_MAX_ATTEMPTS)


async def test_catchup_never_supersedes_a_newer_note():
    """redteam #193: catch-up runs hours later. A NEWER note B contradicting
    the deferred note A must not be superseded by A. The candidate query has
    to be bounded to notes older than the one being judged."""
    newer_b = {**OLD, "id": "22222222-aaaa-bbbb-cccc-000000000002",
               "summary": "corrected: LLM is gemma-4", "content": "Berichtigung: gemma-4"}

    conn = AsyncMock()

    async def fetch(sql, *args):
        if "FROM contradiction_gate_pending" in sql:
            return [PENDING]
        # Emulate the DB: B is newer than A, so a time-bounded candidate
        # query returns nothing; an unbounded one returns B.
        bounded = "created_at" in sql and "SELECT m2.created_at" in sql
        return [] if bounded else [newer_b]

    conn.fetch = AsyncMock(side_effect=fetch)
    conn.fetchval = AsyncMock(side_effect=[1, 0])
    conn.execute = AsyncMock()
    pool = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=cm)
    resp = {"verdicts": [{"i": 0, "verdict": "supersedes", "reason": "old wins?"}]}
    sup = AsyncMock(return_value=True)
    with (
        patch.object(contradiction, "get_pool", AsyncMock(return_value=pool)),
        patch.object(contradiction, "ollama_chat", AsyncMock(return_value=resp)),
        patch("nobrainr.db.queries.supersede_memory", sup),
    ):
        out = await contradiction.catch_up_pending(10)
    sup.assert_not_awaited()
    assert out["superseded"] == 0 and out["checked"] == 1
