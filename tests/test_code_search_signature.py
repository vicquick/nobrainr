"""Regression tests for code_search and distill_search vs queries.search_memories signature.

Bug (2026-12-08): server.code_search and server.distill_search called
``queries.search_memories(..., query_text=query, hybrid=True)``, while
``queries.search_memories`` accepts ``text_query`` and has no ``hybrid``
parameter — raising ``TypeError: search_memories() got an unexpected keyword
argument 'query_text'`` on every call.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from unittest.mock import AsyncMock, patch

from nobrainr.db import queries as db_queries
from nobrainr.mcp import server as mcp_server

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "nobrainr"


def _signature_checked_search(return_value: list[dict]):
    """Wrap an AsyncMock so every call is validated against the real search_memories signature."""
    sig = inspect.signature(db_queries.search_memories)
    calls: list[dict] = []

    async def _fake(*args, **kwargs):
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        calls.append(dict(bound.arguments))
        return return_value

    return _fake, calls


async def test_code_search_calls_search_memories_with_valid_signature():
    fake_rows = [
        {
            "id": "01a20000-0000-7000-8000-000000000001",
            "summary": "function: parse_gaeb",
            "metadata": {
                "qualified_name": "parse_gaeb",
                "kind": "function",
                "file_path": "services/gaeb/parser.py",
                "line_number": 42,
                "signature": "def parse_gaeb(xml: bytes) -> dict",
                "docstring": "Parse GAEB X83 XML.",
            },
        }
    ]
    fake_search, calls = _signature_checked_search(fake_rows)
    with patch.object(mcp_server, "embed_text", AsyncMock(return_value=[0.1, 0.2])), \
         patch.object(db_queries, "search_memories", side_effect=fake_search):
        result = await mcp_server.code_search(query="parse gaeb x83", kind="function", limit=5)

    assert len(calls) == 1
    assert calls[0]["text_query"] == "parse gaeb x83"
    assert calls[0]["limit"] == 5
    assert calls[0]["category"] == "code"
    assert calls[0]["source_type"] == "code_index"
    assert calls[0]["tags"] == ["kind:function"]
    assert result == [
        {
            "symbol": "parse_gaeb",
            "kind": "function",
            "file": "services/gaeb/parser.py",
            "line": 42,
            "signature": "def parse_gaeb(xml: bytes) -> dict",
            "docstring": "Parse GAEB X83 XML.",
            "memory_id": "01a20000-0000-7000-8000-000000000001",
        }
    ]


async def test_distill_search_calls_search_memories_with_valid_signature():
    fake_rows = [{"id": "01a20000-0000-7000-8000-000000000002", "content": "fact"}]
    fake_search, calls = _signature_checked_search(fake_rows)
    with patch("nobrainr.embeddings.ollama.embed_text", AsyncMock(return_value=[0.1, 0.2])), \
         patch.object(db_queries, "search_memories", side_effect=fake_search), \
         patch("nobrainr.services.distill.distill_memories", AsyncMock(return_value={"answer": "ok"})):
        result = await mcp_server.distill_search(query="gaeb parser", limit=7, threshold=0.4)

    assert len(calls) == 1
    assert calls[0]["text_query"] == "gaeb parser"
    assert calls[0]["limit"] == 21  # overfetch: one row per source goes first
    assert calls[0]["threshold"] == 0.4
    assert result["search_query"] == "gaeb parser"
    assert result["answer"] == "ok"


def test_all_search_memories_callers_use_valid_kwargs():
    """AST guard: every search_memories(...) call in src/nobrainr/ only passes valid kwargs."""
    valid_params = set(inspect.signature(db_queries.search_memories).parameters)
    bad_calls: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if name != "search_memories":
                continue
            bad = [kw.arg for kw in node.keywords if kw.arg is not None and kw.arg not in valid_params]
            if bad:
                bad_calls.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno} invalid kwargs {bad}")
    assert bad_calls == [], f"Invalid search_memories kwargs: {bad_calls}"
