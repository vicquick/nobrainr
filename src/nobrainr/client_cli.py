#!/usr/bin/env python3
"""Zero-dependency CLI client for nobrainr (Python 3.10+ stdlib only).

Can be installed via ``pip install nobrainr`` (``nobrainr-cli``) or copied as a
single standalone executable anywhere Python 3.10+ is available.

Environment variables:
    NOBRAINR_URL      Base URL of the nobrainr server (default: http://localhost:8420)
    NOBRAINR_API_KEY  Optional Bearer token for authenticated deployments
    NOBRAINR_MACHINE  Source machine identifier (default: socket.gethostname())
    NOBRAINR_TIMEOUT  HTTP timeout in seconds (default: 30)
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://localhost:8420"
DEFAULT_TIMEOUT = 30.0


class NobrainrError(RuntimeError):
    """Raised when a nobrainr server call or local validation fails."""


def _csv(value: str | None) -> list[str] | None:
    if not value:
        return None
    items = [part.strip() for part in value.split(",") if part.strip()]
    return items or None


def _one_line(text: Any, limit: int = 140) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _parse_mcp_body(raw: bytes, content_type: str) -> dict[str, Any]:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    if "text/event-stream" in content_type or text.startswith("event:") or text.startswith("data:"):
        last_payload: dict[str, Any] | None = None
        for line in text.splitlines():
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if not chunk:
                    continue
                try:
                    last_payload = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
        if last_payload is not None:
            return last_payload
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise NobrainrError(f"Invalid JSON response from server: {exc}") from exc
    if not isinstance(parsed, dict):
        return {"result": parsed}
    return parsed


def _unwrap_mcp_result(payload: dict[str, Any]) -> Any:
    if "error" in payload and payload["error"]:
        err = payload["error"]
        if isinstance(err, dict):
            msg = err.get("message") or json.dumps(err)
            code = err.get("code")
            raise NobrainrError(f"MCP error ({code}): {msg}")
        raise NobrainrError(f"MCP error: {err}")
    result = payload.get("result", payload)
    if isinstance(result, dict):
        if result.get("isError"):
            content = result.get("content") or []
            msg = (
                content[0].get("text")
                if content and isinstance(content[0], dict)
                else json.dumps(result)
            )
            raise NobrainrError(f"Tool error: {msg}")
        if "structuredContent" in result and result["structuredContent"] is not None:
            sc = result["structuredContent"]
            if isinstance(sc, dict) and list(sc.keys()) == ["result"]:
                return sc["result"]
            return sc
        content = result.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            if isinstance(first, dict) and "text" in first:
                txt = first["text"]
                if isinstance(txt, str):
                    try:
                        return json.loads(txt)
                    except json.JSONDecodeError:
                        return txt
    return result


class NobrainrClient:
    """Minimal stdlib HTTP + MCP Streamable HTTP JSON-RPC 2.0 client."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
    ) -> None:
        url = (base_url or os.environ.get("NOBRAINR_URL") or DEFAULT_URL).rstrip("/")
        self.base_url = url
        self.api_key = api_key if api_key is not None else os.environ.get("NOBRAINR_API_KEY")
        self.timeout = (
            float(timeout)
            if timeout is not None
            else float(os.environ.get("NOBRAINR_TIMEOUT") or DEFAULT_TIMEOUT)
        )
        self._req_id = 0

    def _headers(self, accept: str = "application/json, text/event-stream") -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": "nobrainr-cli/0.2",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        self._req_id += 1
        clean_args = {k: v for k, v in (arguments or {}).items() if v is not None}
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": clean_args},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/mcp",
            data=body,
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise NobrainrError(f"HTTP {exc.code} calling {name}: {detail[:300]}") from exc
        except urllib.error.URLError as exc:
            raise NobrainrError(f"Connection failed ({self.base_url}/mcp): {exc.reason}") from exc
        except TimeoutError as exc:
            raise NobrainrError(f"Request timed out after {self.timeout:.0f}s calling {name}") from exc

        payload = _parse_mcp_body(raw, ctype)
        return _unwrap_mcp_result(payload)


def check_allowlist(recipients: list[str], allowlist_path: Path) -> None:
    """Verify every recipient matches at least one fnmatch pattern in allowlist_path."""
    if not allowlist_path.is_file():
        raise NobrainrError(f"Allowlist file not found: {allowlist_path}")
    patterns: list[str] = []
    for raw_line in allowlist_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    if not patterns:
        raise NobrainrError(f"Allowlist file is empty: {allowlist_path}")
    blocked = [r for r in recipients if not any(fnmatch.fnmatch(r, p) for p in patterns)]
    if blocked:
        raise NobrainrError(
            f"Recipient(s) blocked by allowlist ({allowlist_path}): {', '.join(blocked)}"
        )


