"""msg_send never waits on a starved embedder (12.12.2026).

The CPU embedder starved under CI load and every agent message hung 60-400 s,
because the write path awaited embed_text() without limit. Since 24.12.2026
messages are RECORD_ONLY: stored without a vector, at once. embed_budget_s
stays for callers that want a vector but must not wait for it.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


async def _hang(_text: str) -> list[float]:
    await asyncio.sleep(3600)
    return [0.0]


@pytest.mark.asyncio
async def test_budget_exceeded_stores_without_vector_fast():
    from nobrainr.services import memory

    store = AsyncMock(return_value={"id": "m1", "created_at": "2026-12-12T15:00:00"})
    with patch.object(memory, "embed_text", _hang), patch.object(memory.queries, "store_memory", store):
        t0 = time.monotonic()
        out = await memory.store_memory_with_extraction(
            content="hallo", category="agent-comm", tags=["agent-msg", "to:cto"],
            skip_dedup=True, defer_extraction=True, embed_budget_s=0.05,
        )
        took = time.monotonic() - t0
    assert took < 1.0
    assert out["status"] == "stored" and out["id"] == "m1"
    assert store.await_args.kwargs["embedding"] is None


@pytest.mark.asyncio
async def test_embed_error_within_budget_also_stores():
    from nobrainr.services import memory

    store = AsyncMock(return_value={"id": "m2", "created_at": "x"})
    boom = AsyncMock(side_effect=ConnectionError("embed down"))
    with patch.object(memory, "embed_text", boom), patch.object(memory.queries, "store_memory", store):
        out = await memory.store_memory_with_extraction(
            content="hallo", category="agent-comm", skip_dedup=True, defer_extraction=True, embed_budget_s=2.0,
        )
    assert out["status"] == "stored"
    assert store.await_args.kwargs["embedding"] is None


@pytest.mark.asyncio
async def test_fast_embed_keeps_vector():
    from nobrainr.services import memory

    store = AsyncMock(return_value={"id": "m3", "created_at": "x"})
    with patch.object(memory, "embed_text", AsyncMock(return_value=[0.1, 0.2])), \
            patch.object(memory.queries, "store_memory", store):
        await memory.store_memory_with_extraction(
            content="hallo", category="agent-comm", skip_dedup=True, defer_extraction=True, embed_budget_s=2.0,
        )
    assert store.await_args.kwargs["embedding"] == [0.1, 0.2]


@pytest.mark.asyncio
async def test_without_budget_errors_still_raise():
    """Other callers keep the old contract: no budget, no silent NULL vector."""
    from nobrainr.services import memory

    store = AsyncMock()
    with patch.object(memory, "embed_text", AsyncMock(side_effect=ConnectionError("x"))), \
            patch.object(memory.queries, "store_memory", store), pytest.raises(ConnectionError):
        await memory.store_memory_with_extraction(content="hallo", skip_dedup=True, defer_extraction=True)
    store.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_message_stores_record_only():
    from nobrainr.services import comms

    captured = {}

    async def fake_store(**kw):
        captured.update(kw)
        return {"status": "stored", "id": "00000000-0000-0000-0000-000000000001"}

    class _Conn:
        async def execute(self, *a, **k):
            return None

    class _Acq:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *a):
            return False

    class _Pool:
        def acquire(self):
            return _Acq()

    with patch("nobrainr.services.memory.store_memory_with_extraction", fake_store), \
            patch.object(comms.db_pool, "get_pool", AsyncMock(return_value=_Pool())):
        out = await comms.send_message(from_agent="bimavo-vpsfixer", to=["bimavo-cto"], subject="Probe", body="Probe-Nachricht")
    assert "error" not in out, out
    assert captured["record_only"] is True


async def test_record_only_touches_no_model_and_starts_cold():
    from nobrainr.services import memory

    embed = AsyncMock(side_effect=AssertionError("no embedding for messages"))
    extract = MagicMock(side_effect=AssertionError("no extraction for messages"))
    store = AsyncMock(return_value={"id": "m4", "created_at": "x"})
    with patch.object(memory, "embed_text", embed), patch.object(memory, "_schedule_extraction", extract), \
            patch.object(memory.queries, "store_memory", store):
        out = await memory.store_memory_with_extraction(content="hallo", category="agent-comm", record_only=True)
    assert out == {"status": "stored", "id": "m4", "created_at": "x"}
    assert store.await_args.kwargs["embedding"] is None and store.await_args.kwargs["record_only"] is True


def test_hits_without_a_vector_survive_the_similarity_floor():
    from nobrainr.db.queries import _drop_weak

    rows = [{"id": 1, "similarity": 0.8}, {"id": 2, "similarity": 0.3}, {"id": 3, "similarity": None}]
    assert [(r["id"], r["similarity"]) for r in _drop_weak(rows)] == [(1, 0.8), (3, 0.0)]
    assert _drop_weak([]) == []


def test_inbox_and_get_do_not_need_a_vector():
    """A message stored without embedding must still be found by inbox (tags) and get (id)."""
    from nobrainr.db import queries
    from nobrainr.services import comms

    inbox_sql = inspect.getsource(comms.fetch_agent_inbox)
    assert "embedding" not in inbox_sql
    assert "tags && $1::text[]" in inbox_sql
    get_sql = inspect.getsource(queries.get_memory)
    assert "FROM memories WHERE id = $1" in get_sql
    assert "embedding IS NOT NULL" not in get_sql


def test_store_memory_accepts_none_embedding():
    from nobrainr.db import queries

    src = inspect.getsource(queries.store_memory)
    assert "if embedding is not None else None" in src


def test_backfill_job_is_not_llm_and_registered():
    from nobrainr import scheduler

    spec = scheduler.JOB_SPECS_BY_NAME["memory_embedding_backfill"]
    assert spec.kind != "llm"
    assert spec.configured_interval_hours() <= 0.25


class _FakeConn:
    def __init__(self, rows, pending_after):
        self.rows = rows
        self.pending_after = pending_after
        self.executed: list[tuple] = []
        self.fetch_sql = ""

    async def fetch(self, sql, *args):
        self.fetch_sql = sql
        return self.rows

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    async def fetchval(self, sql, *args):
        return self.pending_after


class _FakePool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _A:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *a):
                return False

        return _A()


@pytest.mark.asyncio
async def test_backfill_embeds_counts_failures_and_reports_pending():
    from nobrainr.jobs import maintenance

    rows = [
        {"id": "a", "content": "eins", "fts_context": "ctx", "category": "agent-comm", "tags": ["agent-msg"]},
        {"id": "b", "content": "zwei", "fts_context": None, "category": "agent-comm", "tags": []},
    ]
    conn = _FakeConn(rows, pending_after=1)
    seen = []

    async def embed(text):
        seen.append(text)
        if "zwei" in text:
            raise ConnectionError("down")
        return [0.5, 0.5]

    with patch.object(maintenance, "get_pool", AsyncMock(return_value=_FakePool(conn))), \
            patch.object(maintenance, "embed_text", embed):
        out = await maintenance.memory_embedding_backfill()

    assert out["embedded"] == 1 and out["failed"] == 1 and out["pending"] == 1
    # same input the write path would have built
    assert seen[0] == "ctx. agent-comm. agent-msg. eins"
    sqls = " ".join(s for s, _ in conn.executed)
    assert "SET embedding = $2" in sqls and "AND embedding IS NULL" in sqls
    assert "embed_attempts" in sqls  # failure counted, row kept (never deleted)
    assert "DELETE" not in sqls
    # cto 12.12.: rows failing again and again go to the back of the batch
    assert "embed_attempts')::int, 0) >= 5, created_at" in conn.fetch_sql
