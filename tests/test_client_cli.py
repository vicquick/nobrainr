"""Offline unit tests for the zero-dependency nobrainr client CLI."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from nobrainr import client_cli


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str = "application/json", extra: dict[str, str] | None = None) -> None:
        self._body = body
        self.headers = {"Content-Type": content_type, **(extra or {})}

    def read(self) -> bytes:
        return self._body

    def __iter__(self) -> Any:
        return iter(self._body.splitlines(keepends=True))

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never read the developer's real ~/.config/nobrainr/cli.env or NOBRAINR_* variables."""
    for key in client_cli.CONFIG_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NOBRAINR_CONFIG", str(tmp_path / "absent.env"))

    def _no_cwd() -> str:
        raise OSError("no cwd in tests")

    # the session-project fallback reads the cwd; tests opt in explicitly
    monkeypatch.setattr(client_cli.os, "getcwd", _no_cwd)


def _mock_mcp(
    monkeypatch: pytest.MonkeyPatch, handler: Any, *, sse: bool = False, session: str | None = None
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30.0) -> _FakeResponse:
        payload = json.loads(req.data.decode("utf-8"))
        headers = dict(req.header_items())
        method = payload.get("method")
        if method == "initialize":
            extra = {"Mcp-Session-Id": session} if session else {}
            body = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26"}})
            return _FakeResponse(body.encode("utf-8"), extra=extra)
        if method == "notifications/initialized":
            return _FakeResponse(b"")
        if method == "tools/list":
            result = handler("__tools__", {})
            envelope = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
            return _FakeResponse(json.dumps(envelope).encode("utf-8"))
        tool = payload["params"]["name"]
        args = payload["params"]["arguments"]
        calls.append({"url": req.full_url, "headers": headers, "tool": tool, "args": args})
        result = handler(tool, args)
        envelope = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"content": [{"type": "text", "text": json.dumps(result)}]},
        }
        if sse:
            noise = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
            body = (
                f"event: message\ndata: {json.dumps(noise)}\n\n"
                f"event: message\ndata: {json.dumps(envelope)}\n\n"
            ).encode("utf-8")
            return _FakeResponse(body, content_type="text/event-stream")
        return _FakeResponse(json.dumps(envelope).encode("utf-8"))

    monkeypatch.setattr(client_cli, "_urlopen", fake_urlopen)
    return calls


