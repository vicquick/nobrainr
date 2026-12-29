"""Tests for versioned artifact storage, CSP/sandbox security headers, and Claude importer."""

from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from nobrainr.dashboard.api import api_routes
from nobrainr.services.artifacts import (
    MAX_CONTENT_BYTES,
    MAX_FILES,
    MAX_HTTP_BODY_BYTES,
    build_download_filename,
    build_raw_headers,
    build_search_memory_text,
    compute_content_hash,
    find_foreign_sources,
    store_artifact,
    validate_payload,
)
from starlette.applications import Starlette


def _make_client() -> TestClient:
    return TestClient(Starlette(routes=api_routes))


# ──────────────────────────────────────────────
# 1. Validation & UTF-8 byte cap tests (redteam #4)
# ──────────────────────────────────────────────


def test_validate_payload_rejects_bad_slug_and_traversal_filenames():
    with pytest.raises(ValueError, match="slug"):
        validate_payload(slug="../etc", title="t", content="x")
    with pytest.raises(ValueError, match="slug"):
        validate_payload(slug="UpperCase", title="t", content="x")
    with pytest.raises(ValueError, match="filename"):
        validate_payload(
            slug="ok-slug",
            title="t",
            content="<p>hi</p>",
            files={"../secret.html": "<p>bad</p>"},
        )
    with pytest.raises(ValueError, match="filename"):
        validate_payload(
            slug="ok-slug",
            title="t",
            content="<p>hi</p>",
            files={"sub/file.html": "<p>bad</p>"},
        )
    with pytest.raises(ValueError, match="content_type"):
        validate_payload(slug="ok-slug", title="t", content="x", content_type="application/javascript")
    with pytest.raises(ValueError, match="source"):
        validate_payload(slug="ok-slug", title="t", content="x", source="untrusted")


def test_validate_payload_accepts_codex_source():
    slug, title, content, ct, files, source = validate_payload(
        slug="codex-review",
        title="Codex Review",
        content="# Heading\n\nBody",
        content_type="text/markdown",
        source="codex",
    )
    assert slug == "codex-review"
    assert ct == "text/markdown"
    assert source == "codex"


def test_api_accepts_codex_source_store_and_list_filter():
    client = _make_client()
    fake_res = {
        "id": "01900000-0000-7000-8000-000000000099",
        "slug": "codex-note",
        "title": "Codex Note",
        "content_type": "text/markdown",
        "version": 1,
        "content_hash": "abc",
        "source": "codex",
        "status": "created",
    }
    with patch("nobrainr.services.artifacts.store_artifact", new=AsyncMock(return_value=fake_res)) as store_mock:
        resp = client.post(
            "/api/artifacts",
            json={
                "slug": "codex-note",
                "title": "Codex Note",
                "content": "# Review",
                "content_type": "text/markdown",
                "source": "codex",
            },
        )
        assert resp.status_code == 201
        assert store_mock.call_args.kwargs["source"] == "codex"

    with patch(
        "nobrainr.services.artifacts.list_artifacts",
        new=AsyncMock(return_value={"total": 1, "limit": 50, "offset": 0, "artifacts": [fake_res]}),
    ) as list_mock:
        resp = client.get("/api/artifacts?source=codex")
        assert resp.status_code == 200
        assert list_mock.call_args.kwargs["source"] == "codex"


def test_api_artifact_pin_endpoint_sets_toggles_and_validates():
    client = _make_client()
    pinned_row = {
        "id": "01900000-0000-7000-8000-000000000099",
        "slug": "bimavo-architecture-map-2026-12",
        "title": "Architekturkarte",
        "content_type": "text/html",
        "version": 1,
        "content_hash": "abc",
        "source": "codex",
        "pinned": True,
        "pinned_at": "2026-12-16T00:00:00+00:00",
    }
    with patch(
        "nobrainr.services.artifacts.set_artifact_pinned",
        new=AsyncMock(return_value=pinned_row),
    ) as pin_mock:
        r_pin = client.patch(
            "/api/artifacts/bimavo-architecture-map-2026-12/pin",
            json={"pinned": True},
        )
        assert r_pin.status_code == 200
        assert r_pin.json()["pinned"] is True
        assert pin_mock.call_args.args == ("bimavo-architecture-map-2026-12",)
        assert pin_mock.call_args.kwargs == {"pinned": True}

        # Empty body toggles pin state (pinned=None)
        r_toggle = client.patch("/api/artifacts/bimavo-architecture-map-2026-12/pin")
        assert r_toggle.status_code == 200
        assert pin_mock.call_args.kwargs == {"pinned": None}

    # Non-boolean pinned rejected with 400
    r_bad = client.patch(
        "/api/artifacts/bimavo-architecture-map-2026-12/pin",
        json={"pinned": "yes"},
    )
    assert r_bad.status_code == 400

    # Unknown slug -> 404
    with patch(
        "nobrainr.services.artifacts.set_artifact_pinned",
        new=AsyncMock(return_value=None),
    ):
        r_404 = client.patch("/api/artifacts/missing-slug/pin", json={"pinned": True})
        assert r_404.status_code == 404


