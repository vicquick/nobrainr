"""Daily dispatch uses persistent UTC reservations, independent of scheduler ticks."""

import asyncio
from contextlib import asynccontextmanager
from datetime import date, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from nobrainr import monitoring
from nobrainr.db import pool
from nobrainr.jobs import maintenance


class DigestDB:
    def __init__(self):
        self.today = date(2026, 12, 31)
        self.claims = []
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self, *, isolation):
        assert isolation == "read_committed"
        try:
            yield
        finally:
            self.lock.release()

    async def execute(self, sql):
        assert "pg_advisory_xact_lock" in sql
        await self.lock.acquire()

    async def fetchval(self, sql, *args):
        if "stale_memories" in sql:
            return 0
        assert "INSERT INTO scheduler_runs" in sql and "NOT EXISTS" in sql
        assert "knowledge_digest_claim" in sql and "'UTC'" in sql
        assert self.lock.locked()
        (force,) = args
        if not force and self.today in self.claims:
            return None
        await asyncio.sleep(0)
        self.claims.append(self.today)
        return self.today

    async def fetch(self, sql):
        return []

    async def fetchrow(self, sql):
        if "extr_pending" in sql:
            return dict(extr_pending=0, unscored=0, conv_unembedded=0, total=0)


@pytest.fixture
def digest(monkeypatch):
    db = DigestDB()
    smtp = Mock()
    monkeypatch.setattr(pool, "get_pool", AsyncMock(return_value=db))
    monkeypatch.setattr(monitoring, "_send_smtp", smtp)
    monkeypatch.setattr(monitoring.settings, "monitoring_email_enabled", True)
    monkeypatch.setattr(monitoring.settings, "monitoring_smtp_host", "mail.example.org")
    monkeypatch.setattr(monitoring.settings, "monitoring_smtp_to", "reader@example.org")
    return db, smtp


async def test_restart_same_day_then_next_utc_day(digest, monkeypatch):
    db, smtp = digest
    assert (await monitoring.send_knowledge_digest())["status"] == "sent"
    assert "2026-12-31" in smtp.call_args.args[0]

    # Reconnect with only the committed rows surviving.
    fresh = DigestDB()
    fresh.claims = db.claims.copy()
    monkeypatch.setattr(pool, "get_pool", AsyncMock(return_value=fresh))
    assert (await monitoring.send_knowledge_digest())["skipped"] == "already_sent_today"
    smtp.assert_called_once()

    fresh.today += timedelta(days=1)
    assert (await monitoring.send_knowledge_digest())["status"] == "sent"
    assert "2027-01-01" in smtp.call_args.args[0]
    assert smtp.call_count == 2


async def test_force_bypasses_daily_guard_only(digest):
    _, smtp = digest
    assert (await maintenance.send_knowledge_digest())["status"] == "sent"
    assert (await maintenance.send_knowledge_digest(force=True))["status"] == "sent"
    assert (await maintenance.send_knowledge_digest())["status"] == "skipped"
    assert smtp.call_count == 2


async def test_concurrent_workers_send_once(digest):
    _, smtp = digest
    results = await asyncio.gather(*(monitoring.send_knowledge_digest() for _ in range(8)))
    assert [r["status"] for r in results].count("skipped") == 7
    smtp.assert_called_once()


async def test_uncertain_smtp_outcome_requires_manual_retry(digest):
    _, smtp = digest
    smtp.side_effect = TimeoutError("no acknowledgement")
    assert (await monitoring.send_knowledge_digest())["status"] == "error"
    assert (await monitoring.send_knowledge_digest())["skipped"] == "already_sent_today"
    smtp.assert_called_once()


async def test_disabled_email_never_claims_even_with_force(digest, monkeypatch):
    db, smtp = digest
    monkeypatch.setattr(monitoring.settings, "monitoring_email_enabled", False)
    assert (await monitoring.send_knowledge_digest(force=True))["reason"] == "email_disabled"
    assert not db.claims
    smtp.assert_not_called()


async def test_failed_query_leaves_day_available(digest, monkeypatch):
    db, smtp = digest
    with monkeypatch.context() as patch:
        patch.setattr(db, "fetch", AsyncMock(side_effect=OSError("query failed")))
        with pytest.raises(OSError, match="query failed"):
            await monitoring.send_knowledge_digest()
    assert not db.claims
    smtp.assert_not_called()
    assert (await monitoring.send_knowledge_digest())["status"] == "sent"
