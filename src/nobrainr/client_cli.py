#!/usr/bin/env python3
"""Zero-dependency CLI client for nobrainr (Python 3.10+ stdlib only).

Can be installed via ``pip install nobrainr`` (``nobrainr-cli``) or copied as a
single standalone executable anywhere Python 3.10+ is available.

Environment variables:
    NOBRAINR_URL      Base URL of the nobrainr server (default: http://localhost:8420)
    NOBRAINR_API_KEY  Optional Bearer token for authenticated deployments
    NOBRAINR_MACHINE  Source machine identifier (default: socket.gethostname())
    NOBRAINR_TIMEOUT  HTTP timeout in seconds (default: 30)
    NOBRAINR_AGENT    Default agent name for ``inbox``/``send``/``presence``/``wait``
    Exit codes: 0 ok, 1 server/tool/validation error, 2 usage, 3 ``wait`` timed out.
    NOBRAINR_CONFIG   Optional KEY=VALUE file with the variables above
                      (default: ~/.config/nobrainr/cli.env). Real environment wins.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "http://localhost:8420"
DEFAULT_TIMEOUT = 30.0
__version__ = "0.3.1"
CONFIG_KEYS = (
    "NOBRAINR_URL",
    "NOBRAINR_API_KEY",
    "NOBRAINR_MACHINE",
    "NOBRAINR_TIMEOUT",
    "NOBRAINR_AGENT",
    "NOBRAINR_PROJECT",
)


def load_config(path: str | None = None) -> Path | None:
    """Fill unset NOBRAINR_* variables from a KEY=VALUE file. Returns the file used."""
    cfg = Path(
        path
        or os.environ.get("NOBRAINR_CONFIG")
        or Path.home() / ".config" / "nobrainr" / "cli.env"
    ).expanduser()
    if not cfg.is_file():
        return None
    for raw_line in cfg.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        if key in CONFIG_KEYS and not os.environ.get(key):
            os.environ[key] = value
    return cfg


class NobrainrError(RuntimeError):
    """Raised when a nobrainr server call or local validation fails."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the Authorization header must never travel to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect to {newurl} refused (set NOBRAINR_URL to the final URL)", headers, fp
        )


_OPENER = urllib.request.build_opener(_NoRedirect)


