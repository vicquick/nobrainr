"""Startup must not rebuild an index that already exists.

On 2026-12-24 a restart dropped and recreated idx_memories_content_fts inside
the schema transaction. memories stayed exclusively locked for the whole build
and the fleet had no memory and no messages until it finished.
"""

import os
import re
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from nobrainr.db import schema
from nobrainr.db.schema import SCHEMA_SQL

_SQL = re.sub(r"--[^\n]*", "", SCHEMA_SQL)


def test_no_index_is_dropped_unconditionally_and_created_again():
    outside_do = re.sub(r"DO \$\$.*?END \$\$;", "", _SQL, flags=re.S)
    dropped = set(re.findall(r"DROP INDEX (?:IF EXISTS )?(\w+)", outside_do))
    created = set(re.findall(r"CREATE (?:UNIQUE )?INDEX (?:IF NOT EXISTS )?(\w+)", _SQL))
    assert "idx_memories_content_fts" in created
    assert dropped & created == set()


def test_old_fts_index_without_fts_context_is_still_replaced():
    block = next(b for b in re.findall(r"DO \$\$.*?END \$\$;", _SQL, flags=re.S) if "idx_memories_content_fts" in b)
    assert "position('fts_context' IN indexdef) = 0" in block
    assert _SQL.index(block) < _SQL.index("CREATE INDEX IF NOT EXISTS idx_memories_content_fts")


def _pool(digest, fail=0):
    conn = AsyncMock()
    conn.fetchval = AsyncMock(return_value=digest)
    fails = [fail]

    async def execute(sql, *args):
        if sql == SCHEMA_SQL and fails[0]:
            fails[0] -= 1
            raise asyncpg.LockNotAvailableError("lock timeout")

    conn.execute = AsyncMock(side_effect=execute)
    tx = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    conn.transaction = MagicMock(return_value=tx)
    pool = MagicMock()
    pool.acquire.return_value = MagicMock(__aenter__=AsyncMock(return_value=conn), __aexit__=AsyncMock(return_value=False))
    return pool, conn


async def _start(monkeypatch, digest, fail=0):
    monkeypatch.setattr("nobrainr.services.projects.ensure_seed", AsyncMock())
    monkeypatch.setattr(schema, "SCHEMA_LOCK_PAUSE_S", 0)
    pool, conn = _pool(digest, fail)
    applied = await schema.init_schema(pool)
    return applied, [c.args[0] for c in conn.execute.call_args_list].count(SCHEMA_SQL)


async def test_unchanged_schema_is_not_replayed(monkeypatch):
    assert await _start(monkeypatch, schema.SCHEMA_DIGEST) == (False, 0)


async def test_changed_schema_is_applied_once(monkeypatch):
    assert await _start(monkeypatch, "old") == (True, 1)


async def test_busy_lock_is_retried(monkeypatch):
    assert await _start(monkeypatch, None, fail=2) == (True, 3)


@pytest.mark.skipif(not os.environ.get("NOBRAINR_TEST_PG"), reason="needs a throwaway Postgres (CI)")
async def test_real_postgres_builds_from_nothing_and_second_start_keeps_the_index():
    pool = await asyncpg.create_pool(os.environ["NOBRAINR_TEST_PG"], min_size=1, max_size=2)
    try:
        await pool.execute("DROP SCHEMA public CASCADE")
        await pool.execute("CREATE SCHEMA public")
        assert await schema.init_schema(pool) is True
        before = await pool.fetchval("SELECT 'idx_memories_content_fts'::regclass::oid")
        assert await schema.init_schema(pool) is False
        await pool.execute("UPDATE schema_state SET digest = 'old'")
        assert await schema.init_schema(pool) is True
        assert await pool.fetchval("SELECT 'idx_memories_content_fts'::regclass::oid") == before
    finally:
        await pool.close()
