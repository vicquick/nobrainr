"""Artifact storage, versioning, search, and sandboxed raw-preview helpers.

Security invariants (verified with redteam-g):
- Slugs and bundle filenames are strictly allowlisted (no path traversal).
- Size caps are enforced on UTF-8 byte lengths (not character counts).
- Raw browser preview enforces defense-in-depth HTTP CSP ``sandbox`` headers
  without ``allow-same-origin`` (opaque ``null`` origin).
- Interactive JS mode (``interactive=1``) is double-gated: allowed ONLY when
  ``content_type == "text/html"`` AND ``Sec-Fetch-Dest == "iframe"``.
  Top-level document navigation and SVG/Markdown/code always render static
  (``script-src 'none'``).
- HTML with foreign ``<script>``/``<link>`` sources is rejected on store: the CSP
  blocks them anyway and the page would be unreadable. This is a usability
  check, not a security boundary; the CSP stays the boundary.
- Linked ``memories`` entries carry ONLY structured metadata (title, summary,
  tags, issue refs, file list) — NEVER raw HTML/JS/SVG body content — to
  prevent stored prompt injection into ``memory_search`` / ``deep_recall``.

Threat-model note: ``connect-src 'none'`` blocks ``fetch``/``XHR``/WebSockets,
but not self-navigation inside the opaque-origin iframe (``location.href`` or
``<meta http-equiv="refresh">``). Because the iframe has an opaque ``null``
origin and no secrets or tokens are ever injected into artifact URLs or HTML,
navigating away cannot access nobrainr cookies, storage, or APIs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from html.parser import HTMLParser
from typing import Any

from nobrainr.config import settings
from nobrainr.db import queries
from nobrainr.db.pool import get_pool
from nobrainr.embeddings.ollama import embed_text
from nobrainr.events import publish
from nobrainr.utils.tags import canonicalize_tags

logger = logging.getLogger("nobrainr")

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
FILE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

ALLOWED_CONTENT_TYPES: frozenset[str] = frozenset({
    "text/html",
    "text/markdown",
    "image/svg+xml",
    "application/vnd.ant.react",
    "application/json",
    "text/plain",
})

ALLOWED_SOURCES: frozenset[str] = frozenset({
    "claude-code",
    "agy",
    "codex",
    "manual",
})

MAX_CONTENT_BYTES = 2 * 1024 * 1024       # 2 MiB UTF-8 per entry / file
MAX_TOTAL_BYTES = 5 * 1024 * 1024         # 5 MiB UTF-8 across content + files
MAX_FILES = 50
MAX_HTTP_BODY_BYTES = 6 * 1024 * 1024     # 6 MiB raw HTTP request body cap

_STATIC_CSP = (
    "sandbox; "
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "img-src data:; "
    "font-src data:; "
    "script-src 'none'; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "object-src 'none'; "
    "frame-src 'none'; "
    "child-src 'none'; "
    "worker-src 'none'; "
    "media-src 'none'; "
    "manifest-src 'none'; "
    "frame-ancestors 'self'"
)

_INTERACTIVE_HTML_CSP = (
    "sandbox allow-scripts; "
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "img-src data: blob:; "
    "font-src data:; "
    "script-src 'unsafe-inline'; "
    "connect-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "object-src 'none'; "
    "frame-src 'none'; "
    "child-src 'none'; "
    "worker-src 'none'; "
    "media-src 'none'; "
    "manifest-src 'none'; "
    "frame-ancestors 'self'"
)

_PERMISSIONS_POLICY = (
    "camera=(), microphone=(), geolocation=(), "
    "clipboard-read=(), clipboard-write=()"
)


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise ValueError(
            "Invalid slug: must match ^[a-z0-9][a-z0-9_-]{0,127}$"
        )
    return slug


def validate_filename(name: str) -> str:
    if (
        not isinstance(name, str)
        or not FILE_KEY_RE.match(name)
        or ".." in name
        or "/" in name
        or "\\" in name
    ):
        raise ValueError(
            f"Invalid artifact filename {name!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ without '..'"
        )
    return name


def validate_content_type(content_type: str) -> str:
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise ValueError(
            f"Unsupported content_type {content_type!r}. Allowed: {sorted(ALLOWED_CONTENT_TYPES)}"
        )
    return content_type


def validate_source(source: str) -> str:
    if source not in ALLOWED_SOURCES:
        raise ValueError(
            f"Unsupported source {source!r}. Allowed: {sorted(ALLOWED_SOURCES)}"
        )
    return source


_FOREIGN_URL_RE = re.compile(r"\s*(?:https?:)?//", re.IGNORECASE)
# Bounded whitespace keeps the search linear. Module loads inside inline scripts: from "https://…", import "https://…", import('https://…')
_FOREIGN_IMPORT_RE = re.compile(
    r"""\b(?:from|import)\s{0,20}\(?\s{0,20}(["'`])((?:https?:)?//[^"'`\s]+)\1""",
    re.IGNORECASE,
)
# <link> relations that name a page but never load anything
_PASSIVE_LINK_RELS = frozenset({"alternate", "author", "canonical", "help", "license", "me", "next", "prev"})


class _ForeignSourceParser(HTMLParser):
    """Collect script/link sources the viewer CSP would block (comments and text are ignored)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: dict[str, None] = {}  # ordered set
        self._in_script = False
        self._script: list[str] = []

    def _add(self, tag: str, url: str) -> None:
        self.found[f"<{tag}> {url.strip()[:200]}"] = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(reversed(attrs))  # browsers keep the first of duplicate attributes
        if tag == "script":
            self._in_script = True
            self._script = []
            url = values.get("src") or ""
        elif tag == "link":
            rels = set((values.get("rel") or "").lower().split())
            url = "" if rels and rels <= _PASSIVE_LINK_RELS else values.get("href") or ""
        else:
            return
        if _FOREIGN_URL_RE.match(url):
            self._add(tag, url)

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._flush_script()

    def close(self) -> None:
        super().close()
        self._flush_script()

    def _flush_script(self) -> None:
        self._in_script = False
        for match in _FOREIGN_IMPORT_RE.finditer("".join(self._script)):
            self._add("script", f"import {match.group(2)}")
        self._script = []


def find_foreign_sources(html: str) -> list[str]:
    """List foreign script/link sources in an HTML page, in document order."""
    parser = _ForeignSourceParser()
    parser.feed(html)
    parser.close()
    return list(parser.found)


def _reject_foreign_sources(html: str, where: str) -> None:
    """The viewer CSP blocks foreign scripts and styles, so such a page would be unreadable."""
    found = find_foreign_sources(html)
    if not found:
        return
    more = f" (+{len(found) - 3} more)" if len(found) > 3 else ""
    raise ValueError(
        f"{where} loads foreign scripts or styles, which the artifact viewer blocks: "
        f"{', '.join(found[:3])}{more}. Inline them into the page. {settings.artifact_publish_hint}".rstrip()
    )


def validate_payload(
    *,
    slug: str,
    title: str,
    content: str,
    content_type: str = "text/html",
    files: dict[str, str] | None = None,
    source: str = "agy",
) -> tuple[str, str, str, str, dict[str, str], str]:
    """Validate and normalize artifact inputs using strict UTF-8 byte caps."""
    slug = validate_slug(slug)
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be a non-empty string")
    title = title.strip()[:300]

    content_type = validate_content_type(content_type)
    source = validate_source(source)

    if not isinstance(content, str):
        raise ValueError("content must be a string")
    content_bytes = len(content.encode("utf-8"))
    if content_bytes > MAX_CONTENT_BYTES:
        raise ValueError(
            f"content exceeds max size ({content_bytes} > {MAX_CONTENT_BYTES} UTF-8 bytes)"
        )

    clean_files: dict[str, str] = {}
    total_bytes = content_bytes
    if files is not None:
        if not isinstance(files, dict):
            raise ValueError("files must be an object mapping filename -> content")
        if len(files) > MAX_FILES:
            raise ValueError(f"files count exceeds max ({len(files)} > {MAX_FILES})")
        for raw_key, raw_val in files.items():
            key = validate_filename(raw_key)
            if not isinstance(raw_val, str):
                raise ValueError(f"files[{key!r}] must be a string")
            f_bytes = len(raw_val.encode("utf-8"))
            if f_bytes > MAX_CONTENT_BYTES:
                raise ValueError(
                    f"files[{key!r}] exceeds max size ({f_bytes} > {MAX_CONTENT_BYTES} UTF-8 bytes)"
                )
            total_bytes += f_bytes
            if total_bytes > MAX_TOTAL_BYTES:
                raise ValueError(
                    f"total artifact size exceeds max ({total_bytes} > {MAX_TOTAL_BYTES} UTF-8 bytes)"
                )
            clean_files[key] = raw_val

    if content_type == "text/html":
        _reject_foreign_sources(content, "content")
    for key, val in clean_files.items():
        if key.lower().endswith((".html", ".htm")):
            _reject_foreign_sources(val, f"files[{key!r}]")

    return slug, title, content, content_type, clean_files, source


def compute_content_hash(
    content_type: str,
    content: str,
    files: dict[str, str] | None = None,
) -> str:
    h = hashlib.sha256()
    h.update(content_type.encode("utf-8"))
    h.update(b"\x00")
    h.update(content.encode("utf-8"))
    if files:
        for k in sorted(files):
            h.update(b"\x00FILE:")
            h.update(k.encode("utf-8"))
            h.update(b"\x00")
            h.update(files[k].encode("utf-8"))
    return h.hexdigest()


_DOWNLOAD_EXTENSIONS: dict[str, str] = {
    "text/html": ".html",
    "text/markdown": ".md",
    "image/svg+xml": ".svg",
    "application/json": ".json",
    "application/vnd.ant.react": ".tsx",
    "text/plain": ".txt",
}
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def build_download_filename(
    slug: str,
    content_type: str,
    selected_file: str | None = None,
) -> str:
    """Build a safe ASCII download filename for an artifact or bundled file."""
    safe_slug = _SAFE_FILENAME_RE.sub("-", slug.strip()).strip(".-") or "artifact"
    if selected_file:
        base = selected_file.rsplit("/", 1)[-1].strip()
        safe_base = _SAFE_FILENAME_RE.sub("-", base).strip(".-")
        if safe_base:
            if safe_base.lower().startswith(safe_slug.lower()):
                return safe_base
            return f"{safe_slug}-{safe_base}"
    ext = _DOWNLOAD_EXTENSIONS.get(content_type, ".txt")
    return f"{safe_slug}{ext}"


def build_raw_headers(
    content_type: str,
    *,
    interactive_requested: bool = False,
    sec_fetch_dest: str | None = None,
    download_filename: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Return (media_type_with_charset, security_headers) for /api/artifacts/{slug}/raw.

    Double-gates interactive JS: ONLY active when content_type == "text/html"
    AND Sec-Fetch-Dest == "iframe" AND not a file download. All other cases
    (top-level document navigation, downloads, SVG, Markdown, React source,
    JSON, plain text) stay strictly static with script-src 'none'.
    """
    is_iframe = (sec_fetch_dest or "").strip().lower() == "iframe"
    allow_interactive = bool(
        not download_filename
        and interactive_requested
        and content_type == "text/html"
        and is_iframe
    )

    if content_type == "text/html":
        media_type = "text/html; charset=utf-8"
    elif content_type == "image/svg+xml":
        media_type = "image/svg+xml; charset=utf-8"
    else:
        # Markdown, React source, JSON, plain text are never rendered as active HTML on /raw.
        media_type = "text/plain; charset=utf-8"

    headers = {
        "Content-Security-Policy": _INTERACTIVE_HTML_CSP if allow_interactive else _STATIC_CSP,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Permissions-Policy": _PERMISSIONS_POLICY,
        "Cache-Control": "no-store",
        "Vary": "Sec-Fetch-Dest",
    }
    if download_filename:
        safe_dl = _SAFE_FILENAME_RE.sub("-", download_filename).strip(".-") or "artifact.txt"
        headers["Content-Disposition"] = f'attachment; filename="{safe_dl}"'
    return media_type, headers


def build_search_memory_text(
    *,
    slug: str,
    title: str,
    summary: str | None,
    content_type: str,
    source: str,
    tags: list[str],
    issue_refs: list[str],
    available_files: list[str],
    version: int,
) -> str:
    """Build a metadata-only searchable memory text for an artifact.

    NEVER includes raw HTML/JS/SVG body text (prompt-injection hygiene).
    """
    lines = [
        f"Artifact: {title} (slug: {slug}, v{version})",
        f"Type: {content_type} | Source: {source} | Preview: /artifacts/{slug}",
    ]
    if summary:
        lines.append(f"Summary: {summary.strip()[:1000]}")
    if issue_refs:
        lines.append("Issues: " + ", ".join(issue_refs))
    if tags:
        lines.append("Tags: " + ", ".join(tags))
    if available_files:
        lines.append("Boards/Files: " + ", ".join(available_files))
    lines.append(f"Read full artifact via MCP: artifact_get(slug={slug!r})")
    return "\n".join(lines)


def _format_artifact_row(
    row: dict[str, Any],
    *,
    include_content: bool = False,
    selected_file: str | None = None,
) -> dict[str, Any]:
    files_raw = row.get("files") or {}
    if isinstance(files_raw, str):
        files_raw = json.loads(files_raw)
    meta_raw = row.get("metadata") or {}
    if isinstance(meta_raw, str):
        meta_raw = json.loads(meta_raw)

    board_order = meta_raw.get("board_order")
    if isinstance(board_order, list) and board_order:
        ordered = [f for f in board_order if f in files_raw]
        rest = sorted(f for f in files_raw if f not in ordered)
        available_files = ordered + rest
    else:
        available_files = sorted(files_raw.keys())

    slug = row["slug"]
    out: dict[str, Any] = {
        "id": str(row["id"]),
        "slug": slug,
        "title": row["title"],
        "content_type": row["content_type"],
        "version": int(row["version"]),
        "content_hash": row["content_hash"],
        "summary": row.get("summary"),
        "tags": list(row.get("tags") or []),
        "source": row["source"],
        "issue_refs": list(row.get("issue_refs") or []),
        "metadata": meta_raw,
        "available_files": available_files,
        "memory_id": str(row["memory_id"]) if row.get("memory_id") else None,
        "pinned": bool(row.get("pinned", False)),
        "pinned_at": row["pinned_at"].isoformat() if hasattr(row.get("pinned_at"), "isoformat") else row.get("pinned_at"),
        "preview_url": f"/artifacts/{slug}",
        "raw_url": f"/api/artifacts/{slug}/raw",
        "created_at": row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else row["created_at"],
        "updated_at": row["updated_at"].isoformat() if hasattr(row.get("updated_at"), "isoformat") else row.get("updated_at"),
    }
    if "similarity" in row and row["similarity"] is not None:
        out["similarity"] = round(float(row["similarity"]), 4)
    if include_content:
        if selected_file is not None:
            validate_filename(selected_file)
            if selected_file not in files_raw:
                raise KeyError(f"File {selected_file!r} not found in artifact {slug!r}")
            out["file"] = selected_file
            out["content"] = files_raw[selected_file]
        else:
            out["content"] = row["content"]
    return out


async def _embed_safe(text: str) -> list[float] | None:
    try:
        return await embed_text(text)
    except Exception as exc:
        logger.warning("Artifact embedding failed (storing without vector): %s", exc)
        return None


def _embedding_text(
    *,
    slug: str,
    title: str,
    summary: str | None,
    tags: list[str],
    issue_refs: list[str],
    available_files: list[str],
) -> str:
    parts = [slug, title]
    if summary:
        parts.append(summary.strip()[:1000])
    if tags:
        parts.append(" ".join(tags))
    if issue_refs:
        parts.append(" ".join(issue_refs))
    if available_files:
        parts.append(" ".join(available_files))
    return "\n".join(parts)


async def store_artifact(
    *,
    slug: str,
    title: str,
    content: str,
    content_type: str = "text/html",
    files: dict[str, str] | None = None,
    summary: str | None = None,
    tags: list[str] | None = None,
    source: str = "agy",
    issue_refs: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    change_note: str | None = None,
    source_machine: str | None = None,
) -> dict[str, Any]:
    """Create or version-bump an artifact and sync its metadata-only summary memory."""
    # Parsing up to 5 MiB of HTML takes a while: keep the event loop free meanwhile.
    slug, title, content, content_type, clean_files, source = await asyncio.to_thread(
        validate_payload,
        slug=slug,
        title=title,
        content=content,
        content_type=content_type,
        files=files,
        source=source,
    )
    clean_tags = canonicalize_tags(tags or [])
    clean_issues = sorted({str(ref).strip() for ref in (issue_refs or []) if str(ref).strip()})
    clean_meta = dict(metadata or {})
    clean_summary = summary.strip()[:2000] if isinstance(summary, str) and summary.strip() else None
    content_hash = compute_content_hash(content_type, content, clean_files)
    available_files = sorted(clean_files.keys())

    pool = await get_pool()
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT * FROM artifacts WHERE slug = $1",
            slug,
        )

    if existing is not None:
        existing_meta = existing["metadata"]
        if isinstance(existing_meta, str):
            existing_meta = json.loads(existing_meta)
        if (
            existing["content_hash"] == content_hash
            and existing["title"] == title
            and existing["summary"] == clean_summary
            and list(existing["tags"] or []) == clean_tags
            and list(existing["issue_refs"] or []) == clean_issues
            and existing["source"] == source
            and (existing_meta or {}) == clean_meta
        ):
            res = _format_artifact_row(dict(existing), include_content=False)
            res["status"] = "unchanged"
            return res

    next_version = (int(existing["version"]) + 1) if existing is not None else 1
    emb_text = _embedding_text(
        slug=slug,
        title=title,
        summary=clean_summary,
        tags=clean_tags,
        issue_refs=clean_issues,
        available_files=available_files,
    )
    embedding = await _embed_safe(emb_text)

    # Sync linked metadata-only summary memory (prompt-injection safe).
    mem_text = build_search_memory_text(
        slug=slug,
        title=title,
        summary=clean_summary,
        content_type=content_type,
        source=source,
        tags=clean_tags,
        issue_refs=clean_issues,
        available_files=available_files,
        version=next_version,
    )
    mem_tags = canonicalize_tags(["artifact", f"slug:{slug}", f"source:{source}", *clean_tags])
    mem_meta = {
        "artifact_slug": slug,
        "artifact_version": next_version,
        "content_type": content_type,
        "issue_refs": clean_issues,
        "preview_url": f"/artifacts/{slug}",
    }
    old_memory_id: str | None = str(existing["memory_id"]) if (existing and existing["memory_id"]) else None
    memory_id: str | None = old_memory_id
    try:
        mem_emb = embedding or await _embed_safe(mem_text)
        if mem_emb is not None:
            stored_mem = await queries.store_memory(
                content=mem_text,
                embedding=mem_emb,
                summary=f"Artifact: {title} ({slug} v{next_version})",
                source_type="artifact",
                source_machine=source_machine,
                source_ref=f"artifact:{slug}",
                tags=mem_tags,
                category="artifact",
                metadata=mem_meta,
            )
            if stored_mem and stored_mem.get("id"):
                new_memory_id = str(stored_mem["id"])
                if old_memory_id and new_memory_id != old_memory_id:
                    await queries.supersede_memory(
                        old_memory_id,
                        new_memory_id,
                        reason=f"artifact:{slug} updated to v{next_version}",
                    )
                memory_id = new_memory_id
    except Exception as exc:
        logger.warning("Failed to sync summary memory for artifact %s: %s", slug, exc)

    files_json = json.dumps(clean_files, ensure_ascii=False)
    meta_json = json.dumps(clean_meta, ensure_ascii=False)

    async with pool.acquire() as conn:
        async with conn.transaction():
            if existing is None:
                row = await conn.fetchrow(
                    """
                    INSERT INTO artifacts (
                        slug, title, content_type, content, files, version,
                        content_hash, summary, tags, source, issue_refs,
                        metadata, memory_id, embedding
                    )
                    VALUES (
                        $1, $2, $3, $4, $5::jsonb, 1,
                        $6, $7, $8, $9, $10,
                        $11::jsonb, $12::uuid, $13
                    )
                    RETURNING *
                    """,
                    slug, title, content_type, content, files_json,
                    content_hash, clean_summary, clean_tags, source, clean_issues,
                    meta_json, memory_id, embedding,
                )
                status = "created"
            else:
                row = await conn.fetchrow(
                    """
                    UPDATE artifacts
                    SET title = $2,
                        content_type = $3,
                        content = $4,
                        files = $5::jsonb,
                        version = $6,
                        content_hash = $7,
                        summary = $8,
                        tags = $9,
                        source = $10,
                        issue_refs = $11,
                        metadata = $12::jsonb,
                        memory_id = $13::uuid,
                        embedding = $14,
                        updated_at = now()
                    WHERE slug = $1
                    RETURNING *
                    """,
                    slug, title, content_type, content, files_json,
                    next_version, content_hash, clean_summary, clean_tags,
                    source, clean_issues, meta_json, memory_id, embedding,
                )
                status = "updated"

            await conn.execute(
                """
                INSERT INTO artifact_versions (
                    artifact_id, version, title, content_type, content, files,
                    content_hash, summary, tags, source, issue_refs, metadata, change_note
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6::jsonb,
                    $7, $8, $9, $10, $11, $12::jsonb, $13
                )
                """,
                row["id"], next_version, title, content_type, content, files_json,
                content_hash, clean_summary, clean_tags, source, clean_issues,
                meta_json, change_note,
            )

    res = _format_artifact_row(dict(row), include_content=False)
    res["status"] = status
    publish("artifact_stored", {"slug": slug, "version": next_version, "status": status})
    return res


async def get_artifact(
    slug: str,
    *,
    version: int | None = None,
    file: str | None = None,
    include_content: bool = True,
) -> dict[str, Any] | None:
    """Fetch an artifact (latest or a specific version) and optionally a specific bundled file."""
    slug = validate_slug(slug)
    if file is not None:
        validate_filename(file)

    pool = await get_pool()
    async with pool.acquire() as conn:
        art = await conn.fetchrow("SELECT * FROM artifacts WHERE slug = $1", slug)
        if art is None:
            return None
        versions_count = await conn.fetchval(
            "SELECT COUNT(*) FROM artifact_versions WHERE artifact_id = $1",
            art["id"],
        )
        if version is not None and int(version) != int(art["version"]):
            ver = await conn.fetchrow(
                """
                SELECT * FROM artifact_versions
                WHERE artifact_id = $1 AND version = $2
                """,
                art["id"], int(version),
            )
            if ver is None:
                return None
            merged = dict(art)
            merged.update({
                "title": ver["title"],
                "content_type": ver["content_type"],
                "content": ver["content"],
                "files": ver["files"],
                "version": ver["version"],
                "content_hash": ver["content_hash"],
                "summary": ver["summary"],
                "tags": ver["tags"],
                "source": ver["source"],
                "issue_refs": ver["issue_refs"],
                "metadata": ver["metadata"],
                "updated_at": ver["created_at"],
            })
            out = _format_artifact_row(
                merged,
                include_content=include_content,
                selected_file=file,
            )
            out["latest_version"] = int(art["version"])
            out["versions_count"] = int(versions_count or 1)
            return out

    out = _format_artifact_row(
        dict(art),
        include_content=include_content,
        selected_file=file,
    )
    out["latest_version"] = int(art["version"])
    out["versions_count"] = int(versions_count or 1)
    return out


async def list_artifact_versions(slug: str) -> list[dict[str, Any]] | None:
    slug = validate_slug(slug)
    pool = await get_pool()
    async with pool.acquire() as conn:
        art_id = await conn.fetchval("SELECT id FROM artifacts WHERE slug = $1", slug)
        if art_id is None:
            return None
        rows = await conn.fetch(
            """
            SELECT version, title, content_type, content_hash, summary,
                   tags, source, issue_refs, change_note, created_at
            FROM artifact_versions
            WHERE artifact_id = $1
            ORDER BY version DESC
            """,
            art_id,
        )
    return [
        {
            "version": int(r["version"]),
            "title": r["title"],
            "content_type": r["content_type"],
            "content_hash": r["content_hash"],
            "summary": r["summary"],
            "tags": list(r["tags"] or []),
            "source": r["source"],
            "issue_refs": list(r["issue_refs"] or []),
            "change_note": r["change_note"],
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]


async def set_artifact_pinned(
    slug: str,
    *,
    pinned: bool | None = None,
) -> dict[str, Any] | None:
    """Pin, unpin, or toggle pin state on an artifact without bumping its version."""
    slug = validate_slug(slug)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if pinned is None:
            row = await conn.fetchrow(
                """
                UPDATE artifacts
                SET pinned = NOT pinned,
                    pinned_at = CASE WHEN NOT pinned THEN now() ELSE NULL END
                WHERE slug = $1
                RETURNING *
                """,
                slug,
            )
        else:
            row = await conn.fetchrow(
                """
                UPDATE artifacts
                SET pinned = $2,
                    pinned_at = CASE WHEN $2 THEN now() ELSE NULL END
                WHERE slug = $1
                RETURNING *
                """,
                slug,
                bool(pinned),
            )
    if row is None:
        return None
    out = _format_artifact_row(dict(row), include_content=False)
    publish("artifact_pinned", {"slug": slug, "pinned": out["pinned"]})
    return out


async def list_artifacts(
    *,
    source: str | None = None,
    tag: str | None = None,
    issue_ref: str | None = None,
    content_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    clauses = ["TRUE"]
    params: list[Any] = []
    idx = 1

    if source:
        clauses.append(f"source = ${idx}")
        params.append(source)
        idx += 1
    if tag:
        clauses.append(f"${idx} = ANY(tags)")
        params.append(tag.strip().lower())
        idx += 1
    if issue_ref:
        clauses.append(f"${idx} = ANY(issue_refs)")
        params.append(issue_ref.strip())
        idx += 1
    if content_type:
        clauses.append(f"content_type = ${idx}")
        params.append(content_type)
        idx += 1

    where = " AND ".join(clauses)
    pool = await get_pool()
    async with pool.acquire() as conn:
        total = await conn.fetchval(f"SELECT COUNT(*) FROM artifacts WHERE {where}", *params)
        rows = await conn.fetch(
            f"""
            SELECT id, slug, title, content_type, files, version, content_hash,
                   summary, tags, source, issue_refs, metadata, memory_id,
                   pinned, pinned_at, created_at, updated_at
            FROM artifacts
            WHERE {where}
            ORDER BY pinned DESC, pinned_at DESC NULLS LAST, updated_at DESC
            LIMIT ${idx} OFFSET ${idx + 1}
            """,
            *params, limit, offset,
        )
    return {
        "total": int(total or 0),
        "limit": limit,
        "offset": offset,
        "artifacts": [_format_artifact_row(dict(r), include_content=False) for r in rows],
    }


async def search_artifacts(
    query: str,
    *,
    source: str | None = None,
    tag: str | None = None,
    issue_ref: str | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Hybrid vector + full-text search across stored artifacts."""
    q_text = (query or "").strip()
    if not q_text:
        res = await list_artifacts(source=source, tag=tag, issue_ref=issue_ref, limit=limit)
        return res["artifacts"]

    limit = max(1, min(int(limit), 50))
    embedding = await _embed_safe(q_text)

    clauses = ["TRUE"]
    params: list[Any] = [q_text]
    idx = 2

    emb_idx: int | None = None
    if embedding is not None:
        emb_idx = idx
        params.append(embedding)
        idx += 1

    if source:
        clauses.append(f"source = ${idx}")
        params.append(source)
        idx += 1
    if tag:
        clauses.append(f"${idx} = ANY(tags)")
        params.append(tag.strip().lower())
        idx += 1
    if issue_ref:
        clauses.append(f"${idx} = ANY(issue_refs)")
        params.append(issue_ref.strip())
        idx += 1

    where = " AND ".join(clauses)
    vec_expr = (
        f"CASE WHEN embedding IS NOT NULL THEN 1.0 - (embedding <=> ${emb_idx}) ELSE 0.0 END"
        if emb_idx is not None
        else "0.0"
    )
    fts_expr = (
        "ts_rank_cd("
        "to_tsvector('simple', nb_unaccent(slug || ' ' || title || ' ' || COALESCE(summary, ''))), "
        "plainto_tsquery('simple', nb_unaccent($1))"
        ")"
    )
    ilike_expr = (
        "(CASE WHEN slug ILIKE '%' || $1 || '%' OR title ILIKE '%' || $1 || '%' "
        "OR COALESCE(summary, '') ILIKE '%' || $1 || '%' THEN 0.25 ELSE 0.0 END)"
    )

    sql = f"""
        SELECT id, slug, title, content_type, files, version, content_hash,
               summary, tags, source, issue_refs, metadata, memory_id,
               pinned, pinned_at, created_at, updated_at,
               (0.65 * ({vec_expr}) + 0.35 * LEAST(1.0, ({fts_expr})) + ({ilike_expr})) AS similarity
        FROM artifacts
        WHERE {where}
          AND (
              ({vec_expr}) >= 0.25
              OR ({fts_expr}) > 0
              OR slug ILIKE '%' || $1 || '%'
              OR title ILIKE '%' || $1 || '%'
              OR COALESCE(summary, '') ILIKE '%' || $1 || '%'
          )
        ORDER BY pinned DESC, similarity DESC, updated_at DESC
        LIMIT ${idx}
    """
    params.append(limit)

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)

    return [_format_artifact_row(dict(r), include_content=False) for r in rows]
