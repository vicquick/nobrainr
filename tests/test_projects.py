"""Behaviour of the project resolver (services/projects.py) and the search filter."""

from __future__ import annotations

import pytest

from nobrainr.db import queries
from nobrainr.services import projects as P


def _reg() -> P.Registry:
    costing = P.Project(id="p-cost", canonical="bim-costing", aliases=("bim_costing", "BIM Costing"),
                        status="abgeloest")
    bimavo = P.Project(id="p-bim", canonical="bimavo", aliases=("BIM-AVO", "bimavo-wt"),
                       repos=("vicquick/bimavo",), predecessor_id="p-cost")
    nob = P.Project(id="p-nob", canonical="nobrainr", repos=("vicquick/nobrainr",))
    qgis = P.Project(id="p-qgis", canonical="qgis", aliases=("qgis-web", "qgis-server"))
    return P.Registry([costing, bimavo, nob, qgis])


def _canon(p: P.Project | None) -> str | None:
    return p.canonical if p else None


@pytest.mark.parametrize(
    ("hints", "want"),
    [
        ({"project": "BIM-AVO"}, "bimavo"),
        ({"project": "project:qgis-web"}, "qgis"),
        ({"project": "bimavo-cto"}, "bimavo"),  # role -> its project
        ({"project": "/opt/nobrainr-wt-cli/src"}, "nobrainr"),  # path, deepest segment
        ({"project": "/opt/bimavo-wt/sweep-ops"}, "bimavo"),
        ({"project": "irgendwas"}, None),
        ({"tags": ["docker", "bimavo", "ci"]}, "bimavo"),
        ({"tags": ["repo:nobrainr"]}, "nobrainr"),
        ({"tags": ["qgis", "nobrainr", "qgis-server"]}, "qgis"),  # most hits
        ({"tags": ["nobrainr", "qgis"]}, "nobrainr"),  # tie -> first tag
        ({"tags": ["bimavo-cto"]}, None),  # tags must be exact aliases, a role tag is not the project
        ({"cwd": "/opt/fleet-ops"}, None),
        ({"cwd": "/opt/nobrainr"}, "nobrainr"),
        ({"source_machine": "bimavo-redteam"}, "bimavo"),
        ({"source_machine": "bimavo-cto-g"}, "bimavo"),
        ({"source_machine": "bimavo"}, None),  # the host, not the project
        ({"source_machine": "chatgpt"}, None),
        ({"source_machine": "workserver"}, None),
        ({"tags": ["stt"], "source_machine": "bimavo-cto"}, "bimavo"),  # role beats a bare tag
        ({"tags": ["project:nobrainr"], "source_machine": "bimavo-cto"}, "nobrainr"),  # marked tag beats role
        ({"tags": ["qgis"], "cwd": "/opt/nobrainr"}, "nobrainr"),  # cwd beats a bare tag
        ({"tags": ["qgis"], "source_machine": "bimavo"}, "qgis"),  # host says nothing -> bare tag
        ({"project": 123, "cwd": ["x"], "source_machine": 7, "tags": "bimavo"}, None),  # wrong types ignored
        ({"tags": [None, 5, "nobrainr"]}, "nobrainr"),
        ({"cwd": "/opt/nobrainr-wt-x", "source_machine": "bimavo-cto"}, "nobrainr"),  # cwd beats role
        ({"project": "qgis", "tags": ["bimavo"]}, "qgis"),  # explicit beats tags
    ],
)
def test_resolve(hints: dict, want: str | None) -> None:
    assert _canon(P.resolve(_reg(), **hints)) == want


def test_lineage_includes_predecessor_and_is_loop_safe() -> None:
    reg = _reg()
    assert reg.lineage(reg.exact("bimavo")) == ["p-bim", "p-cost"]
    loop = P.Registry([P.Project(id="a", canonical="a", predecessor_id="b"),
                       P.Project(id="b", canonical="b", predecessor_id="a")])
    assert loop.lineage(loop.exact("a")) == ["a", "b"]


@pytest.mark.parametrize(
    ("name", "etype", "want"),
    [
        ("BIM-AVO", "project", "bimavo"),
        ("Bimavo", "service", "bimavo"),
        ("BIM Costing", "project", "bim-costing"),
        ("bimavo", "organization", None),  # roles are typed organization/person
        ("bimavo", "person", None),
        ("docker", "technology", None),
        ("qgis-web", "project", None),  # tags/search yes, but upstream-ish names never fold
    ],
)
def test_entity_project(name: str, etype: str, want: str | None) -> None:
    assert _canon(P.entity_project(_reg(), name, etype)) == want