def _urlopen(req: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(req, timeout=timeout)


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


def _check_tool_error(result: Any) -> Any:
    """nobrainr tools report refusals as a normal result {"error": "..."}: treat as failure."""
    if isinstance(result, dict) and result.get("error"):
        err = result["error"]
        raise NobrainrError(f"Tool refused: {err if isinstance(err, str) else json.dumps(err)}")
    return result


def _unwrap_mcp_result(payload: dict[str, Any]) -> Any:
    if not payload:
        raise NobrainrError("Empty response from server (no JSON-RPC result)")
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
        self._session_id: str | None = None
        self._initialized = False

    def _headers(self, accept: str = "application/json, text/event-stream") -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": f"nobrainr-cli/{__version__}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _post(self, payload: dict[str, Any], label: str) -> tuple[dict[str, Any], dict[str, str]]:
        headers = self._headers()
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            f"{self.base_url}/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        want_id = payload.get("id")
        try:
            with _urlopen(req, timeout=self.timeout) as resp:
                ctype = resp.headers.get("Content-Type", "")
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if want_id is None:
                    return {}, resp_headers
                if "text/event-stream" in ctype:
                    # Stop at the first JSON-RPC answer for our id: proxies keep the stream open.
                    # Keep-alive pings reset the socket timeout, so enforce the total deadline here.
                    deadline = time.monotonic() + self.timeout
                    for raw_line in resp:
                        if time.monotonic() > deadline:
                            raise NobrainrError(
                                f"Request timed out after {self.timeout:.0f}s calling {label} (stream kept alive)"
                            )
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line.startswith("data:"):
                            continue
                        try:
                            msg = json.loads(line[5:].strip())
                        except json.JSONDecodeError:
                            continue
                        if isinstance(msg, dict) and msg.get("id") == want_id:
                            return msg, resp_headers
                    raise NobrainrError(f"Stream ended without an answer for request {want_id} ({label})")
                body = _parse_mcp_body(resp.read(), ctype)
                if not body:
                    raise NobrainrError(f"Empty response body ({label})")
                if body.get("id") != want_id:
                    raise NobrainrError(
                        f"Answer id {body.get('id')!r} does not match request id {want_id!r} ({label})"
                    )
                return body, resp_headers
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise NobrainrError(f"HTTP {exc.code} calling {label}: {detail[:300]}") from exc
        except urllib.error.URLError as exc:
            raise NobrainrError(f"Connection failed ({self.base_url}/mcp): {exc.reason}") from exc
        except TimeoutError as exc:
            raise NobrainrError(f"Request timed out after {self.timeout:.0f}s calling {label}") from exc

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def initialize(self) -> None:
        """MCP handshake. Stateless servers ignore it; stateful proxies need the session id."""
        if self._initialized:
            return
        self._initialized = True
        try:
            _, hdrs = self._post(
                {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "nobrainr-cli", "version": __version__},
                    },
                },
                "initialize",
            )
        except NobrainrError:
            return  # server without handshake support: plain stateless calls still work
        self._session_id = hdrs.get("mcp-session-id")
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, "initialized")
        except NobrainrError:
            pass

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.initialize()
        payload, _ = self._post(
            {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": params or {}},
            method,
        )
        return _unwrap_mcp_result(payload)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        clean_args = {k: v for k, v in (arguments or {}).items() if v is not None}
        self.initialize()
        payload, _ = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": name, "arguments": clean_args},
            },
            name,
        )
        return _check_tool_error(_unwrap_mcp_result(payload))

    def list_tools(self) -> list[dict[str, Any]]:
        res = self.request("tools/list")
        if isinstance(res, dict):
            return list(res.get("tools") or [])
        return []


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


def _mid(data: dict[str, Any]) -> str:
    return str(data.get("memory_id") or data.get("id") or data.get("queue_id") or "?")


def _default_agent(explicit: str | None, what: str) -> str:
    agent = explicit or os.environ.get("NOBRAINR_AGENT")
    if not agent:
        raise NobrainrError(f"{what}: agent name required (argument/--from or $NOBRAINR_AGENT).")
    return agent


def _items(data: Any, *keys: str) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in keys:
            val = data.get(key)
            if isinstance(val, list):
                return val
    return []


def _parse_kv(pairs: list[str]) -> dict[str, Any]:
    """key=value, key:int=5, key:float=0.5, key:bool=true, key:list=a,b, key:json={...}; key= is omitted."""
    out: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            raise NobrainrError(f"Argument must be key=value: {pair!r}")
        key, _, raw = pair.partition("=")
        key, _, typ = key.partition(":")
        if not key:
            raise NobrainrError(f"Empty key in {pair!r}")
        if raw == "":
            continue  # key= means "not set"; send nothing rather than an empty string
        if typ in ("", "str"):
            val: Any = raw
        elif typ == "int":
            val = int(raw)
        elif typ == "float":
            val = float(raw)
        elif typ == "bool":
            val = raw.strip().lower() in ("1", "true", "yes", "ja", "on")
        elif typ == "list":
            val = _csv(raw) or []
        elif typ == "json":
            val = json.loads(raw)
        else:
            raise NobrainrError(f"Unknown type {typ!r} in {pair!r} (str|int|float|bool|list|json)")
        out[key] = val
    return out


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _project(args: argparse.Namespace) -> str | None:
    """Session project for search/brief: --alle = none; else --project, NOBRAINR_PROJECT,
    NOBRAINR_AGENT (a role like bimavo-cto names its project), then the working directory.
    The server resolves the hint; one it does not know filters nothing."""
    if getattr(args, "alle", False):
        return None
    for value in (getattr(args, "project", None), os.environ.get("NOBRAINR_PROJECT"),
                  os.environ.get("NOBRAINR_AGENT")):
        if value and value.strip():
            return value.strip()
    try:
        return os.getcwd()
    except OSError:
        return None


