"""The SQL the mocks cannot check, on a throwaway Postgres (CI sets NOBRAINR_TEST_PG)."""

import os
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from nobrainr.db import pool as db_pool
from nobrainr.db import queries, schema
from nobrainr.services import comms

pytestmark = pytest.mark.skipif(not os.environ.get("NOBRAINR_TEST_PG"), reason="needs a throwaway Postgres (CI)")

DIM = queries._cfg.embedding_dimensions


def _vec(axis: int) -> list[float]:
    return [1.0 if i == axis else 0.0 for i in range(DIM)]


@pytest.fixture
async def pool(monkeypatch):
    monkeypatch.setattr(db_pool.settings, "database_url", os.environ["NOBRAINR_TEST_PG"])
    monkeypatch.setattr(db_pool, "_pool", None)
    raw = await asyncpg.connect(os.environ["NOBRAINR_TEST_PG"])
    await raw.execute("CREATE EXTENSION IF NOT EXISTS vector")
    await raw.close()
    p = await db_pool.get_pool()
    await schema.init_schema(p)
    await p.execute("TRUNCATE memories CASCADE")
    yield p
    await db_pool.close_pool()


async def _store(text: str, axis: int = 0, **kw) -> str:
    return (await queries.store_memory(text, _vec(axis), **kw))["id"]


async def test_message_is_delivered_and_found_by_words_but_is_no_knowledge(pool):
    sent = await comms.send_message(to="agent-b", subject="Deploy", body="Zug Waldmeister fertig", from_agent="agent-a")
    row = await pool.fetchrow("SELECT * FROM memories WHERE id = $1::uuid", sent["memory_id"])
    assert row["embedding"] is None and row["tier"] == 3 and row["extraction_status"] == queries.RECORD_ONLY

    inbox = await comms.get_inbox("agent-b")
    assert [m["memory_id"] for m in inbox["messages"]] == [sent["memory_id"]]

    hits = await queries.search_memories(
        embedding=_vec(0), text_query="Waldmeister", threshold=0.0, include_cold=True, category="agent-comm",
    )
    assert [str(h["id"]) for h in hits] == [sent["memory_id"]]
    assert await queries.get_unextracted_memories(10) == []
    assert await queries.get_unscored_memories(10) == []


async def test_search_returns_the_source_and_skips_superseded_rows(pool):
    keep = await _store("Traefik beendet TLS", 1, source_ref="chat#1")
    gone = await _store("Traefik beendet TLS nicht", 1)
    await queries.supersede_memory(gone, keep, reason="test")
    hits = await queries.search_memories(embedding=_vec(1), text_query="Traefik", threshold=0.0)
    assert [(str(h["id"]), h["source_ref"]) for h in hits] == [(keep, "chat#1")]


async def test_scores_do_not_touch_the_vector_indexes_or_updated_at(pool):
    for i in range(20):
        await _store(f"Eintrag {i}", i)
    await pool.execute("VACUUM memories")
    before = await pool.fetchval("SELECT max(updated_at) FROM memories")
    assert await queries.recompute_trust() == 20
    assert await queries.recompute_trust() == 0
    assert await queries.recompute_importance() == 20
    assert await pool.fetchval("SELECT max(updated_at) FROM memories") == before
    assert await pool.fetchval("SELECT count(*) FROM memories WHERE trust_score BETWEEN 0 AND 1") == 20
    indexed = await pool.fetchval(
        "SELECT count(*) FROM pg_indexes WHERE tablename = 'memories'"
        " AND indexdef ~ '(trust_score|importance|stability|access_count|last_accessed_at)'"
    )
    assert indexed == 0


async def test_updated_at_moves_when_the_content_changes(pool):
    mid = await _store("alt")
    before = await pool.fetchval("SELECT updated_at FROM memories")
    await queries.update_memory(mid, content="neu", embedding=_vec(2))
    assert await pool.fetchval("SELECT updated_at FROM memories") > before


async def test_feedback_survives_the_next_importance_run(pool):
    good, bad = await _store("gut", 1), await _store("schlecht", 2)
    for mid, votes in ((good, [True] * 5 + [False]), (bad, [False] * 6)):
        await pool.executemany(
            "INSERT INTO memory_outcomes (memory_id, was_useful) VALUES ($1::uuid, $2)", [(mid, v) for v in votes]
        )
    await queries.recompute_importance()
    await queries.recompute_importance()
    value = {str(r["id"]): r["importance"] for r in await pool.fetch("SELECT id, importance FROM memories")}
    assert value[good] - value[bad] == pytest.approx(0.2 * 5 / 6, abs=1e-3)


