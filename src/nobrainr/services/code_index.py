"""Code indexing service — AST-based symbol extraction for token-efficient retrieval.

Inspired by jcodemunch-mcp. Extracts code symbols (functions, classes, methods)
using Python's ast module and stores them as memories with structured metadata.
Supports incremental re-indexing: unchanged symbols are skipped, modified ones
supersede their previous memory, and deleted symbols are expired.
"""

from __future__ import annotations

import ast
import hashlib
import logging
from pathlib import Path

from nobrainr.db import queries
from nobrainr.services.memory import store_memory_with_extraction

logger = logging.getLogger("nobrainr")

# File extensions we can parse
PARSEABLE_EXTENSIONS = {".py"}

# Default max files to index in one call
MAX_FILES = 2000

DEFAULT_SKIP_DIRS = {
    "__pycache__",
    ".git",
    "node_modules",
    ".venv",
    "venv",
    ".tox",
    "dist",
    "build",
}


def _extract_python_symbols(file_path: str, source: str) -> list[dict]:
    """Extract symbols from a Python source file using ast."""
    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError:
        logger.debug("Syntax error in %s, skipping", file_path)
        return []

    symbols = []

    # Only process top-level definitions (not nested via ast.walk)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            sig = _build_function_signature(node)
            docstring = ast.get_docstring(node) or ""
            symbols.append({
                "kind": "function",
                "name": node.name,
                "qualified_name": node.name,
                "signature": sig,
                "docstring": docstring[:500],
                "line_number": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "file_path": file_path,
                "is_async": isinstance(node, ast.AsyncFunctionDef),
            })

        elif isinstance(node, ast.ClassDef):
            docstring = ast.get_docstring(node) or ""
            bases = [_name_of(b) for b in node.bases]
            symbols.append({
                "kind": "class",
                "name": node.name,
                "qualified_name": node.name,
                "signature": f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}",
                "docstring": docstring[:500],
                "line_number": node.lineno,
                "end_line": getattr(node, "end_lineno", node.lineno),
                "file_path": file_path,
            })

            # Extract methods
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    method_sig = _build_function_signature(item)
                    method_doc = ast.get_docstring(item) or ""
                    symbols.append({
                        "kind": "method",
                        "name": item.name,
                        "qualified_name": f"{node.name}.{item.name}",
                        "signature": method_sig,
                        "docstring": method_doc[:500],
                        "line_number": item.lineno,
                        "end_line": getattr(item, "end_lineno", item.lineno),
                        "file_path": file_path,
                        "class_name": node.name,
                        "is_async": isinstance(item, ast.AsyncFunctionDef),
                    })

    return symbols


