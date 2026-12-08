#!/usr/bin/env python3
"""Import local Claude Code / Design Canvas artifacts into nobrainr via POST /api/artifacts.

Idempotent: unchanged content_hash + metadata returns status="unchanged" without
bumping version. Designed to port:
  - /root/ops/plaene/artefakte-port-2026-12-05/ (ZUORDNUNG.md + lage, modellvergleich, umbau, umwandlung)
  - /root/ops/plaene/artefakte-port-2026-12-02/ (audit-bericht, digest, lp8)
  - /root/ops/plaene/digest/vorschau-2026-11-15.html

Usage:
  python3 scripts/import_claude_artifacts.py --dry-run
  python3 scripts/import_claude_artifacts.py --api https://mcp.budinic.art
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_ISSUE_RE = re.compile(r"#(\d{3,6})\b")

# Map ZUORDNUNG.md titles (lowercased substring) -> directory slug
_ZUORDNUNG_SLUG_HINTS: tuple[tuple[str, str], ...] = (
    ("umbau", "umbau"),
    ("umwandlung", "umwandlung"),
    ("dwg-lage", "lage"),
    ("modellvergleich", "modellvergleich"),
)


def parse_zuordnung_md(path: Path) -> dict[str, dict[str, str]]:
    """Parse ZUORDNUNG.md markdown table into {slug: {title, claude_id_old, claude_id_new}}."""
    if not path.is_file():
        return {}
    mapping: dict[str, dict[str, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("|") or line.startswith("|---") or "| Titel |" in line:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        title, old_id, new_id = cells[0], cells[1], cells[2]
        low = title.lower()
        for hint, slug in _ZUORDNUNG_SLUG_HINTS:
            if hint in low:
                mapping[slug] = {
                    "title": title,
                    "claude_id_old": old_id,
                    "claude_id_new": new_id,
                }
                break
    return mapping


def _extract_issue_refs(*texts: str) -> list[str]:
    found: set[str] = set()
    for t in texts:
        for m in _ISSUE_RE.finditer(t or ""):
            found.add(f"bimavo#{m.group(1)}")
    return sorted(found)


def _extract_html_title(html: str) -> str | None:
    m = re.search(r"<title>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else None


def _load_canvas_project(
    *,
    slug: str,
    project_dir: Path,
    default_title: str,
    tags: list[str],
    extra_meta: dict[str, Any],
) -> dict[str, Any] | None:
    if not project_dir.is_dir():
        return None
    canvas_path = project_dir / "canvas.json"
    canvas_data: dict[str, Any] = {}
    if canvas_path.is_file():
        try:
            canvas_data = json.loads(canvas_path.read_text(encoding="utf-8"))
        except ValueError:
            canvas_data = {}

    files: dict[str, str] = {}
    for p in sorted(project_dir.iterdir()):
        if not p.is_file():
            continue
        if p.name.endswith((".dc.html", ".html", ".json")):
            files[p.name] = p.read_text(encoding="utf-8")
    if not files:
        return None

    board_order: list[str] = []
    if isinstance(canvas_data.get("order"), list):
        board_order = [str(x) for x in canvas_data["order"] if str(x) in files]
    for fn in sorted(files):
        if fn.endswith(".html") and fn not in board_order:
            board_order.append(fn)

    entry_file = board_order[0] if board_order else sorted(files)[0]
    title = extra_meta.get("title") or canvas_data.get("title") or default_title
    boards_meta = canvas_data.get("boards") if isinstance(canvas_data.get("boards"), dict) else {}
    board_titles = [
        str(b.get("title", ""))
        for b in boards_meta.values()
        if isinstance(b, dict) and b.get("title")
    ]
    issue_refs = _extract_issue_refs(title, *board_titles)
    summary = (
        f"Claude Design Canvas ({len(board_order)} board(s): {', '.join(board_order)})"
        + (f" — {'; '.join(board_titles[:4])}" if board_titles else "")
    )
    meta = {
        **{k: v for k, v in extra_meta.items() if k != "title"},
        "board_order": board_order,
        "origin_path": str(project_dir),
    }
    return {
        "slug": slug,
        "title": title,
        "content_type": "text/html",
        "content": files[entry_file],
        "files": files,
        "summary": summary[:1000],
        "tags": sorted({"bimavo", "claude-port", "design-canvas", *tags}),
        "source": "claude-code",
        "issue_refs": issue_refs,
        "metadata": meta,
        "source_machine": "bimavo",
    }


def _load_single_html(
    *,
    slug: str,
    html_path: Path,
    default_title: str,
    tags: list[str],
    extra_meta: dict[str, Any],
) -> dict[str, Any] | None:
    if not html_path.is_file():
        return None
    content = html_path.read_text(encoding="utf-8")
    title = extra_meta.get("title") or _extract_html_title(content) or default_title
    issue_refs = _extract_issue_refs(title)
    meta = {
        **{k: v for k, v in extra_meta.items() if k != "title"},
        "origin_path": str(html_path),
    }
    return {
        "slug": slug,
        "title": title,
        "content_type": "text/html",
        "content": content,
        "files": {},
        "summary": f"Ported standalone HTML artifact from Claude Code ({html_path.name}).",
        "tags": sorted({"bimavo", "claude-port", "html", *tags}),
        "source": "claude-code",
        "issue_refs": issue_refs,
        "metadata": meta,
        "source_machine": "bimavo",
    }


def discover_local_artifacts(plaene_root: Path) -> list[dict[str, Any]]:
    """Discover local Claude artifacts under /root/ops/plaene."""
    items: list[dict[str, Any]] = []

    port_1205 = plaene_root / "artefakte-port-2026-12-05"
    zuordnung = parse_zuordnung_md(port_1205 / "ZUORDNUNG.md")

    # 1. Primary 2026-12-05 Claude port (4 artifacts with ZUORDNUNG.md IDs)
    for slug, rel, kind, default_title, extra_tags in (
        ("umbau", "umbau/index.html", "html", "Umbau nach Verhalten", ["umbau", "architektur"]),
        ("umwandlung", "umwandlung/project", "canvas", "Modell-Umwandlung: Animation + Symbol", ["umwandlung", "viewer"]),
        ("lage", "lage/project", "canvas", "DWG-Lage: Vorschau mit Adresse und Umrechnen", ["dwg", "lage"]),
        ("modellvergleich", "modellvergleich/project", "canvas", "Modellvergleich – Ablauf im Viewer", ["modellvergleich", "viewer"]),
    ):
        extra = zuordnung.get(slug, {})
        target = port_1205 / rel
        art = (
            _load_single_html(slug=slug, html_path=target, default_title=default_title, tags=extra_tags, extra_meta=extra)
            if kind == "html"
            else _load_canvas_project(slug=slug, project_dir=target, default_title=default_title, tags=extra_tags, extra_meta=extra)
        )
        if art is not None:
            items.append(art)

    # 2. Additional 2026-12-02 Claude artifacts + digest preview
    port_1202 = plaene_root / "artefakte-port-2026-12-02"
    for slug, target, kind, default_title, extra_tags in (
        ("audit-bericht", port_1202 / "audit/audit-bericht.html", "html", "Regressions-Audit Bericht", ["audit", "regression"]),
        ("digest", port_1202 / "digest/project", "canvas", "Morning Digest Entwurf", ["digest"]),
        ("lp8", port_1202 / "lp8/project", "canvas", "LP8 Bauueberwachung Entwurf", ["lp8"]),
        ("digest-vorschau-2026-11-15", plaene_root / "digest/vorschau-2026-11-15.html", "html", "Daily Digest Vorschau 2026-11-15", ["digest"]),
    ):
        art = (
            _load_single_html(slug=slug, html_path=target, default_title=default_title, tags=extra_tags, extra_meta={})
            if kind == "html"
            else _load_canvas_project(slug=slug, project_dir=target, default_title=default_title, tags=extra_tags, extra_meta={})
        )
        if art is not None:
            items.append(art)

    return items


def push_artifact(api_base: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = api_base.rstrip("/") + "/api/artifacts"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import local Claude artifacts into nobrainr")
    parser.add_argument("--root", default="/root/ops/plaene", help="Local plaene root directory")
    parser.add_argument("--api", default=os.environ.get("NOBRAINR_API", "https://mcp.budinic.art"))
    parser.add_argument("--dry-run", action="store_true", help="Discover and print without posting")
    args = parser.parse_args(argv)

    items = discover_local_artifacts(Path(args.root))
    print(f"discovered={len(items)} root={args.root}")
    for item in items:
        bytes_main = len(item["content"].encode("utf-8"))
        n_files = len(item["files"])
        if args.dry_run:
            print(
                f"DRY-RUN slug={item['slug']} files={n_files} bytes={bytes_main} "
                f"issues={item['issue_refs']} claude_new={item['metadata'].get('claude_id_new', '-')}"
            )
            continue
        try:
            res = push_artifact(args.api, item)
            print(
                f"IMPORTED slug={res.get('slug')} status={res.get('status')} "
                f"v={res.get('version')} files={len(res.get('available_files') or [])} "
                f"memory_id={res.get('memory_id')}"
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            print(f"ERROR slug={item['slug']} http={exc.code} body={err_body}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
