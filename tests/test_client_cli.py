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
    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        self._body = body
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def _mock_mcp(monkeypatch: pytest.MonkeyPatch, handler: Any, *, sse: bool = False) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30.0) -> _FakeResponse:
        payload = json.loads(req.data.decode("utf-8"))
        tool = payload["params"]["name"]
        args = payload["params"]["arguments"]
        calls.append({"url": req.full_url, "headers": dict(req.header_items()), "tool": tool, "args": args})
        result = handler(tool, args)
        envelope = {
            "jsonrpc": "2.0",
            "id": payload["id"],
            "result": {"content": [{"type": "text", "text": json.dumps(result)}]},
        }
        if sse:
            body = f"event: message\ndata: {json.dumps(envelope)}\n\n".encode("utf-8")
            return _FakeResponse(body, content_type="text/event-stream")
        return _FakeResponse(json.dumps(envelope).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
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
    _mock_mcp(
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
    assert client_cli.main(["handoff-create", "--summary", "S", "--status", "in_progress", "--next-step", "Finish"]) == 0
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

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
    rc = client_cli.main(["search", "anything"])
    assert rc == 1
    assert "HTTP 502" in capsys.readouterr().err
