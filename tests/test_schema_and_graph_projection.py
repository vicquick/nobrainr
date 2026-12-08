"""Architectural invariant tests for consolidated DDL and graph_projection service."""

from __future__ import annotations

from pathlib import Path

from nobrainr.db.schema import SCHEMA_SQL
from nobrainr.services import graph_projection as gp

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "nobrainr"


def test_schema_owns_all_consolidated_tables():
    for table in ("crawl_queue", "interest_signals", "community_summaries", "memory_facts"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in SCHEMA_SQL


def test_no_stray_ddl_in_crawler_queries_or_communities():
    for rel in ("crawler/knowledge.py", "db/queries.py", "services/communities.py"):
        text = (SRC_ROOT / rel).read_text()
        assert "CREATE TABLE" not in text, f"Stray CREATE TABLE found in {rel}"


def test_no_fake_asgi_request_scope_hacks_in_dashboard():
    for rel in ("dashboard/app.py", "dashboard/api.py"):
        text = (SRC_ROOT / rel).read_text()
        assert "Request(scope)" not in text, f"Fake ASGI Request(scope) found in {rel}"


async def test_warm_graph_cache_skips_when_file_exists(tmp_path):
    cache = tmp_path / "graph.json"
    cache.write_text('{"nodes":[],"edges":[]}')
    assert await gp.warm_graph_cache(cache_path=str(cache)) is False


async def test_load_graph_cached_bytes_reads_plain_and_compact(tmp_path):
    cache = tmp_path / "graph.json"
    cache.write_text(
        '{"nodes":[{"data":{"id":"a","label":"A","type":"concept","x":1.23,"y":4.56,"community":0}},'
        '{"data":{"id":"b","label":"B","type":"tool","x":2.0,"y":3.0,"community":0}}],'
        '"edges":[{"data":{"source":"a","target":"b","label":"uses","confidence":0.9}}]}'
    )
    plain = await gp.load_graph_cached_bytes(kompakt=False, cache_path=str(cache))
    assert plain is not None and plain[0].startswith(b"{")
    compact = await gp.load_graph_cached_bytes(kompakt=True, cache_path=str(cache))
    assert compact is not None and b'"compact-1"' in compact[0]