def test_search_summary_and_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: [
            {"id": "mem-1", "similarity": 0.876, "summary": "Short summary line"},
            {"id": "mem-2", "similarity": 0.612, "content": "Fallback content when summary missing"},
        ],
    )
    rc = client_cli.main(["search", "pgvector", "--limit", "3", "--tags", "db,ops", "--category", "insight"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "mem-1 | sim=0.88 | Short summary line" in out
    assert "mem-2 | sim=0.61 | Fallback content" in out
    assert calls[0]["tool"] == "memory_search"
    assert calls[0]["args"] == {"query": "pgvector", "limit": 3, "tags": ["db", "ops"], "category": "insight"}

    rc = client_cli.main(["search", "pgvector", "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert len(parsed) == 2 and parsed[0]["id"] == "mem-1"


def test_sse_transport_and_bearer_auth(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: {"id": "mem-42", "category": "insight", "tags": ["a"], "summary": "S", "content": "Hello world"},
        sse=True,
    )
    rc = client_cli.main(["--url", "http://example.local:9000", "--api-key", "tok-123", "get", "mem-42"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Hello world" in out
    assert calls[0]["url"] == "http://example.local:9000/mcp"
    assert calls[0]["headers"].get("Authorization") == "Bearer tok-123"


def test_store_and_stdin(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    calls = _mock_mcp(monkeypatch, lambda tool, args: {"id": "mem-99", "status": "stored"})
    rc = client_cli.main(["store", "Remember this", "--tags", "t1,t2", "--machine", "devbox"])
    assert rc == 0
    assert "stored mem-99" in capsys.readouterr().out
    assert calls[0]["args"] == {
        "content": "Remember this",
        "tags": ["t1", "t2"],
        "category": "insight",
        "source_machine": "devbox",
    }

    monkeypatch.setattr("sys.stdin", io.StringIO("From stdin"))
    rc = client_cli.main(["store", "--stdin", "--machine", "devbox"])
    assert rc == 0
    assert calls[1]["args"]["content"] == "From stdin"


def test_decisions_and_errors(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: {"id": "rec-1"} if tool.endswith("_store") else [{"id": "rec-1", "summary": "Found it"}],
    )
    assert client_cli.main([
        "decision-store", "--scope", "api", "--decision", "Use REST", "--rationale", "Simple", "--rejected", "SOAP,XML",
    ]) == 0
    assert calls[-1]["tool"] == "decision_store"
    assert calls[-1]["args"]["alternatives_rejected"] == ["SOAP", "XML"]

    assert client_cli.main(["decision-search", "REST", "--scope", "api", "--limit", "2"]) == 0
    assert "rec-1 | Found it" in capsys.readouterr().out

    assert client_cli.main([
        "error-store", "--signature", "TimeoutError", "--root-cause", "Pool full", "--fix", "Raise pool", "--prevention", "Alert",
    ]) == 0
    assert calls[-1]["tool"] == "error_store"

    assert client_cli.main(["error-search", "TimeoutError", "--limit", "4"]) == 0
    assert "rec-1 | Found it" in capsys.readouterr().out


def test_inbox_and_send_with_allowlist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: (
            [{"id": "m-1", "from_agent": "alice", "subject": "Ping"}]
            if tool == "msg_inbox"
            else {"memory_id": "m-2", "sent": True}
        ),
    )
    assert client_cli.main(["inbox", "bob", "--limit", "5"]) == 0
    assert "m-1 | from=alice | Ping" in capsys.readouterr().out

    allow = tmp_path / "allow.txt"
    allow.write_text("# comment\nworker-*\nlead\n", encoding="utf-8")

    # Allowed
    rc = client_cli.main([
        "send", "--from", "alice", "--to", "worker-1,lead", "--subject", "Hi", "--body", "Body", "--allowlist", str(allow),
    ])
    assert rc == 0
    assert "sent m-2 -> worker-1, lead" in capsys.readouterr().out
    assert calls[-1]["tool"] == "msg_send"
    assert calls[-1]["args"]["to"] == ["worker-1", "lead"]

    # Blocked
    rc_blocked = client_cli.main([
        "send", "--from", "alice", "--to", "worker-1,stranger", "--subject", "Hi", "--body", "Body", "--allowlist", str(allow),
    ])
    assert rc_blocked == 1
    assert "blocked by allowlist" in capsys.readouterr().err


def test_artifact_store_file_and_get_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    html_file = tmp_path / "report.html"
    html_file.write_text("<html><body><h1>Demo</h1></body></html>", encoding="utf-8")

    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: (
            {"slug": args["slug"], "version": 1, "url": f"http://localhost:8420/artifacts/{args['slug']}"}
            if tool == "artifact_store"
            else [{"slug": "demo-report", "version": 1, "title": "Demo"}]
            if tool == "artifact_list"
            else {"slug": "demo-report", "version": 1, "title": "Demo", "content_type": "text/html", "content": "<html>OK</html>"}
        ),
    )

    rc = client_cli.main([
        "artifact-store",
        "--slug", "demo-report",
        "--title", "Demo",
        "--file", str(html_file),
        "--tags", "ui,report",
        "--issue-refs", "#42",
    ])
    assert rc == 0
    assert "artifact demo-report v1" in capsys.readouterr().out
    assert calls[0]["tool"] == "artifact_store"
    assert calls[0]["args"]["content"] == "<html><body><h1>Demo</h1></body></html>"
    assert calls[0]["args"]["issue_refs"] == ["#42"]

    assert client_cli.main(["artifact-list", "--limit", "10"]) == 0
    assert "demo-report (v1) | Demo" in capsys.readouterr().out

    out_file = tmp_path / "downloaded.html"
    assert client_cli.main(["artifact-get", "demo-report", "--out", str(out_file)]) == 0
    assert out_file.read_text(encoding="utf-8") == "<html>OK</html>"


def test_handoff_web_and_crawl(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: (
            {"id": "h-1"}
            if tool == "handoff_create"
            else [{"id": "h-1", "summary": "Continue tests"}]
            if tool == "handoff_pickup"
            else [{"title": "Example", "url": "https://example.com"}]
            if tool == "web_search"
            else {"markdown": "# Heading\n" + ("x" * 200)}
        ),
    )
    assert client_cli.main([
        "handoff-create", "--summary", "S", "--status", "in_progress", "--next-step", "Finish", "--next-step", "Ship",
    ]) == 0
    assert calls[-1]["args"]["next_steps"] == ["Finish", "Ship"]
    assert "handoff created h-1" in capsys.readouterr().out

    assert client_cli.main(["handoff-pickup", "--limit", "3"]) == 0
    assert "h-1 | Continue tests" in capsys.readouterr().out

    assert client_cli.main(["web", "python stdlib", "--limit", "3"]) == 0
    assert "Example | https://example.com" in capsys.readouterr().out

    assert client_cli.main(["crawl", "https://example.com", "--max-chars", "50"]) == 0
    out = capsys.readouterr().out
    assert "# Heading" in out and "truncated at 50 chars" in out


def test_http_error_returns_nonzero(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def fail_urlopen(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"upstream down"))

    monkeypatch.setattr(client_cli, "_urlopen", fail_urlopen)
    rc = client_cli.main(["search", "anything"])
    assert rc == 1
    assert "HTTP 502" in capsys.readouterr().err


def test_session_handshake_header_is_sent(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(monkeypatch, lambda tool, args: [], session="sess-42", sse=True)
    assert client_cli.main(["--url", "http://proxy:1", "search", "x"]) == 0
    hdrs = {k.lower(): v for k, v in calls[-1]["headers"].items()}
    assert hdrs.get("mcp-session-id") == "sess-42"
    assert calls[-1]["url"] == "http://proxy:1/mcp"


def test_positional_url_does_not_replace_server_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _mock_mcp(monkeypatch, lambda tool, args: {"markdown": "# hi"})
    assert client_cli.main(["--url", "http://srv:8420", "crawl", "https://example.org/page"]) == 0
    assert calls[-1]["url"] == "http://srv:8420/mcp"
    assert calls[-1]["args"]["url"] == "https://example.org/page"
    assert client_cli.main(["--url", "http://srv:8420", "crawl-store", "https://example.org/b", "--tags", "a,b"]) == 0
    assert calls[-1]["url"] == "http://srv:8420/mcp"
    assert calls[-1]["tool"] == "crawl_and_store"
    assert calls[-1]["args"]["tags"] == ["a", "b"]


def test_config_file_fills_unset_env_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = tmp_path / "cli.env"
    cfg.write_text(
        "# comment\nexport NOBRAINR_URL=http://cfg:1\nNOBRAINR_AGENT='agent-x'\nOTHER=ignored\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NOBRAINR_AGENT", "from-env")
    assert client_cli.load_config(str(cfg)) == cfg
    import os

    assert os.environ["NOBRAINR_URL"] == "http://cfg:1"
    assert os.environ["NOBRAINR_AGENT"] == "from-env"
    assert "OTHER" not in os.environ


def test_inbox_fields_since_thread_and_default_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _mock_mcp(
        monkeypatch,
        lambda tool, args: {
            "agent": args["agent"],
            "messages": [
                {
                    "memory_id": "01a-mid",
                    "from": "agent-b",
                    "summary": "[b→a] Betreff",
                    "created_at": "2026-12-12T08:43:00+00:00",
                }
            ],
        },
    )
    monkeypatch.setenv("NOBRAINR_AGENT", "agent-a")
    assert client_cli.main(["inbox", "--since", "2026-12-12T00:00:00Z", "--thread", "t-1"]) == 0
    out = capsys.readouterr().out
    assert "2026-12-12 08:43 | 01a-mid | from=agent-b | [b→a] Betreff" in out
    assert calls[-1]["args"] == {
        "agent": "agent-a",
        "limit": 20,
        "since": "2026-12-12T00:00:00Z",
        "thread_id": "t-1",
    }


def test_inbox_without_agent_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _mock_mcp(monkeypatch, lambda tool, args: [])
    assert client_cli.main(["inbox"]) == 1
    assert "NOBRAINR_AGENT" in capsys.readouterr().err


def test_send_thread_and_reply(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(monkeypatch, lambda tool, args: {"memory_id": "m-9", "sent": True})
    monkeypatch.setenv("NOBRAINR_AGENT", "agent-a")
    rc = client_cli.main([
        "send", "--to", "agent-b", "--subject", "S", "--body", "B", "--reply-to", "r-1", "--thread-id", "t-1",
    ])
    assert rc == 0
    args = calls[-1]["args"]
    assert args["from_agent"] == "agent-a"
    assert args["to"] == "agent-b"
    assert args["reply_to"] == "r-1"
    assert args["thread_id"] == "t-1"


def test_decision_search_passes_scope_and_limit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _mock_mcp(
        monkeypatch, lambda tool, args: {"decisions": [{"id": "d-1", "summary": "Decision: X"}], "count": 1}
    )
    assert client_cli.main(["decision-search", "pins", "--scope", "fleet-ops/abbilder", "--limit", "3"]) == 0
    assert calls[-1]["args"] == {"query": "pins", "scope": "fleet-ops/abbilder", "limit": 3}
    assert "d-1 | Decision: X" in capsys.readouterr().out


def test_store_reports_memory_id_and_queue(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _mock_mcp(monkeypatch, lambda tool, args: {"status": "queued", "queue_id": "q-7"})
    assert client_cli.main([
        "error-store", "--signature", "S", "--root-cause", "R", "--fix", "F", "--prevention", "P",
    ]) == 0
    assert "error stored q-7 (queued)" in capsys.readouterr().out


def test_brief_presence_agents_wait_update(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(tool: str, args: dict[str, Any]) -> Any:
        return {
            "session_brief": {"cards": [{"title": "Card A", "brief": "x" * 50, "published_accuracy": 0.9}]},
            "agent_presence": {"active": [{"agent": "agent-b", "machine": "host-1", "task": "zug"}]},
            "agents_active": {"agents": [{"agent": "agent-c", "machine": "host-1", "status": "active"}]},
            "msg_wait": {"messages": []},
            "memory_update": {"id": "m-1", "status": "updated"},
        }[tool]

    calls = _mock_mcp(monkeypatch, handler)
    monkeypatch.setenv("NOBRAINR_AGENT", "agent-a")
    monkeypatch.setenv("NOBRAINR_MACHINE", "host-1")
    assert client_cli.main(["brief", "trivy", "--max-chars", "10"]) == 0
    assert "## Card A acc=0.90" in capsys.readouterr().out
    assert client_cli.main(["presence", "--task", "cli"]) == 0
    assert calls[-1]["args"] == {"agent": "agent-a", "machine": "host-1", "task": "cli"}
    assert "agent-b@host-1" in capsys.readouterr().out
    assert client_cli.main(["agents"]) == 0
    assert "agent-c@host-1 | active" in capsys.readouterr().out
    assert client_cli.main(["wait", "--timeout-s", "1"]) == 0
    assert "(no message within timeout)" in capsys.readouterr().out
    assert client_cli.main(["update", "m-1", "--summary", "neu", "--tags", "a"]) == 0
    assert calls[-1]["args"] == {"memory_id": "m-1", "summary": "neu", "tags": ["a"]}


def test_call_typed_params_and_tools(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def handler(tool: str, args: dict[str, Any]) -> Any:
        if tool == "__tools__":
            return {
                "tools": [
                    {"name": "msg_inbox", "inputSchema": {"properties": {"agent": {}, "since": {}}, "required": ["agent"]}},
                    {"name": "memory_get", "inputSchema": {"properties": {"memory_id": {}}}},
                ]
            }
        return {"ok": True, "echo": args}

    calls = _mock_mcp(monkeypatch, handler)
    rc = client_cli.main([
        "call", "decision_search", "query=pins", "limit:int=3", "tags:list=a,b", "hybrid:bool=yes", 'meta:json={"k":1}',
    ])
    assert rc == 0
    assert calls[-1]["args"] == {"query": "pins", "limit": 3, "tags": ["a", "b"], "hybrid": True, "meta": {"k": 1}}
    capsys.readouterr()
    assert client_cli.main(["tools", "msg"]) == 0
    assert capsys.readouterr().out.strip() == "msg_inbox: agent* since"
    assert client_cli.main(["call", "memory_get", "broken"]) == 1


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        client_cli.main(["--version"])
    assert exc.value.code == 0
    assert client_cli.__version__ in capsys.readouterr().out


def test_web_snippet_and_crawl_header(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def handler(tool: str, args: dict[str, Any]) -> Any:
        if tool == "web_search":
            return {"results": [{"title": "T", "url": "https://u", "content": "snip text"}]}
        return {"title": "Page", "url": args["url"], "markdown": "body"}

    _mock_mcp(monkeypatch, handler)
    assert client_cli.main(["web", "q"]) == 0
    assert capsys.readouterr().out == "- T | https://u\n  snip text\n"
    assert client_cli.main(["crawl", "https://p"]) == 0
    assert capsys.readouterr().out == "# Page\nURL: https://p\n\nbody\n"


def _raw_server(monkeypatch: pytest.MonkeyPatch, body: bytes, ctype: str = "application/json") -> None:
    """Server that answers initialize normally and every tools/call with a fixed raw body."""

    def fake(req: urllib.request.Request, timeout: float = 30.0) -> _FakeResponse:
        payload = json.loads(req.data.decode("utf-8"))
        if payload.get("method") == "initialize":
            return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
        if payload.get("method") == "notifications/initialized":
            return _FakeResponse(b"")
        return _FakeResponse(body, content_type=ctype)

    monkeypatch.setattr(client_cli, "_urlopen", fake)


def test_tool_error_dict_is_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _mock_mcp(monkeypatch, lambda tool, args: {"error": "message refused, nothing stored or sent: empty"})
    assert client_cli.main(["send", "--from", "a", "--to", "b", "--subject", "S", "--body", "B"]) == 1
    assert "Tool refused: message refused" in capsys.readouterr().err
    _mock_mcp(monkeypatch, lambda tool, args: {"error": "since is not ISO-8601"})
    assert client_cli.main(["inbox", "a", "--since", "gestern"]) == 1
    assert "since is not ISO-8601" in capsys.readouterr().err


def test_falsy_error_field_is_not_failure(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _mock_mcp(monkeypatch, lambda tool, args: {"markdown": "ok", "error": None})
    assert client_cli.main(["crawl", "https://x"]) == 0


@pytest.mark.parametrize(
    ("body", "ctype", "needle"),
    [
        (b"", "application/json", "Empty response"),
        (json.dumps({"jsonrpc": "2.0", "id": 999, "result": {}}).encode(), "application/json", "does not match"),
        (b"event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": 999, "result": {}}).encode() + b"\n\n",
         "text/event-stream", "Stream ended without an answer"),
        (b"event: ping\n\n", "text/event-stream", "Stream ended without an answer"),
    ],
)
def test_missing_or_foreign_answer_id_is_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], body: bytes, ctype: str, needle: str
) -> None:
    _raw_server(monkeypatch, body, ctype)
    assert client_cli.main(["search", "x"]) == 1
    assert needle in capsys.readouterr().err


def test_wait_polls_in_slices_until_message(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    answers = [
        {"timed_out": True, "waited_s": 50},
        {"timed_out": False, "message": {"memory_id": "m-5", "from": "b", "subject": "Hallo"}},
    ]
    calls = _mock_mcp(monkeypatch, lambda tool, args: answers.pop(0))
    assert client_cli.main(["wait", "a", "--timeout-s", "120"]) == 0
    assert [c["args"]["timeout_s"] for c in calls] == [50, 50]
    assert "m-5 | from=b | Hallo" in capsys.readouterr().out


def test_wait_timeout_exit_3(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    clock = iter([0.0, 0.0, 30.0, 30.0, 61.0])
    monkeypatch.setattr(client_cli.time, "monotonic", lambda: next(clock))
    calls = _mock_mcp(monkeypatch, lambda tool, args: {"timed_out": True, "waited_s": args["timeout_s"]})
    assert client_cli.main(["wait", "a", "--timeout-s", "60"]) == 3
    assert [c["args"]["timeout_s"] for c in calls] == [50, 30]
    assert "(no message within timeout)" in capsys.readouterr().out


def test_call_omits_empty_values(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    calls = _mock_mcp(monkeypatch, lambda tool, args: {"ok": True})
    assert client_cli.main(["call", "agent_presence", "agent=a", "status=", "task=", "limit:int="]) == 0
    assert calls[-1]["args"] == {"agent": "a"}


def test_redirect_is_refused() -> None:
    handler = client_cli._NoRedirect()
    req = urllib.request.Request("http://srv/mcp", headers={"Authorization": "Bearer x"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        handler.redirect_request(req, None, 302, "Found", {}, "http://evil/mcp")
    assert "refused" in str(exc.value)


def test_sse_keepalive_cannot_extend_timeout(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    ticks = iter([0.0] + [100.0] * 50)
    _raw_server(monkeypatch, b": ping\n\n: ping\n\n: ping\n\n", "text/event-stream")
    monkeypatch.setattr(client_cli.time, "monotonic", lambda: next(ticks))
    assert client_cli.main(["--timeout", "30", "search", "x"]) == 1
    assert "stream kept alive" in capsys.readouterr().err


def test_search_sends_session_project(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_mcp(monkeypatch, lambda tool, args: [])
    assert client_cli.main(["search", "x"]) == 0
    assert "project" not in calls[-1]["args"]  # no hint at all -> no filter
    monkeypatch.setenv("NOBRAINR_AGENT", "agent-a")
    assert client_cli.main(["search", "x"]) == 0
    assert calls[-1]["args"]["project"] == "agent-a"  # role names its project
    monkeypatch.setenv("NOBRAINR_PROJECT", "proj-b")
    assert client_cli.main(["error-search", "x"]) == 0
    assert calls[-1]["args"]["project"] == "proj-b"  # explicit setting beats the role
    assert client_cli.main(["decision-search", "x", "--project", "proj-c"]) == 0
    assert calls[-1]["args"]["project"] == "proj-c"
    assert client_cli.main(["brief", "--alle"]) == 0
    assert "project" not in calls[-1]["args"]


def test_project_and_alle_are_exclusive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        client_cli.main(["search", "x", "--project", "a", "--alle"])
    assert exc.value.code == 2


def test_cwd_is_last_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _mock_mcp(monkeypatch, lambda tool, args: [])
    monkeypatch.setattr(client_cli.os, "getcwd", lambda: "/opt/repo-x")
    assert client_cli.main(["search", "x"]) == 0
    assert calls[-1]["args"]["project"] == "/opt/repo-x"
