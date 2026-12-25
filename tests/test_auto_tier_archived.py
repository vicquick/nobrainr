"""auto_tier_memories must never promote category='_archived' rows and must
force-align them to tier 3 — the label/tier drift that left 6.5K archived
rows searchable (2026-08-11)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import asyncpg

from nobrainr.db import queries


def _mock_pool(ids=()):
    """conn.fetch serves the id SELECTs, conn.execute the batch UPDATEs."""
    conn = AsyncMock()
    conn.execute = AsyncMock(return_value="UPDATE 0")
    conn.fetch = AsyncMock(return_value=[{"id": i} for i in ids])
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    pool = MagicMock()
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=conn)
    cm.__aexit__ = AsyncMock(return_value=False)
    pool.acquire = MagicMock(return_value=cm)
    return pool, conn


def _updates(conn, tier):
    return [c for c in conn.execute.call_args_list if f"SET tier = {tier} " in c.args[0]]


async def _run(ids=()):
    pool, conn = _mock_pool(ids)
    with patch.object(queries, "get_pool", AsyncMock(return_value=pool)):
        counts = await queries.auto_tier_memories()
    return conn, counts


async def test_promotions_exclude_archived_and_alignment_runs():
    conn, counts = await _run([uuid4()])
    promotions = _updates(conn, 0) + _updates(conn, 1)
    assert len(promotions) == 2
    assert _updates(conn, 2) == []
    for call in promotions:
        assert "category IS DISTINCT FROM '_archived'" in call.args[0]

    alignment = [c for c in _updates(conn, 3) if "category = '_archived'" in c.args[0]]
    assert len(alignment) == 1
    assert "tier < 3" in alignment[0].args[0]
    assert "archived_aligned" in counts


async def test_promotions_skip_rows_that_would_be_demoted_again():
    conn, _ = await _run([uuid4()])
    for call in _updates(conn, 0) + _updates(conn, 1):
        assert "trust_score >= 0.30" in call.args[0]
        assert "superseded_by IS NULL" in call.args[0]
        assert "valid_to >= now()" in call.args[0]


async def test_each_batch_is_small_and_has_its_own_transaction_with_limits():
    ids = [uuid4() for _ in range(queries.TIER_BATCH * 2 + 1)]
    conn, _ = await _run(ids)
    batches = [c.args[-1] for c in _updates(conn, 1)]
    assert [len(b) for b in batches] == [queries.TIER_BATCH, queries.TIER_BATCH, 1]
    assert sum(batches, []) == ids
    statements = [c.args[0] for c in conn.execute.call_args_list]
    writes = [s for s in statements if "SET tier" in s]
    assert all("SKIP LOCKED" in s for s in writes)
    assert conn.transaction.call_count == len(writes)
    assert sum("lock_timeout" in s for s in statements) == len(writes)
    assert sum("statement_timeout" in s for s in statements) == len(writes)


async def test_a_batch_that_hits_the_limit_does_not_stop_the_run():
    pool, conn = _mock_pool([uuid4()])

    async def execute(sql, *args):
        if "SET tier = 1 " in sql:
            raise asyncpg.QueryCanceledError("statement timeout")
        return "UPDATE 1"

    conn.execute = AsyncMock(side_effect=execute)
    with patch.object(queries, "get_pool", AsyncMock(return_value=pool)):
        counts = await queries.auto_tier_memories()
    assert counts["promoted_to_1"] == 0
    assert counts["archived_aligned"] == 1
    assert counts["left_over"] == 1


async def test_run_stops_at_the_time_budget(monkeypatch):
    monkeypatch.setattr(queries, "TIER_RUN_SECONDS", -1)
    conn, counts = await _run([uuid4()])
    assert not [c for c in conn.execute.call_args_list if "SET tier" in c.args[0]]
    assert counts["left_over"] > 0


async def test_a_long_rule_leaves_time_for_every_other_rule(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(queries.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(queries, "TIER_RUN_SECONDS", 600)
    pool, conn = _mock_pool([uuid4() for _ in range(queries.TIER_BATCH * 1000)])

    async def execute(sql, *args):
        if "SET tier" in sql:
            clock[0] += 10
        return "UPDATE 1"

    conn.execute = AsyncMock(side_effect=execute)
    with patch.object(queries, "get_pool", AsyncMock(return_value=pool)):
        counts = await queries.auto_tier_memories()
    assert all(counts[rule] > 0 for rule in counts if rule != "left_over")
    assert clock[0] <= 600 + 10 * len(counts)


async def test_reads_count_once_per_hour_and_never_wait():
    conn = AsyncMock()
    ids = [uuid4()]
    await queries.touch_memories(conn, ids)
    sql, passed = conn.execute.call_args.args
    assert "interval '1 hour'" in sql and "SKIP LOCKED" in sql
    assert passed == ids
