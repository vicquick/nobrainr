"""From a memory back to what it was made of."""

import json
from unittest.mock import AsyncMock

from starlette.requests import Request

from nobrainr import client_cli
from nobrainr.dashboard import api

A, B = "01a20000-0000-7000-8000-00000000000a", "01a20000-0000-7000-8000-00000000000b"


async def _source(monkeypatch, metadata):
    rows = {
        A: {"id": A, "content": "abgeleitet", "source_type": "synthesis", "metadata": metadata},
        B: {"id": B, "content": "Ursprung", "summary": "Quelle"},
    }
    monkeypatch.setattr(api.queries, "get_memory", AsyncMock(side_effect=rows.get))
    request = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [],
                       "path_params": {"memory_id": A}})
    return json.loads((await api.api_memory_source(request)).body)


async def test_derived_memory_leads_to_its_sources(monkeypatch):
    gone = "01a20000-0000-7000-8000-00000000000c"
    out = await _source(monkeypatch, {"source_memory_ids": [B, gone, "kaputt"]})
    assert out == {"kind": "derived", "sources": [{"id": B, "summary": "Quelle", "url": f"/api/memories/{B}"}]}


async def test_memory_of_a_session_names_the_session(monkeypatch):
    out = await _source(monkeypatch, {"session_id": "s-1", "session_host": "h"})
    assert (out["kind"], out["session_id"], out["host"]) == ("session", "s-1", "h")


def test_client_adds_the_session_only_when_there_is_one(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    assert client_cli._session_metadata()["session_id"] == "s-1"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert client_cli._session_metadata() is None