def _with_project(payload: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    proj = _project(args)
    if proj:
        payload["project"] = proj
    return payload


def _add_project_args(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--project", help="Project to search in (default: NOBRAINR_PROJECT, NOBRAINR_AGENT, cwd)")
    g.add_argument("--alle", action="store_true", help="Search all projects (no project filter)")


def _cmd_search(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "memory_search",
        _with_project(
            {
                "query": args.query,
                "limit": args.limit,
                "tags": _csv(args.tags),
                "category": args.category,
            },
            args,
        ),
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


def _session_metadata() -> dict[str, str] | None:
    """Which agent session wrote this: leads from a memory back to its transcript."""
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()
    return {"session_id": session[:80], "session_host": socket.gethostname()} if session else None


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
            **({"metadata": meta} if (meta := _session_metadata()) else {}),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            return f"stored {_mid(data)} ({data.get('status', 'ok')})"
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
            return f"decision stored {_mid(data)} ({data.get('status', 'ok')}) [scope={args.scope}]"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_decision_search(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "decision_search",
        _with_project({"query": args.query, "scope": args.scope, "limit": args.limit}, args),
    )

    def fmt(data: Any) -> str:
        items = _items(data, "decisions", "results")[: args.limit]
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
            return f"error stored {_mid(data)} ({data.get('status', 'ok')})"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_error_search(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "error_search",
        _with_project({"error_text": args.query, "limit": args.limit}, args),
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
    agent = _default_agent(args.agent, "inbox")
    res = client.call_tool(
        "msg_inbox",
        {"agent": agent, "limit": args.limit, "since": args.since, "thread_id": args.thread},
    )

    def fmt(data: Any) -> str:
        items = _items(data, "messages")
        if not items:
            return "(inbox empty)"
        lines = []
        for msg in items:
            mid = msg.get("memory_id") or msg.get("id") or "?"
            sender = msg.get("from") or msg.get("from_agent") or "?"
            when = str(msg.get("created_at") or "")[:16].replace("T", " ")
            subj = msg.get("subject") or msg.get("summary") or ""
            lines.append(f"{when} | {mid} | from={sender} | {_one_line(subj, 120)}")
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
            "from_agent": _default_agent(args.from_agent, "send"),
            "to": to_arg,
            "subject": args.subject,
            "body": body,
            "reply_to": args.reply_to,
            "thread_id": args.thread_id,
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
            "blockers": args.blocker or None,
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
            snippet = _one_line(item.get("content") or item.get("snippet") or item.get("description") or "", 160)
            lines.append(f"- {title} | {url}" + (f"\n  {snippet}" if snippet else ""))
        return "\n".join(lines)

    return _emit(res, args.json, fmt)


def _cmd_crawl(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("crawl_page", {"url": args.url})

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            body = str(data.get("markdown") or data.get("content") or "")
            head = f"# {data.get('title') or ''}\nURL: {data.get('url') or args.url}\n\n"
            md = head + body
        else:
            md = str(data or "")
        if len(md) > args.max_chars:
            md = md[: args.max_chars] + f"\n… [truncated at {args.max_chars} chars]"
        return md

    return _emit(res, args.json, fmt)


def _cmd_brief(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("session_brief", _with_project({"task": args.task, "limit": args.limit}, args))

    def fmt(data: Any) -> str:
        cards = _items(data, "cards")
        if not cards:
            return "(no cards)"
        out = []
        for card in cards:
            acc = card.get("published_accuracy")
            acc_s = f" acc={float(acc):.2f}" if isinstance(acc, (int, float)) else ""
            out.append(f"## {card.get('title', '?')}{acc_s} (built {str(card.get('built_at', ''))[:10]})")
            brief = str(card.get("brief") or "")
            if len(brief) > args.max_chars:
                brief = brief[: args.max_chars] + " …"
            out.append(brief)
        return "\n".join(out)

    return _emit(res, args.json, fmt)


def _cmd_presence(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "agent_presence",
        {
            "agent": _default_agent(args.agent, "presence"),
            "machine": _default_machine(args.machine),
            "task": args.task,
            "status": args.status,
        },
    )

    def fmt(data: Any) -> str:
        active = _items(data, "active", "agents")
        head = f"presence ok ({len(active)} active)"
        rows = [
            f"  {a.get('agent', '?')}@{a.get('machine', '?')} | {_one_line(a.get('task') or '', 90)}"
            for a in active
            if isinstance(a, dict)
        ]
        return "\n".join([head, *rows])

    return _emit(res, args.json, fmt)


def _cmd_agents(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool("agents_active", {"window_s": args.window})

    def fmt(data: Any) -> str:
        items = _items(data, "agents", "active")
        if not items:
            return "(no active agents)"
        return "\n".join(
            f"{a.get('agent', '?')}@{a.get('machine', '?')} | {a.get('status') or '-'} | "
            f"{_one_line(a.get('task') or '', 90)}"
            for a in items
            if isinstance(a, dict)
        )

    return _emit(res, args.json, fmt)


WAIT_SLICE_S = 50  # server-side ceiling per msg_wait call


def _cmd_wait(client: NobrainrClient, args: argparse.Namespace) -> int:
    agent = _default_agent(args.agent, "wait")
    client.timeout = max(client.timeout, WAIT_SLICE_S + 15)
    deadline = time.monotonic() + max(1, args.timeout_s)
    res: Any = {"timed_out": True, "waited_s": 0}
    while True:
        left = deadline - time.monotonic()
        slice_s = max(1, min(WAIT_SLICE_S, math.ceil(left)))
        res = client.call_tool("msg_wait", {"agent": agent, "timeout_s": slice_s})
        if not (isinstance(res, dict) and res.get("timed_out")):
            break
        if time.monotonic() >= deadline:
            break

    def fmt(data: Any) -> str:
        msg = data.get("message") if isinstance(data, dict) else None
        if not isinstance(msg, dict):
            return "(no message within timeout)"
        return (
            f"{msg.get('memory_id') or msg.get('id') or '?'} | from={msg.get('from') or msg.get('from_agent') or '?'} | "
            f"{_one_line(msg.get('subject') or msg.get('summary') or '', 120)}"
        )

    rc = _emit(res, args.json, fmt)
    return 3 if isinstance(res, dict) and res.get("timed_out") else rc


def _cmd_crawl_store(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(
        "crawl_and_store",
        {
            "url": args.url,
            "tags": _csv(args.tags),
            "category": args.category,
            "max_content_chars": args.max_content_chars,
            "source_machine": _default_machine(args.machine),
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            mid = data.get("memory_id") or data.get("id") or "?"
            return f"crawled + stored {mid} ({data.get('status', 'ok')}) <- {args.url}"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_update(client: NobrainrClient, args: argparse.Namespace) -> int:
    content = sys.stdin.read() if args.stdin else args.content
    res = client.call_tool(
        "memory_update",
        {
            "memory_id": args.id,
            "content": content,
            "summary": args.summary,
            "tags": _csv(args.tags),
            "category": args.category,
        },
    )

    def fmt(data: Any) -> str:
        if isinstance(data, dict):
            return f"updated {data.get('id') or data.get('memory_id') or args.id} ({data.get('status', 'ok')})"
        return str(data)

    return _emit(res, args.json, fmt)


def _cmd_tools(client: NobrainrClient, args: argparse.Namespace) -> int:
    tools = client.list_tools()
    if args.name:
        tools = [t for t in tools if args.name in t.get("name", "")]

    def fmt(data: Any) -> str:
        if not data:
            return "(no tools)"
        lines = []
        for tool in data:
            schema = tool.get("inputSchema") or {}
            req = set(schema.get("required") or [])
            params = " ".join(
                k + ("*" if k in req else "") for k in (schema.get("properties") or {})
            )
            lines.append(f"{tool.get('name', '?')}: {params}")
        return "\n".join(lines)

    return _emit(tools, args.json, fmt)


def _cmd_call(client: NobrainrClient, args: argparse.Namespace) -> int:
    res = client.call_tool(args.tool, _parse_kv(args.params))
    if args.json or not isinstance(res, str):
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(res)
    return 0


def _cmd_doctor(client: NobrainrClient, args: argparse.Namespace) -> int:
    cfg = getattr(args, "_config_file", None)
    print(f"nobrainr-cli {__version__}")
    print(f"config: {cfg or '(none)'}")
    print(f"url: {client.base_url}  api_key: {'set' if client.api_key else 'unset'}")
    print(f"agent: {os.environ.get('NOBRAINR_AGENT') or '(unset)'}  machine: {_default_machine(None)}")
    tools = client.list_tools()
    print(f"server ok: {len(tools)} tools, session={'yes' if client._session_id else 'stateless'}")
    return 0


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nobrainr-cli",
        description="Zero-dependency CLI client for nobrainr (summary-first output by default).",
    )
    parser.add_argument("--url", dest="server_url", default=None, help="nobrainr base URL (default: $NOBRAINR_URL or http://localhost:8420)")
    parser.add_argument("--api-key", default=None, help="Bearer token (default: $NOBRAINR_API_KEY)")
    parser.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds (default: 30)")
    parser.add_argument("--config", default=None, help="KEY=VALUE config file (default: ~/.config/nobrainr/cli.env)")
    parser.add_argument("--version", action="version", version=f"nobrainr-cli {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # search
    p = sub.add_parser("search", help="Semantic search across memories")
    p.add_argument("query", help="Search query")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--tags", help="Comma-separated tags filter")
    p.add_argument("--category", help="Category filter")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    _add_project_args(p)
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
    p.add_argument("--scope", help="Optional scope filter (e.g. nobrainr/retrieval)")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    _add_project_args(p)
    p.set_defaults(func=_cmd_decision_search)

    # error-store
    p = sub.add_parser("error-store", help="Store a solved error pattern")
    p.add_argument("--signature", required=True, help="Error signature / message")
    p.add_argument("--root-cause", required=True, help="Root cause")
    p.add_argument("--fix", required=True, help="How it was fixed")
    p.add_argument("--prevention", required=True, help="How to prevent recurrence (server requires it)")
    p.add_argument("--tags", help="Comma-separated tags")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_error_store)

    # error-search
    p = sub.add_parser("error-search", help="Search past solved errors")
    p.add_argument("query", help="Error text or signature")
    p.add_argument("--limit", type=int, default=5, help="Max results (default: 5)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    _add_project_args(p)
    p.set_defaults(func=_cmd_error_search)

    # inbox
    p = sub.add_parser("inbox", help="Messages addressed to an agent, newest first")
    p.add_argument("agent", nargs="?", help="Agent name (default: $NOBRAINR_AGENT)")
    p.add_argument("--since", help="Only messages after this ISO timestamp")
    p.add_argument("--thread", help="Only messages of this thread id")
    p.add_argument("--limit", type=int, default=20, help="Max messages (default: 20)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_inbox)

    # send
    p = sub.add_parser("send", help="Send a message to one or more agents")
    p.add_argument("--from", dest="from_agent", help="Sender agent name (default: $NOBRAINR_AGENT)")
    p.add_argument("--to", required=True, help="Comma-separated recipient agent names")
    p.add_argument("--subject", required=True, help="Message subject")
    p.add_argument("--body", help="Message body (or use --stdin)")
    p.add_argument("--stdin", action="store_true", help="Read body from stdin")
    p.add_argument("--reply-to", help="Full memory ID being replied to (never guess)")
    p.add_argument("--thread-id", help="Full thread ID to post into")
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
    p.add_argument("--next-step", required=True, action="append", help="Next step (repeatable)")
    p.add_argument("--blocker", action="append", help="Blocker (repeatable)")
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

    # brief
    p = sub.add_parser("brief", help="Trust-filtered context cards for a task (session_brief)")
    p.add_argument("task", nargs="?", help="What you are about to work on")
    p.add_argument("--limit", type=int, default=5, help="Max cards (default: 5)")
    p.add_argument("--max-chars", type=int, default=1500, help="Max chars per card (default: 1500)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    _add_project_args(p)
    p.set_defaults(func=_cmd_brief)

    # presence
    p = sub.add_parser("presence", help="Announce this agent and list who else is active")
    p.add_argument("agent", nargs="?", help="Agent name (default: $NOBRAINR_AGENT)")
    p.add_argument("--task", help="What you are working on")
    p.add_argument("--status", help="Status word (e.g. busy, idle)")
    p.add_argument("--machine", help="Machine (default: $NOBRAINR_MACHINE or hostname)")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_presence)

    # agents
    p = sub.add_parser("agents", help="Fleet roster (agents_active)")
    p.add_argument("--window", type=int, default=None, help="Activity window in seconds")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_agents)

    # wait
    p = sub.add_parser("wait", help="Block until a message for the agent arrives (msg_wait)")
    p.add_argument("agent", nargs="?", help="Agent name (default: $NOBRAINR_AGENT)")
    p.add_argument(
        "--timeout-s", type=int, default=300,
        help="Max total wait in seconds, polled in 50 s slices (default: 300). Exit 3 on timeout.",
    )
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_wait)

    # crawl-store
    p = sub.add_parser("crawl-store", help="Crawl a URL and store it as memory (crawl_and_store)")
    p.add_argument("url", help="URL to crawl")
    p.add_argument("--tags", help="Comma-separated tags")
    p.add_argument("--category", default="documentation", help="Category (default: documentation)")
    p.add_argument("--max-content-chars", type=int, default=None, help="Truncate stored content")
    p.add_argument("--machine", help="Source machine")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_crawl_store)

    # update
    p = sub.add_parser("update", help="Update fields of an existing memory")
    p.add_argument("id", help="Memory UUID")
    p.add_argument("content", nargs="?", help="New content (or --stdin)")
    p.add_argument("--stdin", action="store_true", help="Read new content from stdin")
    p.add_argument("--summary", help="New summary")
    p.add_argument("--tags", help="Comma-separated tags (replaces)")
    p.add_argument("--category", help="New category")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_update)

    # tools
    p = sub.add_parser("tools", help="List server tools with their parameters (* = required)")
    p.add_argument("name", nargs="?", help="Substring filter on the tool name")
    p.add_argument("--json", action="store_true", help="Print raw JSON output")
    p.set_defaults(func=_cmd_tools)

    # call
    p = sub.add_parser(
        "call",
        help="Call any server tool: call <tool> key=value key:int=5 key:list=a,b key:bool=true key:json={..}",
    )
    p.add_argument("tool", help="Tool name (see `tools`)")
    p.add_argument("params", nargs="*", help="key[:type]=value pairs")
    p.add_argument("--json", action="store_true", help="Always print JSON")
    p.set_defaults(func=_cmd_call)

    # doctor
    p = sub.add_parser("doctor", help="Show effective config and check the server connection")
    p.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args._config_file = load_config(args.config)
        client = NobrainrClient(base_url=args.server_url, api_key=args.api_key, timeout=args.timeout)
        return int(args.func(client, args))
    except NobrainrError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
