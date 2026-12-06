"""MCP-Werkzeuge nehmen Aliasnamen an (nobrainr#198, Retro 06.12.2026 #9).

18 Fehlrufe in einem Tag: memory_get mit ``id`` (8×), session_brief ohne ``task`` (6×),
decision_store ohne ``scope`` (3×), error_store mit ``signature`` (1×). Aliasnamen gelten;
Alias + Original mit verschiedenen Werten ist ein klarer Fehler, nie geraten.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from nobrainr.mcp import server

MID = "01a24996-c946-79e8-b478-52d947677cca"
FEHLER = dict(root_cause="r", fix="f", prevention="p")


def _lane():
    store = AsyncMock(return_value={"id": "m-1", "status": "stored"})
    return (
        patch.object(server, "store_memory_with_extraction", store),
        patch.object(server.queries, "find_recent_memory_by_content", AsyncMock(return_value=None)),
        patch("nobrainr.db.write_queue.enqueue_memory_write", AsyncMock()),
        store,
    )


# ── memory_get: id → memory_id ──────────────────────────────────────────
async def test_memory_get_nimmt_id_als_alias():
    with patch.object(server.queries, "get_memory", AsyncMock(return_value={"id": MID})) as get:
        out = await server.memory_get(id=MID)
    assert out == {"id": MID}
    get.assert_awaited_once_with(MID)


async def test_memory_get_original_bleibt():
    with patch.object(server.queries, "get_memory", AsyncMock(return_value={"id": MID})) as get:
        await server.memory_get(memory_id=MID)
    get.assert_awaited_once_with(MID)


async def test_memory_get_alias_und_original_gleich_ist_ok():
    with patch.object(server.queries, "get_memory", AsyncMock(return_value={"id": MID})) as get:
        await server.memory_get(memory_id=MID, id=MID)
    get.assert_awaited_once_with(MID)


async def test_memory_get_doppelangabe_verschieden_ist_fehler():
    with patch.object(server.queries, "get_memory", AsyncMock()) as get:
        out = await server.memory_get(memory_id=MID, id="01a24996-0000-79e8-b478-52d947677cca")
    assert "error" in out and "id" in out["error"]
    get.assert_not_awaited()


async def test_memory_get_ohne_id_ist_fehler():
    out = await server.memory_get()
    assert "error" in out


# ── error_store: signature → error_signature ────────────────────────────
async def test_error_store_nimmt_signature_als_alias():
    p1, p2, p3, store = _lane()
    with p1, p2, p3:
        out = await server.error_store(signature="TypeError: x", **FEHLER)
    assert out["status"] == "stored"
    assert store.await_args.kwargs["metadata"]["error_signature"] == "TypeError: x"


async def test_error_store_original_bleibt():
    p1, p2, p3, store = _lane()
    with p1, p2, p3:
        out = await server.error_store(error_signature="TypeError: y", **FEHLER)
    assert out["status"] == "stored"
    assert store.await_args.kwargs["metadata"]["error_signature"] == "TypeError: y"


async def test_error_store_doppelangabe_verschieden_ist_fehler():
    p1, p2, p3, store = _lane()
    with p1, p2, p3:
        out = await server.error_store(error_signature="a", signature="b", **FEHLER)
    assert "error" in out and "signature" in out["error"]
    store.assert_not_awaited()


async def test_error_store_ohne_signatur_ist_fehler():
    p1, p2, p3, store = _lane()
    with p1, p2, p3:
        out = await server.error_store(**FEHLER)
    assert "error" in out
    store.assert_not_awaited()


# ── decision_store: scope optional, Vorgabe global ───────────────────────
async def test_decision_store_ohne_scope_nimmt_global():
    p1, p2, p3, store = _lane()
    with p1, p2, p3:
        out = await server.decision_store(decision="Aliasnamen im MCP-Server annehmen", rationale="18 Fehlrufe an einem Tag mit falschen Feldnamen")
    assert out.get("scope") == "global", out
    assert "DECISION (global)" in store.await_args.kwargs["content"]


async def test_decision_store_mit_scope_bleibt():
    p1, p2, p3, store = _lane()
    with p1, p2, p3:
        out = await server.decision_store(scope="nobrainr/mcp", decision="Aliasnamen im MCP-Server annehmen", rationale="18 Fehlrufe an einem Tag mit falschen Feldnamen")
    assert out.get("scope") == "nobrainr/mcp", out


# ── session_brief: task optional ─────────────────────────────────────────
def _pool(rows):
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=rows)

    @asynccontextmanager
    async def acquire():
        yield conn

    pool = MagicMock()
    pool.acquire = acquire
    return pool, conn


ZEILE = {"title": "t", "body": "b", "subject_type": "s", "subject_key": "k", "trust_score": 0.9,
         "built_at": "2026-12-06", "published_accuracy": None, "score": 1.0}


async def test_session_brief_ohne_task_liefert_neueste_karten():
    pool, conn = _pool([ZEILE])
    with patch("nobrainr.db.pool.get_pool", AsyncMock(return_value=pool)):
        out = await server.session_brief()
    assert out["count"] == 1 and "hinweis" in out
    sql = conn.fetch.await_args.args[0]
    assert "ORDER BY built_at DESC" in sql


async def test_session_brief_mit_task_unveraendert():
    pool, conn = _pool([ZEILE])
    with patch("nobrainr.db.pool.get_pool", AsyncMock(return_value=pool)):
        out = await server.session_brief(task="tor 10")
    assert out["count"] == 1 and "hinweis" not in out
    assert conn.fetch.await_args.args[1] == "tor 10"