def _build_function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Build a function signature string from an AST node."""
    prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
    args_parts = []

    # Regular args
    args = node.args
    defaults_offset = len(args.args) - len(args.defaults)

    for i, arg in enumerate(args.args):
        name = arg.arg
        annotation = _annotation_str(arg.annotation)
        if annotation:
            name = f"{name}: {annotation}"
        default_idx = i - defaults_offset
        if default_idx >= 0:
            name = f"{name}=..."
        args_parts.append(name)

    # *args
    if args.vararg:
        name = f"*{args.vararg.arg}"
        annotation = _annotation_str(args.vararg.annotation)
        if annotation:
            name = f"{name}: {annotation}"
        args_parts.append(name)

    # **kwargs
    if args.kwarg:
        name = f"**{args.kwarg.arg}"
        annotation = _annotation_str(args.kwarg.annotation)
        if annotation:
            name = f"{name}: {annotation}"
        args_parts.append(name)

    returns = _annotation_str(node.returns)
    ret_str = f" -> {returns}" if returns else ""

    return f"{prefix}def {node.name}({', '.join(args_parts)}){ret_str}"


def _annotation_str(node) -> str:
    """Convert an annotation AST node to a string."""
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _name_of(node) -> str:
    """Get the name string from a Name or Attribute node."""
    try:
        return ast.unparse(node)
    except Exception:
        return "?"


def _symbol_key(meta: dict) -> tuple[str, str, str]:
    return (
        str(meta.get("file_path") or ""),
        str(meta.get("qualified_name") or ""),
        str(meta.get("kind") or ""),
    )


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]


async def index_directory(
    directory: str,
    *,
    tags: list[str] | None = None,
    source_machine: str | None = None,
    extensions: list[str] | None = None,
    exclude_dirs: list[str] | None = None,
    max_files: int = MAX_FILES,
    incremental: bool = True,
) -> dict:
    """Index a directory by extracting code symbols and storing as memories.

    When ``incremental=True`` (default), unchanged symbols are skipped, modified
    symbols supersede their previous memory, and symbols removed from the tree
    are expired (if at least one source file was scanned).
    """
    root = Path(directory)
    exts = set(extensions or [".py"])
    all_tags = list(dict.fromkeys(list(tags or []) + ["code", "indexed"]))
    skip_dirs = DEFAULT_SKIP_DIRS | {d.strip("/") for d in (exclude_dirs or []) if d}

    files: list[Path] = []
    for ext in sorted(exts):
        files.extend(root.rglob(f"*{ext}"))

    files = sorted(
        f for f in files
        if not any(p in skip_dirs for p in f.relative_to(root).parts)
    )[:max_files]

    existing_by_key: dict[tuple[str, str, str], dict] = {}
    if incremental:
        for row in await queries.list_active_code_symbols(directory):
            meta = row.get("metadata") or {}
            key = _symbol_key(meta)
            if key[0] and key[1]:
                existing_by_key[key] = row

    total_symbols = 0
    stored = 0
    updated = 0
    unchanged = 0
    skipped = 0
    seen_keys: set[tuple[str, str, str]] = set()

    for file_path in files:
        try:
            source = file_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue

        if file_path.suffix == ".py":
            symbols = _extract_python_symbols(str(file_path), source)
        else:
            continue  # Only Python for now (see #202 for TS/TSX)

        total_symbols += len(symbols)
        rel_path = str(file_path.relative_to(root))

        for sym in symbols:
            content_parts = [sym["signature"]]
            if sym["docstring"]:
                content_parts.append(sym["docstring"])
            content = "\n".join(content_parts)
            chash = _content_hash(content)

            key = (rel_path, sym["qualified_name"], sym["kind"])
            seen_keys.add(key)

            old_row = existing_by_key.get(key) if incremental else None
            if old_row is not None:
                old_meta = old_row.get("metadata") or {}
                if (
                    old_meta.get("content_hash") == chash
                    and old_meta.get("line_number") == sym["line_number"]
                ):
                    unchanged += 1
                    continue

            metadata = {
                "kind": sym["kind"],
                "qualified_name": sym["qualified_name"],
                "signature": sym["signature"],
                "docstring": sym["docstring"][:200],
                "file_path": rel_path,
                "line_number": sym["line_number"],
                "end_line": sym["end_line"],
                "index_root": directory,
                "content_hash": chash,
            }
            if sym.get("class_name"):
                metadata["class_name"] = sym["class_name"]
            if sym.get("is_async"):
                metadata["is_async"] = True

            sym_tags = all_tags + [f"kind:{sym['kind']}"]
            if sym.get("class_name"):
                sym_tags.append(f"class:{sym['class_name']}")

            try:
                result = await store_memory_with_extraction(
                    content=content,
                    summary=f"{sym['kind']}: {sym['qualified_name']} in {rel_path}:{sym['line_number']}",
                    tags=sym_tags,
                    category="code",
                    source_type="code_index",
                    source_machine=source_machine,
                    source_ref=f"{rel_path}:{sym['line_number']}",
                    confidence=0.9,
                    metadata=metadata,
                    skip_dedup=True,
                    defer_extraction=True,
                )
                if result.get("status") in ("stored", "updated", "superseded"):
                    new_id = result.get("id")
                    if old_row is not None and new_id and str(new_id) != str(old_row["id"]):
                        await queries.supersede_memory(
                            old_row["id"], new_id, reason="code_index_updated",
                        )
                        updated += 1
                    else:
                        stored += 1
                else:
                    skipped += 1
            except Exception:
                logger.debug("Failed to store symbol %s", sym["qualified_name"])
                skipped += 1

    removed = 0
    if incremental and files and existing_by_key:
        stale_ids = [
            row["id"]
            for key, row in existing_by_key.items()
            if key not in seen_keys
        ]
        if stale_ids:
            removed = await queries.expire_code_symbols(stale_ids, reason="code_index_removed")

    return {
        "status": "indexed",
        "directory": directory,
        "files_scanned": len(files),
        "symbols_found": total_symbols,
        "stored": stored,
        "updated": updated,
        "unchanged": unchanged,
        "removed": removed,
        "skipped": skipped,
    }
