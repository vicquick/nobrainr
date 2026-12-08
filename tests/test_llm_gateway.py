"""Direct-interface tests for LLMGateway (fake adapters, zero monkeypatching)
and pure json_salvage helpers."""

from __future__ import annotations

import pytest

from nobrainr.extraction.json_salvage import extract_json, wrap_schema_strict
from nobrainr.extraction.llm import (
    LLMGateway,
    LiveLLMSkipped,
    copy_context_without_live_park,
    _live_park_done,
)


class _FakeTransport:
    def __init__(self, *, local_result=None, remote_result=None, local_exc=None, remote_exc=None):
        self.local_result = local_result
        self.remote_result = remote_result
        self.local_exc = local_exc
        self.remote_exc = remote_exc
        self.local_calls = 0
        self.remote_calls = 0

    async def complete_local(self, system, user, schema, **kwargs):
        self.local_calls += 1
        if self.local_exc is not None:
            raise self.local_exc
        return self.local_result

    async def complete_remote(self, system, user, schema, **kwargs):
        self.remote_calls += 1
        if self.remote_exc is not None:
            raise self.remote_exc
        return self.remote_result


class _FakeArbiter:
    def __init__(
        self,
        *,
        paused_live: bool = False,
        lease: bool = False,
        idle_for_batch: bool = False,
        prefer_remote: bool = True,
    ):
        self.paused_live = paused_live
        self.lease = lease
        self.idle_for_batch = idle_for_batch
        self.prefer_remote = prefer_remote
        self.pause_waits = 0

    def gate_live_pause(self) -> None:
        if self.paused_live:
            raise LiveLLMSkipped("paused")

    async def wait_for_pause(self) -> None:
        self.pause_waits += 1

    def lease_held(self) -> bool:
        return self.lease

    async def gpu_idle_for_batch(self) -> bool:
        return self.idle_for_batch

    def split_prefers_remote(self, caller_kind: str) -> bool:
        return self.prefer_remote if caller_kind != "live" else False


async def test_gateway_off_mode_uses_local_only():
    transport = _FakeTransport(local_result={"ok": "local"}, remote_result={"ok": "remote"})
    arbiter = _FakeArbiter()
    gw = LLMGateway(
        transport=transport,
        arbiter=arbiter,
        remote_enabled_fn=lambda: False,
        remote_mode_fn=lambda: "off",
    )
    out = await gw.chat("sys", "usr", {}, caller_kind="scheduler")
    assert out == {"ok": "local"}
    assert transport.local_calls == 1
    assert transport.remote_calls == 0
    assert arbiter.pause_waits == 1


async def test_gateway_live_pause_raises_before_transport():
    transport = _FakeTransport(local_result={"ok": "local"})
    arbiter = _FakeArbiter(paused_live=True)
    gw = LLMGateway(transport=transport, arbiter=arbiter, remote_enabled_fn=lambda: False)
    with pytest.raises(LiveLLMSkipped):
        await gw.chat("sys", "usr", {}, caller_kind="live")
    assert transport.local_calls == 0


async def test_gateway_render_lease_routes_batch_to_remote_without_local_fallback():
    transport = _FakeTransport(local_result={"ok": "local"}, remote_result={"ok": "remote"})
    arbiter = _FakeArbiter(lease=True)
    gw = LLMGateway(
        transport=transport,
        arbiter=arbiter,
        remote_enabled_fn=lambda: True,
        remote_mode_fn=lambda: "fallback",
    )
    out = await gw.chat("sys", "usr", {}, caller_kind="scheduler")
    assert out == {"ok": "remote"}
    assert transport.remote_calls == 1
    assert transport.local_calls == 0


async def test_gateway_fallback_mode_retries_remote_on_live_skip():
    transport = _FakeTransport(local_exc=LiveLLMSkipped("busy"), remote_result={"ok": "remote"})
    arbiter = _FakeArbiter()
    gw = LLMGateway(
        transport=transport,
        arbiter=arbiter,
        remote_enabled_fn=lambda: True,
        remote_mode_fn=lambda: "fallback",
    )
    out = await gw.chat("sys", "usr", {}, caller_kind="live")
    assert out == {"ok": "remote"}
    assert transport.local_calls == 1
    assert transport.remote_calls == 1


async def test_gateway_split_mode_uses_remote_for_batch_and_falls_back_when_gpu_idle():
    transport = _FakeTransport(remote_exc=RuntimeError("remote down"), local_result={"ok": "local"})
    arbiter = _FakeArbiter(idle_for_batch=True, prefer_remote=True)
    gw = LLMGateway(
        transport=transport,
        arbiter=arbiter,
        remote_enabled_fn=lambda: True,
        remote_mode_fn=lambda: "split",
        batch_local_fallback_fn=lambda: False,
    )
    out = await gw.chat("sys", "usr", {}, caller_kind="scheduler")
    assert out == {"ok": "local"}
    assert transport.remote_calls == 1
    assert transport.local_calls == 1


async def test_gateway_parallel_mode_returns_surviving_leg():
    transport = _FakeTransport(local_exc=RuntimeError("local boom"), remote_result={"ok": "remote"})
    arbiter = _FakeArbiter()
    gw = LLMGateway(
        transport=transport,
        arbiter=arbiter,
        remote_enabled_fn=lambda: True,
        remote_mode_fn=lambda: "parallel",
    )
    out = await gw.chat("sys", "usr", {}, caller_kind="live")
    assert out == {"ok": "remote"}


def test_copy_context_without_live_park_clears_inherited_flag():
    token = _live_park_done.set(True)
    try:
        assert _live_park_done.get() is True
        clean = copy_context_without_live_park()
        assert clean.run(_live_park_done.get) is False
        assert _live_park_done.get() is True
    finally:
        _live_park_done.reset(token)


def test_json_salvage_handles_fences_js_keys_and_nl_decisions():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('entities: [{name: "Docker", entity_type: "technology"}]') == {
        "entities": [{"name": "Docker", "entity_type": "technology"}]
    }
    schema = {"type": "object", "properties": {"should_merge": {"type": "boolean"}}, "required": ["should_merge"]}
    assert extract_json("**No, these entities should NOT be merged.**", schema)["should_merge"] is False
    strict = wrap_schema_strict(schema)
    assert strict["additionalProperties"] is False
    assert "additionalProperties" not in schema