def _emit(data: Any, as_json: bool, formatter: Any) -> int:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    out = formatter(data)
    if out:
        print(out)
    return 0


def _default_machine(explicit: str | None) -> str:
    return explicit or os.environ.get("NOBRAINR_MACHINE") or socket.gethostname()


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _cmd_search(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "memory_search",
        {
            "query": args.query,
            "limit": args.limit,
            "tags": _csv(args.tags),
            "category": args.category,
        },
    )

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("results", []) if isinstance(data, dict) else []
        if not items:
            return "(no results)"
        lines = []
        for item in items:
            mid = item.get("id", "?")
            sim = item.get("similarity", item.get("score"))
            sim_str = f"sim={float(sim):.2f}" if isinstance(sim, (int, float)) else "sim=-"
            summary = item.get("summary") or item.get("content") or ""
            lines.append(f"{mid} | {sim_str} | {_one_line(summary, 140)}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_get(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("memory_get", {"memory_id": args.id})

    def fmt(data: Any) -> str:
        if not data:
            return "(not found)"
        if not isinstance(data, dict):
            return str(data)[: args.max_chars]
        header = (
            f"id: {data.get('id', args.id)}\n"
            f"category: {data.get('category') or '-'} | tags: {', '.join(data.get('tags') or [])}\n"
            f"summary: {data.get('summary') or '-'}\n"
            "---\n"
        )
        body = str(data.get("content") or "")
        if len(body) > args.max_chars:
            body = body[: args.max_chars] + f"\n… [truncated at {args.max_chars} chars]"
        return header + body

    return _emit(res, args.json, fmt)


def _cmd_store(client: NobrainrClient, args: argparse.Namespace) -> int:
    content = sys.stdin.read() if args.stdin else args.content
    if not content or not content.strip():
        raise NobrainrError("Content is required (pass positional text or --stdin).")
    res = client.call_tool(
        "memory_store",
        {
            "content": content,
            "tags": _csv(args.tags),
            "category": args.category,
            "source_machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            return f"stored {data.get('id', '?')} ({data.get('status', 'ok')})"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_decision_store(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "decision_store",
        {
            "scope": args.scope,
            "decision": args.decision,
            "rationale": args.rationale,
            "alternatives_rejected": _csv(args.rejected),
            "tags": _csv(args.tags),
            "source_machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            return f"decision stored {data.get('id', '?')} [scope={args.scope}]"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_decision_search(client: NobrainrClient, args: argparse.Namespace) -> int:
    query = f"{args.scope} {args.query}".strip() if args.scope else args.query
    res = client.call_tool("decision_search", {"query": query})

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("results", []) if isinstance(data, dict) else []
        items = items[: args.limit]
        if not items:
            return "(no decisions)"
        lines = []
        for item in items:
            mid = item.get("id", "?")
            summary = item.get("summary") or item.get("content") or ""
            lines.append(f"{mid} | {_one_line(summary, 140)}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_error_store(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "error_store",
        {
            "error_signature": args.signature,
            "root_cause": args.root_cause,
            "fix": args.fix,
            "prevention": args.prevention,
            "tags": _csv(args.tags),
            "source_machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            return f"error stored {data.get('id', '?')}"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_error_search(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "error_search",
        {"error_text": args.query, "limit": args.limit},
    )

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("results", []) if isinstance(data, dict) else []
        if not items:
            return "(no matching errors)"
        lines = []
        for item in items:
            mid = item.get("id", "?")
            summary = item.get("summary") or item.get("content") or ""
            lines.append(f"{mid} | {_one_line(summary, 140)}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_inbox(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("msg_inbox", {"agent": args.agent, "limit": args.limit})

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("messages", []) if isinstance(data, dict) else []
        if not items:
            return "(inbox empty)"
        lines = []
        for msg in items:
            mid = msg.get("id", "?")
            sender = msg.get("from_agent") or msg.get("from") or "?"
            subj = msg.get("subject") or msg.get("summary") or ""
            lines.append(f"{mid} | from={sender} | {_one_line(subj, 120)}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_send(client: NobrainrClient, args: argparse.Namespace) -> int:
    recipients = _csv(args.to)
    if not recipients:
        raise NobrainrError("At least one recipient is required (--to).")
    if args.allowlist:
        check_allowlist(recipients, Path(args.allowlist))
    body = sys.stdin.read() if args.stdin else args.body
    if not body or not body.strip():
        raise NobrainrError("Message body is required (--body or --stdin).")
    to_arg: str | list[str] = recipients[0] if len(recipients) == 1 else recipients
    res = client.call_tool(
        "msg_send",
        {
            "from_agent": args.from_agent,
            "to": to_arg,
            "subject": args.subject,
            "body": body,
            "reply_to": args.reply_to,
            "machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            mid = data.get("memory_id") or data.get("id") or "?"
            return f"sent {mid} -> {', '.join(recipients)}"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_artifact_store(client: NobrainrClient, args: argparse.Namespace) -> int:
    if args.file:
        path = Path(args.file)
        if not path.is_file():
            raise NobrainrError(f"Artifact file not found: {path}")
        content = path.read_text(encoding="utf-8")
    elif args.stdin:
        content = sys.stdin.read()
    else:
        raise NobrainrError("Provide --file <path> or --stdin for artifact content.")

    res = client.call_tool(
        "artifact_store",
        {
            "slug": args.slug,
            "title": args.title,
            "content": content,
            "content_type": args.content_type,
            "summary": args.summary,
            "tags": _csv(args.tags),
            "issue_refs": _csv(args.issue_refs),
            "source": args.source,
            "source_machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            slug = data.get("slug", args.slug)
            ver = data.get("version", "?")
            url = data.get("url") or f"{client.base_url}/artifacts/{slug}"
            return f"artifact {slug} v{ver} ({len(content)} chars) -> {url}"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_artifact_list(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "artifact_list",
        {
            "limit": args.limit,
            "tag": args.tag,
            "source": args.source,
        },
    )

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("artifacts", []) if isinstance(data, dict) else []
        if not items:
            return "(no artifacts)"
        lines = []
        for art in items:
            slug = art.get("slug", "?")
            ver = art.get("version", "?")
            title = art.get("title") or art.get("summary") or ""
            lines.append(f"{slug} (v{ver}) | {_one_line(title, 120)}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_artifact_get(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "artifact_get",
        {"slug": args.slug, "version": args.version, "include_content": True},
    )
    if args.out and isinstance(res, dict):
        content = res.get("content") or ""
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(str(content), encoding="utf-8")
        if not args.json:
            print(f"wrote {len(str(content))} chars -> {out_path}")
            return 0

    def fmt(data: Any) -> str:
        if not isinstance(data, dict):
            return str(data)
        return (
            f"{data.get('slug', args.slug)} (v{data.get('version', '?')}) — "
            f"{data.get('title') or '-'}\n"
            f"type: {data.get('content_type') or '-'} | "
            f"chars: {len(str(data.get('content') or ''))}"
        )

    return _emit(res, args.json, fmt)


def _cmd_handoff_create(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "handoff_create",
        {
            "task_summary": args.summary,
            "status": args.status,
            "next_steps": args.next_step,
            "blockers": args.blocker,
            "source_machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            return f"handoff created {data.get('id', '?')} [{args.status}]"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_handoff_pickup(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "handoff_pickup",
        {"source_machine": args.machine, "limit": args.limit},
    )

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("handoffs", []) if isinstance(data, dict) else []
        if not items:
            return "(no open handoffs)"
        lines = []
        for item in items:
            mid = item.get("id", "?")
            summary = item.get("summary") or item.get("content") or ""
            lines.append(f"{mid} | {_one_line(summary, 140)}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_web(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("web_search", {"query": args.query, "count": args.limit})

    def fmt(data: Any) -> str:
        items = data if isinstance(data, list) else data.get("results", []) if isinstance(data, dict) else []
        if not items:
            return "(no web results)"
        lines = []
        for item in items:
            title = _one_line(item.get("title") or "", 80)
            url = item.get("url") or ""
            lines.append(f"{title} | {url}")
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_crawl(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("crawl_page", {"url": args.url})

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            md = str(data.get("markdown") or data.get("content") or "")
        else:
            md = str(data or "")
        if len(md) > args.max_chars:
            md = md[: args.max_chars] + f"\n… [truncated at {args.max_chars} chars]"
        return md

    return _emit(res, args.json, fmt)


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nobrainr-cli",
        description="Zero-dependency CLI client for nobrainr (summary-first output by default).",
    )
    parser.add_argument("--url", default=None, help="nobrainr base URL (default: $NOBRAINR_URL or http://localhost:8420)")
    parser.add_argument("--api-key", default=None, help="Bearer token (default: $NOBRAINR_API_KEY)")
    parser.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds (default: 30)")

    sub = parser.add_subparsers(dest="command", required=True)

    # search
    p = sub.add_parser("search", help="Semantic search across memories")
    p.add_argument("query", help="Search query")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--tags", help="Comma-separated tags filter")
    p.add_argument("--category", help="Category filter")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_search)

    # get
    p = sub.add_parser("get", help="Fetch a memory by ID")
    p.add_argument("id", help="Memory UUID")
    p.add_argument("--max-chars", type=int, default=6000, help="Max content characters (default: 6000)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_get)

    # store
    p = sub.add_parser("store", help="Store a new memory")
    p.add_argument("content", nargs="?", help="Memory content (or use --stdin)")
    p.add_argument("--tags", help="Comma-separated tags")
    p.add_argument("--category", default="insight", help="Category (default: insight)")
    p.add_argument("--machine", help="Source machine (default: $NOBRAINR_MACHINE or hostname)")
    p.add_argument("--stdin", action="store_true", help="Read content from stdin")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_store)

    # decision-store
    p = sub.add_parser("decision-store", help="Store an architectural/design decision")
    p.add_argument("--scope", required=True, help="Decision scope (e.g. api, infra, frontend)")
    p.add_argument("--decision", required=True, help="What was decided")
    p.add_argument("--rationale", required=True, help="Why this option was chosen")
    p.add_argument("--rejected", help="Comma-separated rejected alternatives")
    p.add_argument("--tags", help="Comma-separated tags")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_decision_store)

    # decision-search
    p = sub.add_parser("decision-search", help="Search stored decisions")
    p.add_argument("query", help="Search query")
    p.add_argument("--scope", help="Optional scope prefix")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_decision_search)

    # error-store
    p = sub.add_parser("error-store", help="Store a solved error pattern")
    p.add_argument("--signature", required=True, help="Error signature / message")
    p.add_argument("--root-cause", required=True, help="Root cause")
    p.add_argument("--fix", required=True, help="How it was fixed")
    p.add_argument("--prevention", help="How to prevent recurrence")
    p.add_argument("--tags", help="Comma-separated tags")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_error_store)

    # error-search
    p = sub.add_parser("error-search", help="Search past solved errors")
    p.add_argument("query", help="Error text or signature")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_error_search)

    # inbox
    p = sub.add_parser("inbox", help="Read unread messages for an agent")
    p.add_argument("agent", help="Agent name")
    p.add_argument("--limit", type=int, default=10, help="Max messages (default: 10)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_inbox)

    # send
    p = sub.add_parser("send", help="Send a message to one or more agents")
    p.add_argument("--from", dest="from_agent", required=True, help="Sender agent name")
    p.add_argument("--to", required=True, help="Comma-separated recipient agent names")
    p.add_argument("--subject", required=True, help="Message subject")
    p.add_argument("--body", help="Message body (or use --stdin)")
    p.add_argument("--stdin", action="store_true", help="Read body from stdin")
    p.add_argument("--reply-to", help="Optional memory ID being replied to")
    p.add_argument("--allowlist", help="Optional path to fnmatch recipient allowlist file")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_send)

    # artifact-store
    p = sub.add_parser("artifact-store", help="Publish an artifact directly from disk or stdin")
    p.add_argument("--slug", required=True, help="URL-safe artifact slug")
    p.add_argument("--title", required=True, help="Artifact title")
    p.add_argument("--file", help="Path to artifact file on disk")
    p.add_argument("--stdin", action="store_true", help="Read artifact content from stdin")
    p.add_argument("--content-type", default="text/html", help="MIME type (default: text/html)")
    p.add_argument("--summary", help="Short summary")
    p.add_argument("--tags", help="Comma-separated tags")
    p.add_argument("--issue-refs", help="Comma-separated issue references")
    p.add_argument("--source", help="Source label")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_artifact_store)

    # artifact-list
    p = sub.add_parser("artifact-list", help="List published artifacts")
    p.add_argument("--limit", type=int, default=20, help="Max artifacts (default: 20)")
    p.add_argument("--tag", help="Filter by tag")
    p.add_argument("--source", help="Filter by source")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_artifact_list)

    # artifact-get
    p = sub.add_parser("artifact-get", help="Fetch an artifact by slug")
    p.add_argument("slug", help="Artifact slug")
    p.add_argument("--version", type=int, help="Specific version number")
    p.add_argument("--out", help="Write artifact content directly to a file")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_artifact_get)

    # handoff-create
    p = sub.add_parser("handoff-create", help="Create a session handoff record")
    p.add_argument("--summary", required=True, help="Task summary")
    p.add_argument("--status", required=True, help="Current status")
    p.add_argument("--next-step", required=True, help="Recommended next step")
    p.add_argument("--blocker", help="Optional blocker description")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_handoff_create)

    # handoff-pickup
    p = sub.add_parser("handoff-pickup", help="List open session handoffs")
    p.add_argument("--limit", type=int, default=5, help="Max handoffs (default: 5)")
    p.add_argument("--machine", help="Optional machine filter")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_handoff_pickup)

    # web
    p = sub.add_parser("web", help="Run a web search via nobrainr")
    p.add_argument("query", help="Search query")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_web)

    # crawl
    p = sub.add_parser("crawl", help="Crawl a URL and return markdown")
    p.add_argument("url", help="URL to crawl")
    p.add_argument("--max-chars", type=int, default=8000, help="Max markdown chars (default: 8000)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_crawl)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    client = NobrainrClient(base_url=args.url, api_key=args.api_key, timeout=args.timeout)
    try:
        return int(args.func(client, args))
    except NobrainrError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