async def test_tier_rules_agree_with_each_other(pool):
    outdated, hot, message = await _store("abgelaufen"), await _store("gelesen", 1), await _store("Post", 2)
    past = datetime.now(timezone.utc) - timedelta(days=1)
    await pool.execute("UPDATE memories SET valid_to = $1, last_accessed_at = now() WHERE id = $2::uuid", past, outdated)
    await pool.execute("UPDATE memories SET last_accessed_at = now() WHERE id = $1::uuid", hot)
    await pool.execute(
        "UPDATE memories SET category = 'agent-comm', tier = 3, last_accessed_at = now() WHERE id = $1::uuid", message
    )
    first = await queries.auto_tier_memories()
    tiers = {str(r["id"]): r["tier"] for r in await pool.fetch("SELECT id, tier FROM memories")}
    assert tiers == {outdated: 3, hot: 2, message: 3}
    assert first["left_over"] == 0
    second = await queries.auto_tier_memories()
    assert not any(second.values())


async def test_reinforcement_reads_the_search_log(pool):
    mid = await _store("oft gefunden")
    await pool.execute("UPDATE memories SET stability = 0.5")
    await pool.execute(
        "INSERT INTO search_traces (trace_id, query, top_ids, quality_tier, result_count)"
        " VALUES (uuidv7(), 'q', ARRAY[$1::uuid], 'A', 1)",
        mid,
    )
    assert await queries.reinforce_stability_from_traces() == 1
    assert await pool.fetchval("SELECT stability FROM memories") == pytest.approx(0.55)
    assert await queries.decay_stability() == 0


async def test_project_page_is_built_from_its_own_notes_and_served_first(pool, monkeypatch):
    from nobrainr.jobs import verification
    from nobrainr.services import projects, retrieval

    await pool.execute("DELETE FROM context_cards")
    await pool.execute("UPDATE projects SET status = 'test' WHERE canonical <> 'nobrainr'")
    pid = await pool.fetchval("SELECT id FROM projects WHERE canonical = 'nobrainr'")
    monkeypatch.setattr(projects, "_cache", None, raising=False)
    for i in range(4):
        await _store(f"Entscheid {i}", i, category="decision")
    await pool.execute("UPDATE memories SET project_id = $1, trust_score = 0.8", pid)
    await _store("fremder Entscheid", 9, category="decision")

    seen = []

    async def chat(**kw):
        seen.append(kw["user"])
        return {"title": "nobrainr", "brief": "Stand des Projekts, dicht und aktuell beschrieben."}

    async def nothing():
        return None

    monkeypatch.setattr(verification, "ollama_chat", chat)
    monkeypatch.setattr(verification, "_yield_to_live_requests", nothing)
    try:
        assert (await verification.card_builder())["built"] == 1
        assert "Entscheid 3" in seen[0] and "fremder" not in seen[0]
        assert (await verification.card_builder())["skipped_unchanged"] == 1
        brief = await retrieval.get_session_brief(task="etwas anderes", project="nobrainr")
        assert brief["cards"][0]["subject"] == "nobrainr"
    finally:
        await pool.execute("UPDATE projects SET status = 'aktiv' WHERE status = 'test'")


async def test_cross_machine_clusters_name_their_sources(pool):
    ids = [await _store("Notiz A", 1, source_machine="a"), await _store("Notiz B", 2, source_machine="b")]
    await pool.execute("DELETE FROM entities")
    eid = await pool.fetchval(
        "INSERT INTO entities (name, entity_type, canonical_name) VALUES ('X', 'service', 'x') RETURNING id"
    )
    for mid in ids:
        await pool.execute("INSERT INTO entity_memories (memory_id, entity_id) VALUES ($1::uuid, $2)", mid, eid)
    await pool.execute("UPDATE memories SET category = 'insight'")
    cluster = (await queries.get_cross_machine_clusters(3))[0]
    assert {str(i) for i in cluster["memory_ids"]} == set(ids)


async def test_unread_mail_comes_newest_first_and_read_marks_are_written_once(pool, monkeypatch):
    ids = [await _store(f"Post {i}", i, tags=["to:x"]) for i in range(5)]
    for i, mid in enumerate(ids):
        await pool.execute(
            "UPDATE memories SET created_at = now() - make_interval(mins => $2) WHERE id = $1::uuid", mid, 10 - i)
    marked = await queries.update_memory(ids[4], add_tags=["read:x"])
    assert "read:x" in marked["tags"]
    events = []
    monkeypatch.setattr(queries, "publish", lambda name, data: events.append(name))
    again = await queries.update_memory(ids[4], add_tags=["read:x"])
    assert str(again["id"]) == ids[4] and again["tags"].count("read:x") == 1
    assert events == [], "a repeated mark writes nothing"
    assert await queries.update_memory("00000000-0000-0000-0000-000000000001", add_tags=["read:x"]) is None

    async def unread(**kw):
        return [str(r["id"]) for r in await queries.query_memories(tags=["to:x"], exclude_tags=["read:x"], **kw)]

    assert await unread(limit=10) == ids[3::-1]
    assert await unread(limit=2) == [ids[3], ids[2]]
    assert await unread(limit=2, offset=2) == [ids[1], ids[0]]


