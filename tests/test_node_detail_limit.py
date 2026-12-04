"""/api/node/{id}?limit=N: caps the relation and memory lists and adds the full counts.

Without ?limit the answer stays as before (all rows, no "totals"); the lexicon view in the
dashboard asks with a limit because a hub entity carries thousands of links (10 MB measured).
"""
import json

import pytest
from starlette.requests import Request

from nobrainr.dashboard import api

EID = "019cd35b-17e9-71f2-9aaa-0f47260d9e4f"


def _req(query: str = "") -> Request:
    return Request({"type": "http", "method": "GET", "path": f"/api/node/{EID}",
                    "query_string": query.encode(), "headers": [], "path_params": {"entity_id": EID}})


@pytest.fixture
def calls(monkeypatch):
    seen: dict = {}

    async def entity(eid):
        return {"id": eid, "name": "x"}

    async def connections(eid, limit=None):
        seen["connections"] = limit
        return [{"id": str(i)} for i in range(limit or 3)]

    async def memories(eid, limit=None):
        seen["memories"] = limit
        return [{"id": str(i)} for i in range(limit or 3)]

    async def counts(eid):
        seen["counts"] = True
        return {"connections": 4951, "memories": 4006}

    monkeypatch.setattr(api.queries, "get_entity_by_id", entity)
    monkeypatch.setattr(api.queries, "get_entity_connections", connections)
    monkeypatch.setattr(api.queries, "get_entity_memories", memories)
    monkeypatch.setattr(api.queries, "count_entity_links", counts)
    return seen


async def test_ohne_limit_alles_wie_bisher(calls):
    r = await api.api_node_detail(_req())
    body = json.loads(r.body)
    assert calls["connections"] is None and calls["memories"] is None
    assert "totals" not in body and "counts" not in calls
    assert len(body["connections"]) == 3


async def test_limit_kappt_und_zaehlt(calls):
    body = json.loads((await api.api_node_detail(_req("limit=40"))).body)
    assert calls["connections"] == 40 and calls["memories"] == 40
    assert body["totals"] == {"connections": 4951, "memories": 4006}


@pytest.mark.parametrize("q,erwartet", [("limit=0", 1), ("limit=99999", 500)])
async def test_limit_grenzen(calls, q, erwartet):
    await api.api_node_detail(_req(q))
    assert calls["connections"] == erwartet


async def test_limit_kaputt_400(calls):
    r = await api.api_node_detail(_req("limit=viele"))
    assert r.status_code == 400