def test_validate_payload_enforces_utf8_byte_limits():
    # 4-byte emoji: char count < MAX_CONTENT_BYTES, but UTF-8 bytes > MAX_CONTENT_BYTES
    emoji_count = (MAX_CONTENT_BYTES // 4) + 10
    big_utf8 = "🚀" * emoji_count
    assert len(big_utf8) < MAX_CONTENT_BYTES
    assert len(big_utf8.encode("utf-8")) > MAX_CONTENT_BYTES
    with pytest.raises(ValueError, match="UTF-8 bytes"):
        validate_payload(slug="emoji-overflow", title="Big", content=big_utf8)

    # > MAX_FILES rejected
    too_many = {f"f{i}.html": "<p>x</p>" for i in range(MAX_FILES + 1)}
    with pytest.raises(ValueError, match="files count"):
        validate_payload(slug="too-many", title="Many", content="<p>x</p>", files=too_many)


def test_post_artifacts_rejects_oversized_http_body_before_json_parse():
    client = _make_client()
    resp = client.post(
        "/api/artifacts",
        content=b"x" * (MAX_HTTP_BODY_BYTES + 16),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


# ──────────────────────────────────────────────
# 2. CSP & Sandbox security boundary tests (redteam #1, #2, #3)
# ──────────────────────────────────────────────


def test_build_raw_headers_static_default_and_never_allow_same_origin():
    media, hdrs = build_raw_headers("text/html", interactive_requested=False, sec_fetch_dest="iframe")
    assert media == "text/html; charset=utf-8"
    csp = hdrs["Content-Security-Policy"]
    assert csp.startswith("sandbox; ")
    assert "script-src 'none'" in csp
    assert "connect-src 'none'" in csp
    assert "frame-ancestors 'self'" in csp
    assert "frame-src 'none'" in csp
    assert "worker-src 'none'" in csp
    assert "allow-same-origin" not in csp
    assert "allow-top-navigation" not in csp
    assert "allow-popups" not in csp
    assert hdrs["X-Content-Type-Options"] == "nosniff"
    assert hdrs["Referrer-Policy"] == "no-referrer"
    assert hdrs["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "camera=()" in hdrs["Permissions-Policy"]


def test_interactive_double_gate_blocks_top_level_and_svg():
    # Top-level document navigation with ?interactive=1 MUST stay static (redteam #1)
    _, hdrs_doc = build_raw_headers("text/html", interactive_requested=True, sec_fetch_dest="document")
    assert hdrs_doc["Content-Security-Policy"].startswith("sandbox; ")
    assert "script-src 'none'" in hdrs_doc["Content-Security-Policy"]

    # Missing Sec-Fetch-Dest with ?interactive=1 MUST stay static
    _, hdrs_none = build_raw_headers("text/html", interactive_requested=True, sec_fetch_dest=None)
    assert hdrs_none["Content-Security-Policy"].startswith("sandbox; ")
    assert "script-src 'none'" in hdrs_none["Content-Security-Policy"]

    # SVG with ?interactive=1 even inside iframe MUST stay static (redteam #1)
    media_svg, hdrs_svg = build_raw_headers("image/svg+xml", interactive_requested=True, sec_fetch_dest="iframe")
    assert media_svg == "image/svg+xml; charset=utf-8"
    assert hdrs_svg["Content-Security-Policy"].startswith("sandbox; ")
    assert "script-src 'none'" in hdrs_svg["Content-Security-Policy"]

    # Markdown/React/JSON always served as text/plain; charset=utf-8 and static
    for ct in ("text/markdown", "application/vnd.ant.react", "application/json", "text/plain"):
        media, hdrs = build_raw_headers(ct, interactive_requested=True, sec_fetch_dest="iframe")
        assert media == "text/plain; charset=utf-8"
        assert "script-src 'none'" in hdrs["Content-Security-Policy"]

    # ONLY text/html + interactive=1 + Sec-Fetch-Dest: iframe enables sandbox allow-scripts
    media_ok, hdrs_ok = build_raw_headers("text/html", interactive_requested=True, sec_fetch_dest="iframe")
    assert media_ok == "text/html; charset=utf-8"
    csp_ok = hdrs_ok["Content-Security-Policy"]
    assert csp_ok.startswith("sandbox allow-scripts; ")
    assert "allow-same-origin" not in csp_ok
    assert "connect-src 'none'" in csp_ok


def test_raw_endpoint_enforces_sec_fetch_dest_and_file_content_type():
    fake_art = {
        "id": "01900000-0000-7000-8000-000000000001",
        "slug": "demo-canvas",
        "title": "Demo Canvas",
        "content_type": "text/html",
        "content": "<h1>Hello</h1><script>alert(1)</script>",
        "version": 1,
        "content_hash": "abc",
        "available_files": ["Main.dc.html", "canvas.json"],
    }
    client = _make_client()

    with patch("nobrainr.services.artifacts.get_artifact", new=AsyncMock(return_value=fake_art)):
        # Top-level nav ?interactive=1 -> forced static
        r_doc = client.get(
            "/api/artifacts/demo-canvas/raw?interactive=1",
            headers={"Sec-Fetch-Dest": "document"},
        )
        assert r_doc.status_code == 200
        assert r_doc.headers["content-security-policy"].startswith("sandbox; ")
        assert "script-src 'none'" in r_doc.headers["content-security-policy"]
        assert "allow-same-origin" not in r_doc.headers["content-security-policy"]

        # Iframe ?interactive=1 on HTML -> sandbox allow-scripts (no allow-same-origin)
        r_iframe = client.get(
            "/api/artifacts/demo-canvas/raw?interactive=1",
            headers={"Sec-Fetch-Dest": "iframe"},
        )
        assert r_iframe.status_code == 200
        assert r_iframe.headers["content-security-policy"].startswith("sandbox allow-scripts; ")
        assert "allow-same-origin" not in r_iframe.headers["content-security-policy"]

        # Selecting canvas.json inside HTML bundle -> served as text/plain + static CSP
        r_json = client.get(
            "/api/artifacts/demo-canvas/raw?file=canvas.json&interactive=1",
            headers={"Sec-Fetch-Dest": "iframe"},
        )
        assert r_json.status_code == 200
        assert r_json.headers["content-type"].startswith("text/plain")
        assert "script-src 'none'" in r_json.headers["content-security-policy"]

        # Download mode sets Content-Disposition attachment and forces static CSP
        r_dl = client.get(
            "/api/artifacts/demo-canvas/raw?download=1&interactive=1",
            headers={"Sec-Fetch-Dest": "iframe"},
        )
        assert r_dl.status_code == 200
        assert r_dl.headers["content-disposition"] == 'attachment; filename="demo-canvas.html"'
        assert "script-src 'none'" in r_dl.headers["content-security-policy"]

        # Bundled file download preserves filename with slug prefix
        r_dl_file = client.get("/api/artifacts/demo-canvas/raw?file=Main.dc.html&download=1")
        assert r_dl_file.status_code == 200
        assert (
            r_dl_file.headers["content-disposition"]
            == 'attachment; filename="demo-canvas-Main.dc.html"'
        )


def test_build_download_filename_maps_extensions_and_sanitizes():
    assert build_download_filename("bimavo-architecture-map-2026-12", "text/html") == (
        "bimavo-architecture-map-2026-12.html"
    )
    assert build_download_filename("viewer-note", "text/markdown") == "viewer-note.md"
    assert build_download_filename("diagram", "image/svg+xml") == "diagram.svg"
    assert build_download_filename("data", "application/json") == "data.json"
    assert build_download_filename("comp", "application/vnd.ant.react") == "comp.tsx"
    assert build_download_filename("notes", "text/plain") == "notes.txt"
    assert build_download_filename("deck", "text/html", "01-overview.html") == (
        "deck-01-overview.html"
    )
    assert build_download_filename("deck", "text/html", "deck-01.html") == "deck-01.html"
    # Header injection characters stripped from Content-Disposition
    _, hdrs = build_raw_headers(
        "text/html",
        interactive_requested=True,
        sec_fetch_dest="iframe",
        download_filename='bad"\r\nX-Inject: 1.html',
    )
    assert "\r" not in hdrs["Content-Disposition"]
    assert "\n" not in hdrs["Content-Disposition"]
    assert "script-src 'none'" in hdrs["Content-Security-Policy"]


# ──────────────────────────────────────────────
# 3. Prompt-injection hygiene in linked memory (redteam #5)
# ──────────────────────────────────────────────


def test_search_memory_text_contains_no_raw_body_content():
    mem_text = build_search_memory_text(
        slug="lage",
        title="DWG-Lage Vorschau",
        summary="Zwei Varianten fuer die Lage-Erkennung.",
        content_type="text/html",
        source="claude-code",
        tags=["bimavo", "dwg"],
        issue_refs=["bimavo#8257"],
        available_files=["Main.dc.html", "Adresse.dc.html"],
        version=2,
    )
    assert "DWG-Lage Vorschau" in mem_text
    assert "bimavo#8257" in mem_text
    assert "artifact_get(slug='lage')" in mem_text
    assert "<script" not in mem_text
    assert "<html" not in mem_text


def test_content_hash_stable_across_file_key_order():
    h1 = compute_content_hash("text/html", "<p>a</p>", {"b.html": "2", "a.html": "1"})
    h2 = compute_content_hash("text/html", "<p>a</p>", {"a.html": "1", "b.html": "2"})
    h3 = compute_content_hash("text/html", "<p>a</p>", {"a.html": "1", "b.html": "CHANGED"})
    assert h1 == h2
    assert h1 != h3


# ──────────────────────────────────────────────
# 4. Local Claude importer discovery test
# ──────────────────────────────────────────────


def test_importer_discovers_zuordnung_canvas_and_standalone(tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "import_claude_artifacts",
        Path(__file__).resolve().parents[1] / "scripts" / "import_claude_artifacts.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    port = tmp_path / "artefakte-port-2026-12-05"
    (port / "umbau").mkdir(parents=True)
    (port / "lage" / "project").mkdir(parents=True)
    (port / "ZUORDNUNG.md").write_text(
        "| Titel | alt (support) | neu (victor) |\n"
        "|---|---|---|\n"
        "| Umbau nach Verhalten | OLD1 | NEW1 |\n"
        "| DWG-Lage: Vorschau mit Adresse | OLD2 | NEW2 |\n",
        encoding="utf-8",
    )
    (port / "umbau" / "index.html").write_text("<html><title>Umbau</title><body>ok</body></html>", encoding="utf-8")
    (port / "lage" / "project" / "Main.dc.html").write_text("<html>Main</html>", encoding="utf-8")
    (port / "lage" / "project" / "Adresse.dc.html").write_text("<html>Addr</html>", encoding="utf-8")
    (port / "lage" / "project" / "canvas.json").write_text(
        '{"title": "DWG-Lage", "order": ["Main.dc.html", "Adresse.dc.html"], '
        '"boards": {"Main.dc.html": {"title": "#8257 Varianten"}}}',
        encoding="utf-8",
    )

    items = mod.discover_local_artifacts(tmp_path)
    by_slug = {i["slug"]: i for i in items}
    assert set(by_slug.keys()) == {"umbau", "lage"}
    assert by_slug["umbau"]["metadata"]["claude_id_old"] == "OLD1"
    assert by_slug["umbau"]["metadata"]["claude_id_new"] == "NEW1"
    assert by_slug["lage"]["metadata"]["claude_id_new"] == "NEW2"
    assert by_slug["lage"]["issue_refs"] == ["bimavo#8257"]
    assert by_slug["lage"]["metadata"]["board_order"] == ["Main.dc.html", "Adresse.dc.html"]
    assert set(by_slug["lage"]["files"].keys()) == {"Main.dc.html", "Adresse.dc.html", "canvas.json"}


# ──────────────────────────────────────────────
# 5. End-to-end versioning + MCP tool wrapper tests
# ──────────────────────────────────────────────


class _FakeConn:
    """In-memory fake asyncpg connection implementing the exact SQL paths in services/artifacts.py."""

    def __init__(self, state: dict):
        self._state = state

    def transaction(self):
        class _Tx:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, exc_type, exc, tb):
                return False

        return _Tx()

    async def fetchrow(self, sql: str, *args):
        from datetime import datetime, timezone
        import json as _json
        import uuid

        now = datetime.now(timezone.utc)
        if "SELECT * FROM artifacts WHERE slug = $1" in sql:
            return self._state["artifacts"].get(args[0])
        if "INSERT INTO artifacts" in sql:
            (
                slug, title, content_type, content, files_json, content_hash,
                summary, tags, source, issue_refs, meta_json, memory_id, embedding,
            ) = args
            row = {
                "id": uuid.uuid4(),
                "slug": slug,
                "title": title,
                "content_type": content_type,
                "content": content,
                "files": _json.loads(files_json),
                "version": 1,
                "content_hash": content_hash,
                "summary": summary,
                "tags": list(tags),
                "source": source,
                "issue_refs": list(issue_refs),
                "metadata": _json.loads(meta_json),
                "memory_id": memory_id,
                "embedding": embedding,
                "created_at": now,
                "updated_at": now,
            }
            self._state["artifacts"][slug] = row
            return row
        if "UPDATE artifacts" in sql:
            (
                slug, title, content_type, content, files_json, next_version,
                content_hash, summary, tags, source, issue_refs, meta_json, memory_id, embedding,
            ) = args
            row = dict(self._state["artifacts"][slug])
            row.update({
                "title": title,
                "content_type": content_type,
                "content": content,
                "files": _json.loads(files_json),
                "version": next_version,
                "content_hash": content_hash,
                "summary": summary,
                "tags": list(tags),
                "source": source,
                "issue_refs": list(issue_refs),
                "metadata": _json.loads(meta_json),
                "memory_id": memory_id,
                "embedding": embedding,
                "updated_at": now,
            })
            self._state["artifacts"][slug] = row
            return row
        if "FROM artifact_versions" in sql and "AND version = $2" in sql:
            art_id, ver = args
            for v in self._state["versions"]:
                if v["artifact_id"] == art_id and v["version"] == ver:
                    return v
            return None
        raise AssertionError(f"Unexpected fetchrow SQL: {sql}")

    async def execute(self, sql: str, *args):
        from datetime import datetime, timezone
        import json as _json

        if "INSERT INTO artifact_versions" in sql:
            (
                art_id, ver, title, content_type, content, files_json,
                content_hash, summary, tags, source, issue_refs, meta_json, change_note,
            ) = args
            self._state["versions"].append({
                "artifact_id": art_id,
                "version": ver,
                "title": title,
                "content_type": content_type,
                "content": content,
                "files": _json.loads(files_json),
                "content_hash": content_hash,
                "summary": summary,
                "tags": list(tags),
                "source": source,
                "issue_refs": list(issue_refs),
                "metadata": _json.loads(meta_json),
                "change_note": change_note,
                "created_at": datetime.now(timezone.utc),
            })
            return "INSERT 0 1"
        raise AssertionError(f"Unexpected execute SQL: {sql}")

    async def fetchval(self, sql: str, *args):
        if "SELECT COUNT(*) FROM artifact_versions" in sql:
            return sum(1 for v in self._state["versions"] if v["artifact_id"] == args[0])
        if "SELECT id FROM artifacts WHERE slug = $1" in sql:
            art = self._state["artifacts"].get(args[0])
            return art["id"] if art else None
        raise AssertionError(f"Unexpected fetchval SQL: {sql}")

    async def fetch(self, sql: str, *args):
        if "FROM artifact_versions" in sql:
            return sorted(
                [v for v in self._state["versions"] if v["artifact_id"] == args[0]],
                key=lambda x: -x["version"],
            )
        raise AssertionError(f"Unexpected fetch SQL: {sql}")


class _FakePool:
    def __init__(self, state: dict):
        self._state = state

    def acquire(self):
        conn = _FakeConn(self._state)

        class _Ctx:
            async def __aenter__(self_inner):
                return conn

            async def __aexit__(self_inner, exc_type, exc, tb):
                return False

        return _Ctx()


@pytest.mark.asyncio
async def test_store_versioning_idempotency_and_memory_supersede():
    from nobrainr.mcp.server import artifact_get, artifact_store
    from nobrainr.services.artifacts import list_artifact_versions

    state = {"artifacts": {}, "versions": []}
    pool = _FakePool(state)
    store_mem_mock = AsyncMock(side_effect=[
        {"id": "01900000-0000-7000-8000-000000000101"},
        {"id": "01900000-0000-7000-8000-000000000102"},
    ])
    supersede_mock = AsyncMock(return_value=True)

    publish_mock = MagicMock()
    with (
        patch("nobrainr.services.artifacts.get_pool", new=AsyncMock(return_value=pool)),
        patch("nobrainr.services.artifacts._embed_safe", new=AsyncMock(return_value=[0.1] * 4)),
        patch("nobrainr.services.artifacts.queries.store_memory", new=store_mem_mock),
        patch("nobrainr.services.artifacts.queries.supersede_memory", new=supersede_mock),
        patch("nobrainr.services.artifacts.publish", new=publish_mock),
    ):
        # 1. Create v1
        r1 = await artifact_store(
            slug="umbau-test",
            title="Umbau v1",
            content="<h1>v1</h1><script>evil()</script>",
            files={"Main.dc.html": "<h1>Main</h1>"},
            summary="Erster Entwurf",
            tags=["bimavo"],
            source="claude-code",
            issue_refs=["bimavo#8257"],
        )
        assert r1["status"] == "created"
        assert r1["version"] == 1
        assert r1["memory_id"] == "01900000-0000-7000-8000-000000000101"
        # Linked memory MUST NOT contain raw HTML/JS from content
        stored_content = store_mem_mock.call_args_list[0].kwargs["content"]
        assert "evil()" not in stored_content
        assert "<h1>" not in stored_content
        assert "Umbau v1" in stored_content

        # 2. Identical store -> unchanged (idempotent, no version bump, no extra memory)
        r_same = await artifact_store(
            slug="umbau-test",
            title="Umbau v1",
            content="<h1>v1</h1><script>evil()</script>",
            files={"Main.dc.html": "<h1>Main</h1>"},
            summary="Erster Entwurf",
            tags=["bimavo"],
            source="claude-code",
            issue_refs=["bimavo#8257"],
        )
        assert r_same["status"] == "unchanged"
        assert r_same["version"] == 1
        assert store_mem_mock.call_count == 1

        # 3. Update -> v2 + supersede old summary memory
        r2 = await artifact_store(
            slug="umbau-test",
            title="Umbau v2",
            content="<h1>v2</h1>",
            files={"Main.dc.html": "<h1>Main v2</h1>"},
            summary="Zweiter Entwurf",
            tags=["bimavo"],
            source="agy",
            issue_refs=["bimavo#8257"],
            change_note="updated layout",
        )
        assert r2["status"] == "updated"
        assert r2["version"] == 2
        assert r2["memory_id"] == "01900000-0000-7000-8000-000000000102"
        supersede_mock.assert_awaited_once()
        old_id, new_id = supersede_mock.call_args.args
        assert old_id == "01900000-0000-7000-8000-000000000101"
        assert new_id == "01900000-0000-7000-8000-000000000102"

        # 4. Fetch v1 vs v2 and specific file via MCP tool artifact_get
        g_v1 = await artifact_get("umbau-test", version=1)
        assert g_v1["version"] == 1
        assert g_v1["title"] == "Umbau v1"
        assert g_v1["latest_version"] == 2
        assert g_v1["versions_count"] == 2

        g_file = await artifact_get("umbau-test", file="Main.dc.html")
        assert g_file["file"] == "Main.dc.html"
        assert g_file["content"] == "<h1>Main v2</h1>"

        vers = await list_artifact_versions("umbau-test")
        assert [v["version"] for v in vers] == [2, 1]
        assert vers[0]["change_note"] == "updated layout"
        assert publish_mock.call_args_list == [
            (("artifact_stored", {"slug": "umbau-test", "version": 1, "status": "created"}), {}),
            (("artifact_stored", {"slug": "umbau-test", "version": 2, "status": "updated"}), {}),
        ]


# ──────────────────────────────────────────────
# Foreign script/link sources are blocked by the viewer CSP -> reject on store
# ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "html",
    [
        '<script src="https://cdn.tailwindcss.com"></script>',
        "<script src='http://example.org/a.js'></script>",
        "<SCRIPT defer SRC=//cdn.example.org/a.js></SCRIPT>",
        '<script\n  type="module"\n  src=" https://cdn.example.org/a.mjs "></script>',
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter">',
        '<link href="//cdn.example.org/a.css" rel=stylesheet />',
        '<script type="module">import m from "https://esm.sh/mermaid@11"; m.run()</script>',
        '<script type="module">import "https://cdn.example.org/a.mjs"</script>',
        "<script>const m = await import('https://cdn.example.org/a.mjs')</script>",
        '<script type="module">export * from "//cdn.example.org/a.mjs"</script>',
    ],
)
def test_validate_payload_rejects_foreign_script_and_link_sources(html):
    page = f"<!doctype html><html><head>{html}</head><body>Report</body></html>"
    with pytest.raises(ValueError, match="foreign scripts or styles"):
        validate_payload(slug="ok-slug", title="t", content=page)
    # Same rule for HTML boards in a bundle; the message names the file.
    with pytest.raises(ValueError, match="board.html"):
        validate_payload(slug="ok-slug", title="t", content="<p>hi</p>", files={"board.html": page})


@pytest.mark.parametrize(
    "html",
    [
        "<script>const u = 'https://example.org/x.js'; document.title = u</script>",
        '<script src="data:text/javascript,1"></script>',
        '<a href="https://example.org/a.js">Source</a>',
        '<link rel="icon" href="data:image/svg+xml,x">',
        '<link rel="canonical" href="https://example.org/report">',
        '<!-- <script src="https://cdn.example.org/a.js"></script> -->',
        "<pre>&lt;script src=&quot;https://cdn.example.org/a.js&quot;&gt;</pre>",
        '<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    ],
)
def test_validate_payload_accepts_self_contained_html(html):
    page = f"<!doctype html><html><body>{html}</body></html>"
    assert validate_payload(slug="ok-slug", title="t", content=page)[2] == page


def test_foreign_source_check_only_applies_to_html():
    tag = '<script src="https://cdn.example.org/a.js"></script>'
    validate_payload(slug="ok-slug", title="t", content=tag, content_type="text/markdown")
    validate_payload(slug="ok-slug", title="t", content="<p>hi</p>", files={"notes.md": tag})


def test_api_store_answers_400_with_hint_for_foreign_script(monkeypatch):
    monkeypatch.setattr("nobrainr.config.settings.artifact_publish_hint", "Use tools/publish.sh.")
    resp = _make_client().post(
        "/api/artifacts",
        json={"slug": "ok-slug", "title": "t", "content": '<script src="https://cdn.example.org/a.js"></script>'},
    )
    assert resp.status_code == 400
    assert "https://cdn.example.org/a.js" in resp.text
    assert resp.json()["error"].endswith("Inline them into the page. Use tools/publish.sh.")


@pytest.mark.parametrize(
    "page",
    [
        "<script>from" + " " * 50_000 + "</script>",
        "<script>import(" + " " * 50_000 + "</script>",
        "<script>" + "from " * 200_000 + "</script>",
        "".join(f"<link href=//{i}>" for i in range(20_000)),
    ],
    ids=["from-spaces", "import-spaces", "many-from", "many-links"],
)
def test_foreign_source_check_stays_linear(page):
    start = time.process_time()
    find_foreign_sources(page)
    assert time.process_time() - start < 5


@pytest.mark.asyncio
async def test_store_validates_outside_the_event_loop():
    seen = []

    def fake_validate(**kwargs):
        seen.append(threading.current_thread() is threading.main_thread())
        raise ValueError("stop")

    with patch("nobrainr.services.artifacts.validate_payload", new=fake_validate):
        with pytest.raises(ValueError, match="stop"):
            await store_artifact(slug="ok-slug", title="t", content="<p>hi</p>")
    assert seen == [False]