async def test_tier_run_spends_no_writes_on_warm_rows(pool):
    warm = await _store("oft gelesen", 1)
    cold = await _store("wieder gelesen", 2)
    await pool.execute("UPDATE memories SET tier = 2, last_accessed_at = now(), access_count = 2")
    await pool.execute("UPDATE memories SET tier = 3 WHERE id = $1::uuid", cold)
    counts = await queries.auto_tier_memories()
    tiers = {str(r["id"]): r["tier"] for r in await pool.fetch("SELECT id, tier FROM memories")}
    assert tiers == {warm: 2, cold: 1} and counts["promoted_to_1"] == 1


async def test_one_search_hit_does_not_lift_a_cold_memory(pool):
    once, twice, good = [await _store(t, i) for i, t in enumerate(("einmal", "zweimal", "gut"))]
    await pool.execute("UPDATE memories SET tier = 3, last_accessed_at = now(), access_count = 2, quality_score = 0.6")
    await pool.execute("UPDATE memories SET access_count = 1 WHERE id = $1::uuid", once)
    await pool.execute("UPDATE memories SET quality_score = 0.9, last_accessed_at = NULL, access_count = 0 WHERE id = $1::uuid", good)
    await queries.auto_tier_memories()
    tiers = {str(r["id"]): r["tier"] for r in await pool.fetch("SELECT id, tier FROM memories")}
    assert tiers == {once: 3, twice: 1, good: 1}


async def test_old_messages_wait_for_no_extraction(pool):
    note = await _store("Notiz", 1)
    await _store("Post", 2, category="agent-comm")
    await pool.execute("UPDATE memories SET extraction_status = NULL")
    assert [str(r["id"]) for r in await queries.get_unextracted_memories(10)] == [note]


async def test_pruning_keeps_what_waiting_memories_still_mention(pool):
    await pool.execute("DELETE FROM entities")
    await _store("Hier steht Setup.sh noch drin", 1)
    await _store("Post nennt alt.sh", 2, category="agent-comm")
    await pool.execute("UPDATE memories SET extraction_status = NULL")
    for name, kind, extra in (
        ("setup.sh", "file", "{}"), ("alt.sh", "file", "{}"), ("README", "file", '{"bridge_score": 1}'), ("Traefik", "service", "{}"),
    ):
        await pool.execute(
            "INSERT INTO entities (name, entity_type, canonical_name, metadata, created_at)"
            " VALUES ($1, $2, lower($1), $3::text::jsonb, now() - interval '9 days')", name, kind, extra)
    assert (await queries.prune_noise_entities(min_age_hours=72))["entities_pruned"] == 1
    assert {r["name"] for r in await pool.fetch("SELECT name FROM entities")} == {"setup.sh", "README", "Traefik"}


async def test_reconciliation_stamps_an_executed_plan(pool, monkeypatch):
    from nobrainr.jobs import verification

    await pool.execute("TRUNCATE entities CASCADE")
    old = await _store("Plan: Traefik umstellen", 1)
    new = await _store("Traefik ist umgestellt", 2)
    await pool.execute(
        "UPDATE memories SET claim_kind = 'plan', tier = 1, created_at = now() - interval '60 days' WHERE id = $1::uuid", old,
    )
    for name in ("Traefik", "Coolify"):
        entity = await pool.fetchval(
            "INSERT INTO entities (name, canonical_name, entity_type) VALUES ($1, lower($1), 'technology') RETURNING id", name,
        )
        for memory in (old, new):
            await pool.execute("INSERT INTO entity_memories (entity_id, memory_id) VALUES ($1, $2::uuid)", entity, memory)

    async def verdict(**_):
        return {"status": "executed_plan", "reason": "umgestellt"}

    async def no_wait():
        return None

    monkeypatch.setattr(verification, "ollama_chat", verdict)
    monkeypatch.setattr(verification, "_yield_to_live_requests", no_wait)
    assert (await verification.reconciliation_sweep())["historicized"] == 1
    row = await pool.fetchrow("SELECT claim_kind, metadata->>'reconcile_reason' AS reason FROM memories WHERE id = $1::uuid", old)
    assert (row["claim_kind"], row["reason"]) == ("historical", "umgestellt")
