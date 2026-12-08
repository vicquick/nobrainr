"""Direct-interface tests and architectural invariants for nobrainr.services.retrieval."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock, patch

from nobrainr.services import retrieval

SERVICES_DIR = Path(__file__).resolve().parents[1] / "src" / "nobrainr" / "services"


def test_services_package_never_imports_mcp():
    for py_file in sorted(SERVICES_DIR.glob("*.py")):
        tree = ast.parse(py_file.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("nobrainr.mcp"), (
                    f"{py_file.name} imports upward from {node.module}"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("nobrainr.mcp"), (
                        f"{py_file.name} imports upward from {alias.name}"
                    )


def test_parse_iso_datetime_handles_dates_z_suffix_and_garbage():
    assert retrieval.parse_iso_datetime(None) is None
    assert retrieval.parse_iso_datetime("") is None
    assert retrieval.parse_iso_datetime("not-a-date") is None
    dt = retrieval.parse_iso_datetime("2026-12-08T10:00:00Z")
    assert dt is not None and dt.year == 2026 and dt.tzinfo is not None
    d = retrieval.parse_iso_datetime("2026-12-08")
    assert d is not None and d.day == 8


def test_guard_readonly_sql_allows_select_and_blocks_mutations():
    assert retrieval.guard_readonly_sql("SELECT count(*) FROM memories", 50) == (
        "SELECT * FROM (SELECT count(*) FROM memories) _eg LIMIT 50"
    )
    for bad in (
        "",
        "DELETE FROM memories",
        "SELECT 1; DROP TABLE memories",
        "UPDATE memories SET tier = 1",
        "WITH x AS (DELETE FROM memories RETURNING *) SELECT * FROM x",
    ):
        assert retrieval.guard_readonly_sql(bad, 10) is None


async def test_search_memories_pipeline_direct_without_fastmcp():
    fake_rows = [
        {"id": "11111111-1111-4111-8111-111111111111", "content": "trusted", "trust_score": 0.9},
        {"id": "22222222-2222-4222-8222-222222222222", "content": "low", "trust_score": 0.2},
    ]
    with (
        patch.object(retrieval.ollama_embed, "embed_batch", AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(retrieval.queries, "search_memories", AsyncMock(return_value=fake_rows)),
        patch.object(retrieval.settings, "reranker_enabled", False),
        patch.object(retrieval.settings, "chunk_context_window", 0),
        patch.object(retrieval.settings, "interest_tracking_enabled", False),
        patch.object(retrieval.settings, "auto_negative_outcomes_enabled", False),
        patch.object(retrieval, "persist_search_trace", AsyncMock()),
    ):
        out = await retrieval.search_memories_pipeline(
            "nobrainr architecture retrieval service",
            auto_route=False,
            trust_floor=0.6,
        )
    assert len(out) == 1
    assert out[0]["content"] == "trusted"
    assert out[0]["quality_tier"] == "A"
    assert out[0]["search_rank"] == 1
