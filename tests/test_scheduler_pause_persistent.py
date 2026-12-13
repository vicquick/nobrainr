"""The pause of the LLM jobs survives a restart.

On 2026-12-13 a deploy silently dropped the pause: 63 background jobs ran in the
middle of a CI crunch, because the flag lived only in memory.
"""

import json
from contextlib import asynccontextmanager

import pytest

from nobrainr import scheduler as sched_mod
from nobrainr.dashboard import api


class FakeDb:
    """Just enough of a pool to hold the scheduler_state row."""

    def __init__(self, value=None, broken=False):
        self.value, self.broken = value, broken

    @asynccontextmanager
    async def acquire(self):
        if self.broken:
            raise OSError("db down")
        yield self

    async def execute(self, sql, *args):
        assert "scheduler_state" in sql
        self.value = args[0]

    async def fetchval(self, sql, *args):
        assert "scheduler_state" in sql
        return self.value


def _use(monkeypatch, db):
    async def get_pool():
        return db

    monkeypatch.setattr(sched_mod.queries, "get_pool", get_pool)


@pytest.fixture
def running(monkeypatch):
    s = sched_mod.Scheduler()
    s._running = True
    monkeypatch.setattr(sched_mod, "scheduler", s)
    return s


async def _call(endpoint):
    return json.loads((await endpoint(None)).body)


async def test_pause_survives_a_restart(monkeypatch, running):
    _use(monkeypatch, FakeDb())
    assert (await _call(api.api_scheduler_pause))["ok"]

    after_restart = sched_mod.Scheduler()
    await after_restart.load_pause()
    assert after_restart._llm_jobs_paused is True


async def test_resume_survives_a_restart(monkeypatch, running):
    _use(monkeypatch, FakeDb(value=True))
    running._llm_jobs_paused = True
    assert (await _call(api.api_scheduler_resume))["ok"]

    after_restart = sched_mod.Scheduler()
    await after_restart.load_pause()
    assert after_restart._llm_jobs_paused is False


async def test_never_paused_starts_running(monkeypatch):
    _use(monkeypatch, FakeDb())
    s = sched_mod.Scheduler()
    await s.load_pause()
    assert s._llm_jobs_paused is False


async def test_pause_works_without_db_and_says_it_is_not_saved(monkeypatch, running):
    _use(monkeypatch, FakeDb(broken=True))
    answer = await _call(api.api_scheduler_pause)
    assert running._llm_jobs_paused is True
    assert answer["ok"] and answer["saved"] is False


async def test_repeated_pause_saves_again(monkeypatch, running):
    # A pause that could not be saved the first time must be repairable.
    db = FakeDb()
    _use(monkeypatch, db)
    running._llm_jobs_paused = True
    answer = await _call(api.api_scheduler_pause)
    assert answer["saved"] is True and db.value is True


async def test_unreadable_state_does_not_stop_the_start(monkeypatch):
    _use(monkeypatch, FakeDb(broken=True))
    s = sched_mod.Scheduler()
    await s.load_pause()
    assert s._llm_jobs_paused is False
