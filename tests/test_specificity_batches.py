"""Specificity is written in small steps (2026-12-13: one UPDATE blocked writers for 49 minutes)."""

from contextlib import asynccontextmanager
from unittest.mock import patch

import asyncpg
import pytest

from nobrainr.db import queries


class FakeConn:
    def __init__(self, rows, fail_on=(), error=asyncpg.LockNotAvailableError):
        self.rows, self.fail_on, self.error = rows, set(fail_on), error
        self.updates, self.settings, self.in_tx = [], [], False

    async def fetchval(self, sql, *args):
        return 100

    async def fetch(self, sql, *args):
        assert "UPDATE" not in sql
        return self.rows

    @asynccontextmanager
    async def transaction(self):
        self.in_tx, self.settings = True, []
        try:
            yield
        finally:
            self.in_tx = False

    async def execute(self, sql, *args):
        if sql.startswith("SET LOCAL"):
            self.settings.append(sql)
            return "SET"
        assert self.in_tx, "every step needs its own transaction"
        assert any("lock_timeout" in s for s in self.settings)
        assert any("statement_timeout" in s for s in self.settings)
        self.updates.append(len(args[0]))
        if len(self.updates) in self.fail_on:
            raise self.error("blocked")
        return f"UPDATE {len(args[0])}"


async def _run(conn):
    class Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    async def get_pool():
        return Pool()

    with patch.object(queries, "get_pool", get_pool):
        return await queries.compute_entity_specificity()


def _rows(n):
    return [{"id": i, "new_spec": 1.0} for i in range(n)]


@pytest.mark.asyncio
async def test_writes_in_small_steps():
    conn = FakeConn(_rows(600))
    result = await _run(conn)
    assert conn.updates == [250, 250, 100]
    assert result["updated"] == 600 and result["skipped"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError, asyncpg.DeadlockDetectedError]
)
async def test_blocked_step_is_skipped_and_the_rest_continues(error, caplog):
    conn = FakeConn(_rows(600), fail_on=[2], error=error)
    with caplog.at_level("WARNING", logger="nobrainr"):
        result = await _run(conn)
    assert conn.updates == [250, 250, 100]
    assert result["updated"] == 350 and result["skipped"] == 250
    assert [r.levelname for r in caplog.records] == ["WARNING"]


@pytest.mark.asyncio
async def test_no_progress_at_all_is_an_error(caplog):
    conn = FakeConn(_rows(600), fail_on=[1, 2, 3])
    with caplog.at_level("WARNING", logger="nobrainr"):
        result = await _run(conn)
    assert result["updated"] == 0 and result["skipped"] == 600
    assert [r.levelname for r in caplog.records] == ["ERROR"]


@pytest.mark.asyncio
async def test_nothing_changed_writes_nothing():
    conn = FakeConn([])
    assert (await _run(conn))["updated"] == 0
    assert conn.updates == []
