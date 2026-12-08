"""Behavior tests for incremental code_index (skip unchanged, supersede modified, expire deleted)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

from nobrainr.db import queries as db_queries
from nobrainr.services import code_index as ci


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


async def test_incremental_first_run_and_unchanged_second_run(tmp_path: Path):
    _write(
        tmp_path / "pkg" / "gaeb.py",
        'def parse_x83(data: bytes) -> dict:\n    """Parse GAEB X83."""\n    return {}\n',
    )
    _write(tmp_path / "tests" / "test_gaeb.py", "def test_dummy():\n    pass\n")

    stored_rows: list[dict] = []

    async def fake_store(**kwargs):
        mid = f"01a20000-0000-7000-8000-{len(stored_rows)+1:012d}"
        stored_rows.append({"id": mid, "metadata": kwargs["metadata"], "kwargs": kwargs})
        return {"status": "stored", "id": mid}

    # First run: stores 1 symbol, skips tests/
    with patch.object(db_queries, "list_active_code_symbols", AsyncMock(return_value=[])), \
         patch.object(db_queries, "supersede_memory", AsyncMock()) as mock_sup, \
         patch.object(db_queries, "expire_code_symbols", AsyncMock(return_value=0)) as mock_exp, \
         patch.object(ci, "store_memory_with_extraction", side_effect=fake_store):
        res1 = await ci.index_directory(
            str(tmp_path),
            tags=["bimavo"],
            source_machine="bimavo",
            exclude_dirs=["tests"],
        )

    assert res1["files_scanned"] == 1
    assert res1["stored"] == 1
    assert res1["updated"] == 0
    assert res1["unchanged"] == 0
    assert res1["removed"] == 0
    assert stored_rows[0]["kwargs"]["defer_extraction"] is True
    assert stored_rows[0]["metadata"]["content_hash"]
    mock_sup.assert_not_awaited()
    mock_exp.assert_not_awaited()

    # Second run on unchanged tree: 0 store calls, 1 unchanged
    mock_store2 = AsyncMock()
    with patch.object(db_queries, "list_active_code_symbols", AsyncMock(return_value=stored_rows)), \
         patch.object(db_queries, "supersede_memory", AsyncMock()) as mock_sup2, \
         patch.object(db_queries, "expire_code_symbols", AsyncMock(return_value=0)) as mock_exp2, \
         patch.object(ci, "store_memory_with_extraction", mock_store2):
        res2 = await ci.index_directory(str(tmp_path), exclude_dirs=["tests"])

    assert res2["stored"] == 0
    assert res2["updated"] == 0
    assert res2["unchanged"] == 1
    assert res2["removed"] == 0
    mock_store2.assert_not_awaited()
    mock_sup2.assert_not_awaited()
    mock_exp2.assert_not_awaited()


async def test_incremental_supersedes_modified_and_expires_deleted(tmp_path: Path):
    _write(
        tmp_path / "mod.py",
        'def alpha(x: int) -> int:\n    """Updated doc."""\n    return x\n',
    )
    existing = [
        {
            "id": "01a20000-0000-7000-8000-000000000010",
            "metadata": {
                "file_path": "mod.py",
                "qualified_name": "alpha",
                "kind": "function",
                "line_number": 1,
                "content_hash": "oldhash000000000",
            },
        },
        {
            "id": "01a20000-0000-7000-8000-000000000020",
            "metadata": {
                "file_path": "mod.py",
                "qualified_name": "removed_fn",
                "kind": "function",
                "line_number": 10,
                "content_hash": "deadbeef12345678",
            },
        },
    ]

    new_id = "01a20000-0000-7000-8000-000000000099"
    with patch.object(db_queries, "list_active_code_symbols", AsyncMock(return_value=existing)), \
         patch.object(db_queries, "supersede_memory", AsyncMock(return_value=True)) as mock_sup, \
         patch.object(db_queries, "expire_code_symbols", AsyncMock(return_value=1)) as mock_exp, \
         patch.object(ci, "store_memory_with_extraction", AsyncMock(return_value={"status": "stored", "id": new_id})):
        res = await ci.index_directory(str(tmp_path))

    assert res["updated"] == 1
    assert res["stored"] == 0
    assert res["unchanged"] == 0
    assert res["removed"] == 1
    mock_sup.assert_awaited_once_with(
        "01a20000-0000-7000-8000-000000000010",
        new_id,
        reason="code_index_updated",
    )
    mock_exp.assert_awaited_once_with(
        ["01a20000-0000-7000-8000-000000000020"],
        reason="code_index_removed",
    )


async def test_empty_directory_does_not_expire_existing_symbols(tmp_path: Path):
    existing = [
        {
            "id": "01a20000-0000-7000-8000-000000000030",
            "metadata": {
                "file_path": "mod.py",
                "qualified_name": "keep_me",
                "kind": "function",
                "line_number": 1,
                "content_hash": "abc",
            },
        },
    ]
    with patch.object(db_queries, "list_active_code_symbols", AsyncMock(return_value=existing)), \
         patch.object(db_queries, "expire_code_symbols", AsyncMock(return_value=0)) as mock_exp:
        res = await ci.index_directory(str(tmp_path))

    assert res["files_scanned"] == 0
    assert res["removed"] == 0
    mock_exp.assert_not_awaited()