def test_seed_predecessors_name_known_projects() -> None:
    names = {c for c, *_ in P.SEED}
    for _c, _a, _r, _s, pred in P.SEED:
        assert pred is None or pred in names
    owner: dict[str, str] = {}
    for c, aliases, *_ in P.SEED:
        for x in (c, *aliases):
            assert owner.setdefault(P.norm(x), c) == c, f"{x!r} names two projects"


def test_filter_clause_keeps_unassigned_rows() -> None:
    sql, params, nxt = queries._build_filter_clause(3, None, None, None, None, project_ids=["p-bim", "p-cost"])
    assert "project_id IS NULL OR project_id = ANY($3::uuid[])" in sql
    assert params == [["p-bim", "p-cost"]]
    assert nxt == 4
    sql, params, _ = queries._build_filter_clause(3, None, None, None, None)
    assert "project_id" not in sql and params == []


async def test_filter_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(force: bool = False) -> P.Registry:
        return _reg()

    monkeypatch.setattr(P, "load_registry", fake_load)
    assert await P.filter_ids(None) is None
    assert await P.filter_ids("  ") is None
    assert await P.filter_ids("unbekannt") is None  # unknown hint filters nothing
    assert await P.filter_ids("bimavo-ceo") == ["p-bim", "p-cost"]
    assert await P.filter_ids("qgis") == ["p-qgis"]


async def test_resolve_id_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(force: bool = False) -> P.Registry:
        raise RuntimeError("db down")

    monkeypatch.setattr(P, "load_registry", broken)
    assert await P.resolve_id(tags=["bimavo"]) is None


async def test_resolve_id_survives_odd_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(force: bool = False) -> P.Registry:
        return _reg()

    monkeypatch.setattr(P, "load_registry", fake_load)
    # store_memory passes metadata["cwd"] / ["project"] through unchecked
    assert await P.resolve_id(project=123, tags=["x"], source_machine=None, cwd=123) is None
    assert await P.resolve_id(project=None, tags=None, source_machine="bimavo-cto", cwd={"a": 1}) == "p-bim"


async def test_filter_ids_unfiltered_when_registry_breaks(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(force: bool = False) -> P.Registry:
        raise RuntimeError("db down")

    monkeypatch.setattr(P, "load_registry", broken)
    assert await P.filter_ids("bimavo") is None


async def test_store_memory_never_fails_on_project_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    """store_memory resolves the project before the INSERT; odd metadata must not lose the write."""
    seen: dict = {}

    class _Conn:
        async def fetchrow(self, sql: str, *args):
            seen["project_id"] = args[14]  # $15
            from datetime import datetime, timezone
            return {"id": "m-1", "created_at": datetime(2026, 12, 12, tzinfo=timezone.utc)}

    class _Acq:
        async def __aenter__(self):
            return _Conn()

        async def __aexit__(self, *a):
            return False

    class _Pool:
        def acquire(self):
            return _Acq()

    async def fake_pool():
        return _Pool()

    async def fake_load(force: bool = False) -> P.Registry:
        return _reg()

    monkeypatch.setattr(queries, "get_pool", fake_pool)
    monkeypatch.setattr(queries, "publish", lambda *a, **k: None)
    monkeypatch.setattr(P, "load_registry", fake_load)
    res = await queries.store_memory("text", [0.0] * 4, source_machine="bimavo-cto",
                                     metadata={"cwd": 123, "project": ["x"]})
    assert res["id"] == "m-1"
    assert seen["project_id"] == "p-bim"


async def test_backfill_chunk_retries_deadlock(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-12: the 81k-row single transaction deadlocked against the live
    scheduler. Chunks run in their own short transaction and retry."""
    import asyncio

    import asyncpg

    calls: list[str] = []
    fail = {"n": 1}

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Conn:
        def transaction(self):
            return _Tx()

        async def execute(self, sql: str, *args):
            calls.append(sql.split()[0])
            if sql.startswith("UPDATE") and fail["n"]:
                fail["n"] -= 1
                raise asyncpg.exceptions.DeadlockDetectedError("deadlock detected")

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    await P._apply_chunk(_Conn(), [("m1", "p1"), ("m2", "p1")])
    assert calls.count("UPDATE") == 2  # first deadlocked, retry succeeded
    assert calls.count("INSERT") == 2  # backup repeated inside the retried tx
    assert calls[1] == "SELECT"  # rows locked in id order before the write


async def test_backfill_chunk_gives_up_after_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import asyncpg

    class _Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Conn:
        def transaction(self):
            return _Tx()

        async def execute(self, sql: str, *args):
            if sql.startswith("UPDATE"):
                raise asyncpg.exceptions.DeadlockDetectedError("deadlock detected")

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    with pytest.raises(asyncpg.exceptions.DeadlockDetectedError):
        await P._apply_chunk(_Conn(), [("m1", "p1")], tries=3)
