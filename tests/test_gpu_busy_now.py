"""gpu_busy_now / _watched_models / _gpu_idle_for_batch (2026-12-12).

A second chat model on the GPU (qwen4) must count as "GPU busy" even though it
is not in gpu_yield_models; embeddings/reranker never do."""
from __future__ import annotations

import httpx
import pytest

from nobrainr.config import settings
from nobrainr.extraction import llm as llm_mod


def test_watched_models_all_resident(monkeypatch):
    monkeypatch.setattr(settings, "gpu_yield_models", ["gemma-4-26b-a4b"])
    monkeypatch.setattr(settings, "gpu_yield_all_resident", True)
    monkeypatch.setattr(settings, "gpu_busy_ignore_models", ["qwen3-embedding", "bge-reranker-v2-m3"])
    got = llm_mod._watched_models(["gemma-4-26b-a4b", "qwen4-35b-a3b", "qwen3-embedding", "bge-reranker-v2-m3"])
    assert got == ["gemma-4-26b-a4b", "qwen4-35b-a3b"]


def test_watched_models_legacy_only_yield_set(monkeypatch):
    monkeypatch.setattr(settings, "gpu_yield_models", ["gemma-4-26b-a4b"])
    monkeypatch.setattr(settings, "gpu_yield_all_resident", False)
    assert llm_mod._watched_models(["gemma-4-26b-a4b", "qwen4-35b-a3b"]) == ["gemma-4-26b-a4b"]


def _transport(slots_by_port: dict[int, list[dict]], running: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/running":
            return httpx.Response(200, json={"running": running})
        port = request.url.port
        if port in slots_by_port:
            return httpx.Response(200, json=slots_by_port[port])
        raise httpx.ConnectError("gone", request=request)
    return httpx.MockTransport(handler)


@pytest.fixture
def mock_http(monkeypatch):
    def install(slots_by_port, running):
        transport = _transport(slots_by_port, running)
        real = httpx.AsyncClient

        def client(*a, **k):
            k["transport"] = transport
            return real(*a, **k)

        monkeypatch.setattr(llm_mod.httpx, "AsyncClient", client)
    monkeypatch.setattr(settings, "llm_server_url", "http://llama-server:8080")
    monkeypatch.setattr(settings, "gpu_yield_models", ["gemma-4-26b-a4b"])
    monkeypatch.setattr(settings, "gpu_yield_all_resident", True)
    monkeypatch.setattr(settings, "gpu_busy_ignore_models", ["qwen3-embedding"])
    return install


RUNNING = [
    {"model": "gemma-4-26b-a4b", "proxy": "http://127.0.0.1:5801", "state": "ready"},
    {"model": "qwen4-35b-a3b", "proxy": "http://127.0.0.1:5802", "state": "ready"},
    {"model": "qwen3-embedding", "proxy": "http://127.0.0.1:5803", "state": "ready"},
]
REAL = {"is_processing": True, "n_prompt_tokens": 900, "params": {"max_tokens": 400}}
PROBE = {"is_processing": True, "n_prompt_tokens": 3, "params": {"max_tokens": 1}}
IDLE = {"is_processing": False}


async def test_busy_when_qwen4_generates(mock_http):
    mock_http({5801: [IDLE, IDLE], 5802: [REAL, IDLE], 5803: [REAL]}, RUNNING)
    assert await llm_mod.gpu_busy_now() is True


async def test_idle_when_only_embedding_and_probes(mock_http):
    mock_http({5801: [PROBE, IDLE], 5802: [IDLE, IDLE], 5803: [REAL]}, RUNNING)
    assert await llm_mod.gpu_busy_now() is False


async def test_error_counts_as_busy(monkeypatch):
    monkeypatch.setattr(settings, "llm_server_url", "http://127.0.0.1:1")
    assert await llm_mod.gpu_busy_now() is True


async def test_batch_fallback_refused_while_gpu_busy(monkeypatch):
    monkeypatch.setattr(settings, "llm_batch_local_fallback_when_idle", True)
    monkeypatch.setattr(llm_mod, "gpu_lease_held", lambda: False)

    async def no():
        return False

    async def yes():
        return True

    monkeypatch.setattr(llm_mod, "_live_model_active", no)
    monkeypatch.setattr(llm_mod, "gpu_busy_now", yes)
    assert await llm_mod._gpu_idle_for_batch() is False
    monkeypatch.setattr(llm_mod, "gpu_busy_now", no)
    assert await llm_mod._gpu_idle_for_batch() is True


async def test_slow_probe_counts_as_busy(monkeypatch):
    """A llama-swap slower than the probe budget -> busy (remote), never a hang."""
    import asyncio

    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    real = httpx.AsyncClient
    seen = {}

    def client(*a, **k):
        seen["timeout"] = k.get("timeout")
        k["transport"] = httpx.MockTransport(handler)
        return real(*a, **k)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", client)
    assert await asyncio.wait_for(llm_mod.gpu_busy_now(probe_timeout=0.3), 2) is True
    assert seen["timeout"] == 0.3
