"""LLM inference helper — supports llama-server (primary) and Ollama (fallback).

Retry + timeout policy (April 2026 industry standard, documented in Appendix H
of OVERNIGHT_REPORT_2026-04-11.md + nobrainr memory
``ollama-chat-retry-policy-2026-04-11``).

Why the defaults below look the way they do:

* **DEFAULT_LLM_TIMEOUT = 600s** matches OpenAI Python SDK default (10 min) and
  llama.cpp server's own ``LLAMA_ARG_TIMEOUT`` default (600s). Qwen3.5-35B-A3B
  is pinned at ``n_parallel=1`` because its hybrid SWA architecture invalidates
  recurrent state between requests when slots > 1 (see nobrainr memory
  ``id:019d3f0e``). With one slot, requests queue inside llama-server and wait
  their turn. The client's job is to WAIT, not to retry.

* **RETRYABLE_STATUSES = {429, 500, 502, 503, 504, 529}** — transient server
  errors worth retrying. Matches OpenAI SDK (408/409/429/5xx) modulo Anthropic's
  529 (overloaded_error). ``404`` is explicitly excluded because it almost
  always signals a config error, not a transient condition.

* **RETRYABLE_EXCEPTIONS** — ``ConnectError``, ``PoolTimeout``,
  ``RemoteProtocolError`` only. Critically, ``httpx.ReadTimeout`` and
  ``httpx.WriteTimeout`` are NOT retried: when the single-slot llama-server
  queues a request, the client's read-timeout fires before the server returns.
  Retrying pushes a DUPLICATE request onto the queue behind the still-running
  first one, doubling load and strictly making things worse. This is the exact
  cascade that caused quality_scoring / contextual_prefix_backfill /
  entity_enrichment to time out 5+ times in 24h on 2026-04-10/11. Instead,
  raise ReadTimeout so the caller lengthens its own timeout next time.

* **Decorrelated jitter** (AWS Builders' Library canonical pattern since 2015):
  ``sleep = min(cap, uniform(base, prev * 3))``. This beats raw exponential
  backoff when multiple clients contend — which is exactly our pattern when
  scheduler jobs and MCP user calls fire concurrently.

* **DEFAULT_LLM_MAX_RETRIES = 2** (3 total attempts) matches OpenAI SDK default.
  Before this change the retry count was 5 (unconfigurable) which amplified
  the ReadTimeout cascade by ~3×.
"""

import asyncio
import collections as _collections
import contextvars
import datetime as _dt
import fcntl
import json
import logging
import os
import random
import stat
import time
from contextlib import asynccontextmanager
from collections.abc import Iterable
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from nobrainr.config import settings
from nobrainr.extraction.json_salvage import (
    _JS_KEY_RE,  # noqa: F401
    _NL_ACTION_RE,  # noqa: F401
    _NL_DECISION_RE,  # noqa: F401
    extract_json as _extract_json,
    normalize_list as _normalize_list,  # noqa: F401
    quote_js_keys as _quote_js_keys,  # noqa: F401
    salvage_nl_decision as _salvage_nl_decision,  # noqa: F401
    try_parse as _try_parse,  # noqa: F401
    wrap_schema_strict as _wrap_schema_strict,
)

logger = logging.getLogger("nobrainr")


# ──────────────────────────────────────────────
# Live-vs-scheduler priority cooldown (2026-04-20)
# ──────────────────────────────────────────────
# llama-server is pinned at n_parallel=1 (Qwen3.6 hybrid SWA requires it).
# That means ONE request in-flight at a time, FIFO. Background scheduler
# jobs (quality_scoring, entity_merging, etc.) and live MCP calls (memory
# extraction on agent-driven stores, chat, tool invocations) all share the
# same single slot. Without priority, scheduler work starves interactive
# UX for minutes at a time.
#
# This module keeps a monotonic "last live call" timestamp. Any scheduler
# call checks it before dispatching and yields for up to `cooldown_s` if a
# live call fired recently. Cascades naturally: as long as agents keep
# calling, scheduler stays paused. Once agents go quiet, scheduler
# resumes. Live calls themselves never wait.
#
# This is not perfect priority — a scheduler call already in-flight can
# still delay the next live call by up to `timeout` seconds — but it
# eliminates the common case where scheduler fires back-to-back for
# minutes and completely starves the agent path. As the KB backlog
# drains over time, scheduler LLM rate drops to ~1 call / few min and
# the cooldown becomes invisible.
_last_live_call_ts: float = 0.0
_LIVE_COOLDOWN_S: float = 5.0
_LIVE_COOLDOWN_POLL_S: float = 0.5

# 2026-12-02: set by the memory_write_worker after its one bounded pre-park.
# Calls inside the row's timeout budget must not park a second time — under
# sustained live Gemma use (nightly assistant eval) that in-call park ran
# inside the 600 s row budget and every queued write died as
# "worker row timeout" (queue stalled 03:58 → 06:5x on 2026-12-02).
_live_park_done: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nobrainr_live_park_done", default=False,
)

def copy_context_without_live_park() -> contextvars.Context:
    """Return a copy of the current context with the batch pre-park flag cleared.

    Used when spawning fire-and-forget background tasks from inside a
    pre-parked write-queue row so the child task does not inherit the parent's
    already-parked state and bypass live-GPU yielding.
    """
    ctx = contextvars.copy_context()
    ctx.run(_live_park_done.set, False)
    return ctx


@asynccontextmanager
async def pre_park_for_batch(
    caller_kind: str = "scheduler",
    *,
    max_wait_s: float | None = None,
):
    """Pre-park once before a bounded batch row, then mark ``_live_park_done``
    so inner LLM calls do not park a second time inside the row timeout."""
    park_token = None
    try:
        if not (
            settings.llm_remote_mode == "split"
            and split_prefers_remote(caller_kind)
        ):
            await wait_for_live_quiet(caller_kind, max_wait_s=max_wait_s)
        park_token = _live_park_done.set(True)
    except Exception:
        pass
    try:
        yield
    finally:
        if park_token is not None:
            _live_park_done.reset(park_token)


# Scheduler-in-flight gauge (2026-05-01).
# Architectural commitment: live retrieval NEVER queues at llama-server.
# When a scheduler/write-queue call is currently holding the GPU
# (n_parallel=1 means the next request waits until the current one
# finishes), a live LLM call would queue for up to job-timeout seconds.
# Instead we raise LiveLLMSkipped so the caller's optional LLM enhancement
# (expand/hyde/decompose/etc.) gracefully degrades to retrieval-only.
# This is the only way to guarantee retrieval p99 latency on a single-GPU
# setup short of running a second LLM on a separate device.
_scheduler_in_flight: int = 0


class LiveLLMSkipped(Exception):
    """Raised when a live LLM call is short-circuited because the GPU is
    busy with scheduler work. Callers MUST catch this and return their
    cheap fallback result — the retrieval contract is "never block live
    paths on the GPU"."""


# ── LLM activity ring buffer (2026-04-20) ─────────────────────────────
# Rolling window of recent llama-server call metadata, exposed via
# /api/health/detailed for dashboard observability. Pure in-memory, no
# persistence — when the container restarts the buffer starts fresh.
# Keeps the dashboard's "Live Pulse" honest: the queue depth alone
# doesn't tell you whether the LLM is actively working or stalled.
_LLM_ACTIVITY_MAX = 30
_llm_recent_calls: "_collections.deque[dict]" = _collections.deque(maxlen=_LLM_ACTIVITY_MAX)
_llm_active_calls: int = 0


def llm_activity_snapshot() -> dict:
    """Return a JSON-serialisable snapshot of recent LLM activity."""
    return {
        "active_calls": _llm_active_calls,
        "recent_calls": list(_llm_recent_calls),
    }


def _llm_finalize(call_record: dict, start_ts: float, status: str, *, track_scheduler: bool = False) -> None:
    """Mark an LLM call record as completed. Patches the deque entry in place.

    When ``track_scheduler`` is True (i.e. this was not a live call), also
    decrements the scheduler-in-flight gauge so live callers can resume
    making LLM-enhanced requests as soon as the GPU frees up.
    """
    global _llm_active_calls, _scheduler_in_flight
    call_record["status"] = status
    call_record["duration_ms"] = int((time.monotonic() - start_ts) * 1000)
    if track_scheduler:
        _scheduler_in_flight = max(0, _scheduler_in_flight - 1)
    _llm_active_calls = max(0, _llm_active_calls - 1)


def _mark_live_call() -> None:
    """Bump the last-live-call timestamp. Called by MCP request paths."""
    global _last_live_call_ts
    _last_live_call_ts = time.monotonic()


# ──────────────────────────────────────────────
# GPU-yield recency (2026-10-07 rewrite)
# ──────────────────────────────────────────────
# llama-swap v250 removed /api/metrics (confirmed 404 on the live instance).
# What's left: /metrics is Prometheus host+GPU telemetry with no per-model
# field at all; /running gives residency only (already the wrong signal per
# the old docstring here — flips the instant one scheduler call slips
# through); /upstream/<model>/slots gives a live is_processing SNAPSHOT
# (confirmed empirically) with no timestamp or history. None of these
# remember request history for us the way /api/metrics used to — and the
# 2026-08-20 assumption that this didn't matter anymore ("every local
# consumer shares ONE llama-swap model") was simply wrong: the live
# config.yaml chat group has 5 exclusive members (qwen3-8b, qwen3.6-27b,
# qwen3.8-27b, qwen3.6-27b-vision, qwen3.8-27b-vision), so eviction is live,
# not hypothetical — confirmed by observing qwen3.8-27b resident while
# qwen3-8b was not.
#
# So nobrainr keeps that memory itself: gpu_yield_poll_loop (started once at
# scheduler startup) samples the snapshot every gpu_yield_poll_s and stamps
# _gpu_yield_last_busy_ts whenever it catches a yield model genuinely
# mid-request. _live_model_active() just compares "now" against nobrainr's
# own stamp — no network call, no reliance on any upstream endpoint
# remembering anything on our behalf. Survives the next time llama-swap's
# API changes shape again.
_gpu_yield_last_busy_ts: float = 0.0

# Only ever used against a model /running already reported resident, so a
# timeout here is a genuine anomaly, not "model not loaded". The probe hits
# the upstream's own port, never llama-swap's /upstream/<model>/ (which
# starts the model — see _poll_gpu_yield_once).
_GPU_YIELD_PROBE_TIMEOUT_S = 3.0

_gpu_yield_warned_at: float = 0.0
_GPU_YIELD_WARN_INTERVAL_S = 3600.0  # re-warn hourly, not once-ever


def _warn_gpu_yield_unavailable(exc: Exception) -> None:
    """Say loudly, and REPEATEDLY, that the GPU-yield probe is broken.

    Warn-once (2026-08-20) is mechanically correct but operationally
    silent: this container runs for days, and json-file log rotation here
    keeps only ~2 days of output — a flag that logs ONE time near process
    start is gone from ``docker logs`` long before anyone has reason to
    look. That's exactly what happened: the real warning almost certainly
    fired once on 2026-08-20 and then rotated out while the underlying
    404s kept accumulating silently for weeks. Re-warning hourly instead
    of once keeps at least one copy inside any retention window measured
    in hours, not seconds.
    """
    global _gpu_yield_warned_at
    now = time.monotonic()
    if now - _gpu_yield_warned_at < _GPU_YIELD_WARN_INTERVAL_S:
        return
    _gpu_yield_warned_at = now
    logger.warning(
        "GPU-yield probe broken (%s: %.120s) against %s for models %s — "
        "scheduler work will NOT park for live GPU use until this is "
        "fixed. Re-logged hourly so log rotation can't hide it.",
        type(exc).__name__, str(exc), settings.llm_server_url,
        settings.gpu_yield_models,
    )


def direct_slots_url(proxy: str | None) -> str | None:
    """llama-server's own /slots for a resident model, bypassing llama-swap.

    /running reports each model's upstream as ``http://localhost:<port>``
    (localhost inside the llama-swap container). The upstreams bind
    0.0.0.0, so the same port answers on the llama-swap host name.
    """
    port = urlsplit(proxy or "").port
    host = urlsplit(settings.llm_server_url).hostname
    if not (port and host):
        return None
    return f"http://{host}:{port}/slots"


# Backwards-compatible alias
_direct_slots_url = direct_slots_url


async def _poll_gpu_yield_once() -> None:
    """One sampling pass: check residency first (cheap, always answers
    fast), then only probe /slots for yield models that are actually
    loaded, and only count real usage, not heartbeats.

    Never through llama-swap's /upstream/<model>/: that route STARTS the
    model. A model evicted between /running and the probe (or listed while
    still stopping) was reloaded by the probe itself — 2026-10-19 nobrainr
    polled qwen3-8b back into the chat slot and pushed the live app's gemma out.
    The upstream's own port refuses once the model is gone, loading nothing.
    """
    global _gpu_yield_last_busy_ts
    if not settings.gpu_yield_models:
        return
    async with httpx.AsyncClient(timeout=_GPU_YIELD_PROBE_TIMEOUT_S) as client:
        try:
            resp = await client.get(f"{settings.llm_server_url}/running")
            resp.raise_for_status()
            resident = {
                m.get("model"): m.get("proxy")
                for m in resp.json().get("running", [])
                if m.get("state", "ready") == "ready"
            }
        except Exception as exc:
            _warn_gpu_yield_unavailable(exc)
            return
        for model in _watched_models(resident.keys()):
            url = _direct_slots_url(resident[model])
            if url is None:
                _warn_gpu_yield_unavailable(
                    ValueError(f"no upstream port for {model}: {resident[model]!r}"))
                continue
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                slots = resp.json()
            except httpx.ConnectError:
                continue  # evicted since /running: nothing to watch
            except Exception as exc:
                _warn_gpu_yield_unavailable(exc)
                continue
            for slot in slots:
                if not slot.get("is_processing"):
                    continue
                # Probe filter (2026-08-15, carried over from the old
                # /api/metrics fields): the main app's backend heartbeats
                # qwen3-8b with 1-token requests every few seconds. A
                # request this small proves the server is alive, not
                # that a human is mid-conversation — only real usage
                # should re-arm the park.
                params = slot.get("params") or {}
                if (slot.get("n_prompt_tokens") or 0) <= 8 and (
                        params.get("max_tokens") or 0) <= 2:
                    continue
                _gpu_yield_last_busy_ts = time.monotonic()
                break


def _watched_models(resident: Iterable[str]) -> list[str]:
    """Models whose activity means "the GPU is in use by someone else".

    gpu_yield_models always; with gpu_yield_all_resident also every other
    resident model except gpu_busy_ignore_models (embeddings, reranker)."""
    resident = set(resident)
    watched = set(settings.gpu_yield_models) & resident
    if settings.gpu_yield_all_resident:
        watched |= resident - set(settings.gpu_busy_ignore_models)
    return sorted(watched)


async def gpu_busy_now(probe_timeout: float | None = None) -> bool:
    """Instant check: is any watched resident model processing a real request?

    Same probe filter as the poll loop (1-token heartbeats do not count).
    Any error (or a probe slower than ``probe_timeout``) counts as busy — the
    caller then stays off the local GPU."""
    timeout = _GPU_YIELD_PROBE_TIMEOUT_S if probe_timeout is None else probe_timeout
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{settings.llm_server_url}/running")
            resp.raise_for_status()
            resident = {
                m.get("model"): m.get("proxy")
                for m in resp.json().get("running", [])
                if m.get("state", "ready") == "ready"
            }
            for model in _watched_models(resident.keys()):
                url = _direct_slots_url(resident[model])
                if url is None:
                    return True
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                except httpx.ConnectError:
                    continue
                for slot in resp.json():
                    if not slot.get("is_processing"):
                        continue
                    params = slot.get("params") or {}
                    if (slot.get("n_prompt_tokens") or 0) <= 8 and (
                            params.get("max_tokens") or 0) <= 2:
                        continue
                    return True
        return False
    except Exception:
        return True


# At most one nobrainr side call holds a local slot at a time, so the live app
# always keeps at least one of gemma's two.
_side_slot_lock = asyncio.Lock()


async def local_slot_free(model: str) -> bool:
    """True when ``model`` is resident and one of its slots is idle.

    Reads /running and the upstream's own /slots (never /upstream/<model>/,
    which loads the model). Any error counts as busy.
    """
    try:
        async with httpx.AsyncClient(timeout=_GPU_YIELD_PROBE_TIMEOUT_S) as client:
            resp = await client.get(f"{settings.llm_server_url}/running")
            resp.raise_for_status()
            proxy = next(
                (m.get("proxy") for m in resp.json().get("running", [])
                 if m.get("model") == model and m.get("state", "ready") == "ready"),
                None,
            )
            url = _direct_slots_url(proxy)
            if url is None:
                return False
            resp = await client.get(url)
            resp.raise_for_status()
            return any(not s.get("is_processing") for s in resp.json())
    except Exception:
        return False


async def side_chat(
    system: str,
    user: str,
    schema: dict,
    *,
    model: str,
    timeout: float,
    temperature: float = 0.2,
    think: bool = False,
) -> dict:
    """Live helper calls (deep_recall follow-ups, evidence_gather steps).

    Local only when ``model`` already has a free slot and no other side
    call holds one; otherwise the remote. The live app shares gemma's two slots
    and must never queue behind nobrainr, and a non-resident model is never
    loaded for this.
    """
    _llm_pause_gate_live()
    if not _remote_enabled():
        return await ollama_chat(
            system, user, schema, model=model, temperature=temperature,
            timeout=timeout, caller_kind="live", think=think,
        )
    if not _side_slot_lock.locked() and await local_slot_free(model):
        async with _side_slot_lock:
            return await ollama_chat(
                system, user, schema, model=model, temperature=temperature,
                timeout=timeout, caller_kind="live", think=think,
            )
    return await asyncio.wait_for(
        _remote_chat(system, user, schema, temperature=temperature, think=think),
        timeout=timeout,
    )


async def gpu_yield_poll_loop() -> None:
    """Background task: keep _gpu_yield_last_busy_ts fresh forever.
    No-op loop when gpu_yield_models is empty. Started once at scheduler
    startup (see scheduler.py)."""
    if not settings.gpu_yield_models:
        return
    while True:
        try:
            await _poll_gpu_yield_once()
        except Exception:
            logger.exception("gpu_yield_poll_loop: unexpected failure, continuing")
        await asyncio.sleep(settings.gpu_yield_poll_s)


async def _live_model_active() -> bool:
    """True when a gpu_yield model served a request within
    gpu_yield_recent_s. Pure local check — no network call; recency is
    maintained by gpu_yield_poll_loop sampling on a fixed cadence and
    stamping _gpu_yield_last_busy_ts. (Previously this made its own HTTP
    call to llama-swap's /api/metrics, which carried per-model request
    history itself. v250 removed that endpoint with no per-model
    replacement, so nobrainr now keeps the history itself instead of
    asking an upstream that no longer remembers it.)
    """
    if not settings.gpu_yield_models:
        return False
    return (time.monotonic() - _gpu_yield_last_busy_ts) < settings.gpu_yield_recent_s


# ──────────────────────────────────────────────
# Host-wide GPU lease (2026-10-17)
# ──────────────────────────────────────────────
# Render/FLUX jobs on this host take an exclusive flock on
# settings.gpu_lease_path while they own the GPU (other GPU users on the host).
# Incident 2026-10-17 01:00: the night batch window sent a qwen3.8-27b load
# into a running Cycles render -> 58/62 GB RAM, swap full, render reaped.
# While the lease is held nobrainr must not cause any local chat-model load:
# batch work goes remote-only, local scheduler calls park, live calls take
# their cheap fallback. We probe with LOCK_SH|LOCK_NB and release at once —
# never hold it, never take LOCK_EX.
_gpu_lease_warned_at: float = 0.0


def gpu_lease_held() -> bool:
    """True while another process holds the host GPU lease exclusively."""
    global _gpu_lease_warned_at
    path = settings.gpu_lease_path
    if not path:
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        # A missing mount silently disables the protection — say so hourly,
        # same reasoning as _warn_gpu_yield_unavailable.
        now = time.monotonic()
        if now - _gpu_lease_warned_at >= _GPU_YIELD_WARN_INTERVAL_S:
            _gpu_lease_warned_at = now
            logger.warning(
                "GPU lease file %s unreadable (%s) — nobrainr will NOT yield "
                "the GPU to renders. Is the lease directory mounted at /gpu?",
                path, exc,
            )
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ── LLM pause switch (2026-11-24) ────────────────────────────────────────
# See settings.llm_pause_path. Read at most every _LLM_PAUSE_CACHE_S so a
# busy scheduler doesn't stat the file per call.
_LLM_PAUSE_CACHE_S = 5.0
# Required owner of the pause file (root on the host; tests patch it).
_LLM_PAUSE_OWNER_UID = 0
_llm_pause_cache: tuple[float, float | None] = (-1e9, None)
_llm_pause_bad_warned: str = ""
_llm_pause_parked: int = 0
_llm_pause_parked_total: int = 0
_llm_pause_live_skipped: int = 0
# Counters at the start of the current pause, None while no pause is active. The end of a pause is logged once with
# the totals of THIS process (ceo 25.11.: `docker exec python -c llm_pause_snapshot()` starts a new process and
# always reads 0, so the night measurement needs the numbers in the log).
_llm_pause_start_counts: tuple[int, int] | None = None


def _llm_pause_warn(path: str, why: str) -> None:
    """Warn once per distinct reason, so a bad file doesn't spam every 5 s."""
    global _llm_pause_bad_warned
    if why != _llm_pause_bad_warned:
        _llm_pause_bad_warned = why
        logger.warning("LLM pause file %s %s — ignored (no pause)", path, why)


def _read_llm_pause_until() -> float | None:
    """Parse the pause file into an epoch end time (clamped), or None."""
    path = settings.llm_pause_path
    if not path:
        return None
    # Only a root-owned regular file that nobody else can write counts
    # (redteam 24.11.: a writable dir would let any mounter pause nobrainr).
    # O_NOFOLLOW + fstat checks the very file we read, no lstat/open race.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        _llm_pause_warn(path, f"unreadable or symlink ({exc.__class__.__name__})")
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != _LLM_PAUSE_OWNER_UID or st.st_mode & 0o022:
            _llm_pause_warn(path, f"not a root-owned regular file without group/other write (mode {oct(st.st_mode & 0o7777)}, uid {st.st_uid})")
            return None
        raw = os.read(fd, 200).decode("utf-8", "replace").strip()
    finally:
        os.close(fd)
    if not raw:
        return None
    try:
        end = _dt.datetime.fromisoformat(raw)
    except ValueError:
        _llm_pause_warn(path, f"holds no ISO time ({raw[:40]!r})")
        return None
    if end.tzinfo is None:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            end = end.replace(tzinfo=ZoneInfo(settings.night_window_tz))
        except (ZoneInfoNotFoundError, ValueError):
            end = end.replace(tzinfo=_dt.timezone.utc)
    until = end.timestamp()
    ceiling = time.time() + settings.llm_pause_max_h * 3600
    if until > ceiling:
        logger.warning(
            "LLM pause file %s ends %s — beyond llm_pause_max_h=%.1f, clamped",
            path, end.isoformat(), settings.llm_pause_max_h,
        )
        until = ceiling
    return until


def llm_pause_until() -> float | None:
    """Epoch seconds until which nobrainr makes no chat-model call, or None."""
    global _llm_pause_cache
    now_m = time.monotonic()
    checked, until = _llm_pause_cache
    if now_m - checked >= _LLM_PAUSE_CACHE_S:
        until = _read_llm_pause_until()
        _llm_pause_cache = (now_m, until)
    aktiv = until if until is not None and until > time.time() else None
    _llm_pause_track(aktiv is not None)
    return aktiv


def _llm_pause_track(active: bool) -> None:
    """Log the start and, once, the end of a pause with the counters of this process."""
    global _llm_pause_start_counts
    if active and _llm_pause_start_counts is None:
        _llm_pause_start_counts = (_llm_pause_parked_total, _llm_pause_live_skipped)
        logger.info("LLM pause started: parked_total=%d live_skipped=%d",
                    _llm_pause_parked_total, _llm_pause_live_skipped)
    elif not active and _llm_pause_start_counts is not None:
        parked0, skipped0 = _llm_pause_start_counts
        _llm_pause_start_counts = None
        logger.info("LLM pause ended: parked_total=%d live_skipped=%d (this pause: parked=%d live_skipped=%d)",
                    _llm_pause_parked_total, _llm_pause_live_skipped,
                    _llm_pause_parked_total - parked0, _llm_pause_live_skipped - skipped0)


def llm_paused() -> bool:
    return llm_pause_until() is not None


def llm_pause_snapshot() -> dict:
    """Counters for the dashboard / the operator's before-after proof."""
    until = llm_pause_until()
    return {
        "until": _dt.datetime.fromtimestamp(until, _dt.timezone.utc).isoformat() if until else None,
        "parked_now": _llm_pause_parked,
        "parked_total": _llm_pause_parked_total,
        "live_skipped_total": _llm_pause_live_skipped,
    }


def _llm_pause_gate_live() -> None:
    """Live callers never wait: skip the LLM step while paused."""
    global _llm_pause_live_skipped
    if llm_paused():
        _llm_pause_live_skipped += 1
        raise LiveLLMSkipped("nobrainr LLM pause active; skipping live LLM step")


async def _wait_for_llm_pause() -> None:
    """Park a non-live call while the pause is set, then resume with jitter.

    Unbounded like _wait_for_gpu_lease: the pause end time is itself bounded
    (llm_pause_max_h), and the job-level timeout in scheduler.py stays the
    backstop. Re-checks after the jitter in case a new pause was written."""
    global _llm_pause_parked, _llm_pause_parked_total
    while llm_paused():
        _llm_pause_parked += 1
        _llm_pause_parked_total += 1
        logger.info("LLM call parked: nobrainr LLM pause (parked now %d)", _llm_pause_parked)
        try:
            while llm_paused():
                await asyncio.sleep(settings.gpu_yield_poll_s)
        finally:
            _llm_pause_parked -= 1
        await asyncio.sleep(random.uniform(0, max(settings.llm_pause_resume_jitter_s, 0.0)))


async def _gpu_idle_for_batch() -> bool:
    """May a failed remote batch call fall back to the local model?

    Only with llm_batch_local_fallback_when_idle, no render holding the
    lease, and no live gpu_yield model use recently. A lease taken after
    this check is still honoured: the local path parks on it."""
    return (
        settings.llm_batch_local_fallback_when_idle
        and not gpu_lease_held()
        and not await _live_model_active()
        and not await gpu_busy_now()
    )


async def _wait_for_gpu_lease() -> None:
    """Park a scheduler call while the GPU lease is held. Unbounded on
    purpose: proceeding mid-render is exactly the incident; the job-level
    timeout in scheduler.py is the backstop."""
    if not gpu_lease_held():
        return
    logger.info("scheduler LLM call parked: host GPU lease held (render)")
    while gpu_lease_held():
        await asyncio.sleep(settings.gpu_yield_poll_s)


async def wait_for_live_quiet(
    caller_kind: str, max_wait_s: float | None = None,
) -> None:
    """Public alias for ``_wait_for_live_quiet``."""
    return await _wait_for_live_quiet(caller_kind, max_wait_s=max_wait_s)


async def _wait_for_live_quiet(
    caller_kind: str, max_wait_s: float | None = None,
) -> None:
    """If this is a scheduler call and a live call fired recently, yield.

    ``max_wait_s`` bounds the GPU-yield park (default
    ``settings.gpu_yield_max_wait_s``). When the caller already parked once
    for this unit of work (``_live_park_done``) only the GPU-yield park is
    skipped; the short live-call cooldown below still applies, so live MCP
    calls keep their priority.
    """
    if caller_kind != "scheduler":
        return
    limit = settings.gpu_yield_max_wait_s if max_wait_s is None else max_wait_s
    while True:
        remaining = _LIVE_COOLDOWN_S - (time.monotonic() - _last_live_call_ts)
        if remaining <= 0:
            break
        await asyncio.sleep(min(_LIVE_COOLDOWN_POLL_S, remaining))
    # GPU yield: park while a live-preferred model served requests
    # recently. The park clears recent_s after the last live request;
    # max_wait bounds it under sustained live load.
    if _live_park_done.get():
        return
    waited = 0.0
    while waited < limit and await _live_model_active():
        if waited == 0.0:
            logger.info(
                "scheduler LLM call parked: live model %s active on GPU chat slot",
                settings.gpu_yield_models,
            )
        await asyncio.sleep(settings.gpu_yield_poll_s)
        waited += settings.gpu_yield_poll_s

# ──────────────────────────────────────────────
# Retry + timeout policy (see module docstring for rationale)
# ──────────────────────────────────────────────

# Default per-request HTTP timeout. Matches OpenAI Python SDK + llama.cpp
# server ``LLAMA_ARG_TIMEOUT`` default. The server-side queue for our single
# slot can legitimately hold requests for minutes when multiple callers
# contend; 10 minutes gives enough headroom for realistic bursts while the
# job-level ``asyncio.wait_for(..., LLM_JOB_TIMEOUT=30*60)`` remains the
# ultimate safety net in scheduler.py.
DEFAULT_LLM_TIMEOUT = 600.0

# Max retry attempts per call (total attempts = 1 + this). 2 matches OpenAI
# Python SDK's default and is small enough to avoid amplifying load during
# contention.
DEFAULT_LLM_MAX_RETRIES = 2

# HTTP statuses that indicate a transient server condition. 404 is NOT here
# — it means the endpoint/model is wrong, not that we should retry. 529 is
# Anthropic's overloaded_error, harmless to include for forward-compat.
RETRYABLE_STATUSES = {429, 500, 502, 503, 504, 529}

# httpx exceptions worth retrying. Importantly excludes ReadTimeout and
# WriteTimeout — those mean "the client gave up waiting on a server that's
# probably still working" and retrying makes the queue worse, not better.
RETRYABLE_EXCEPTIONS = (
    httpx.ConnectError,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)

# Decorrelated jitter parameters (AWS standard mode).
_JITTER_BASE = 0.2   # min sleep
_JITTER_CAP = 30.0   # max sleep per retry


def _next_jitter_sleep(prev: float) -> float:
    """Decorrelated-jitter backoff: ``min(cap, uniform(base, prev * 3))``."""
    return min(_JITTER_CAP, random.uniform(_JITTER_BASE, max(_JITTER_BASE, prev) * 3))


_llm_client: httpx.AsyncClient | None = None
_ollama_client: httpx.AsyncClient | None = None
_remote_client: httpx.AsyncClient | None = None


def _get_llm_client() -> httpx.AsyncClient:
    """Client for llama-server (GPU LLM inference).

    Base timeout matches ``DEFAULT_LLM_TIMEOUT`` so that calls without an
    explicit per-request timeout still get the April-2026-standard 10-min
    wait window instead of the previous 5-min one.
    """
    global _llm_client
    if _llm_client is None or _llm_client.is_closed:
        _llm_client = httpx.AsyncClient(
            base_url=settings.llm_server_url, timeout=DEFAULT_LLM_TIMEOUT
        )
    return _llm_client


def _get_remote_client() -> httpx.AsyncClient:
    """Client for the remote OpenAI-compatible LLM (see config.llm_remote_*).

    Separate pool from ``_get_llm_client`` on purpose: the remote host has
    its own latency profile and rate limits, and a stalled local pool must
    never starve the escape hatch that exists precisely for that case.
    """
    global _remote_client
    if _remote_client is None or _remote_client.is_closed:
        headers = {}
        if settings.llm_remote_api_key:
            headers["Authorization"] = f"Bearer {settings.llm_remote_api_key}"
        _remote_client = httpx.AsyncClient(
            base_url=settings.llm_remote_url,
            timeout=settings.llm_remote_timeout,
            headers=headers,
        )
    return _remote_client


def _remote_enabled() -> bool:
    """True when a usable remote LLM is configured and switched on."""
    return (
        settings.llm_remote_mode in ("fallback", "parallel", "split")
        and bool(settings.llm_remote_url)
        and bool(settings.llm_remote_model)
    )


_remote_semaphore: asyncio.Semaphore | None = None
_remote_semaphore_limit: int | None = None


def _get_remote_semaphore() -> asyncio.Semaphore:
    """Bound concurrent remote calls (see config.llm_remote_max_concurrency).

    Rebuilt when the configured limit changes so tests can tune it without
    a process restart.
    """
    global _remote_semaphore, _remote_semaphore_limit
    limit = max(1, settings.llm_remote_max_concurrency)
    if _remote_semaphore is None or _remote_semaphore_limit != limit:
        _remote_semaphore = asyncio.Semaphore(limit)
        _remote_semaphore_limit = limit
    return _remote_semaphore


_remote_rate_lock: asyncio.Lock | None = None
_remote_call_times: "_collections.deque[float]" = _collections.deque()


def _get_remote_rate_lock() -> asyncio.Lock:
    global _remote_rate_lock
    if _remote_rate_lock is None:
        _remote_rate_lock = asyncio.Lock()
    return _remote_rate_lock


async def _remote_rate_gate() -> None:
    """Block until issuing one more remote request stays inside the cap.

    Sliding 60s window over actual call timestamps. This exists because the
    remote's limit is a RATE, and a concurrency semaphore cannot enforce a
    rate: two workers making ~2s calls back-to-back sit at 2 in flight while
    reaching ~60 req/min. Hetzner allows 10 req/60s, and we measured 14 429s
    in one minute at concurrency 2 before this gate existed.
    """
    limit = settings.llm_remote_rate_limit_per_min
    if limit <= 0:
        return
    while True:
        async with _get_remote_rate_lock():
            now = time.monotonic()
            while _remote_call_times and now - _remote_call_times[0] >= 60.0:
                _remote_call_times.popleft()
            if len(_remote_call_times) < limit:
                _remote_call_times.append(now)
                return
            # Sleep only until the oldest call ages out of the window.
            wait = 60.0 - (now - _remote_call_times[0]) + 0.05
        await asyncio.sleep(wait)


def _in_hour_window(spec: str, now: _dt.datetime | None = None) -> bool:
    """True when ``now`` (server local time) falls inside an "HH-HH" window.

    May wrap midnight ("23-07"). A malformed value disables the window
    rather than failing the call — an unparseable config should cost
    throughput, never correctness. Shared by every HH-HH-windowed setting
    (``llm_local_batch_hours``, ``night_window``, ...).
    """
    spec = (spec or "").strip()
    if not spec:
        return False
    try:
        start_raw, end_raw = spec.split("-", 1)
        start, end = int(start_raw), int(end_raw)
    except ValueError:
        logger.warning("hour window %r is not 'HH-HH' — ignoring the window", spec)
        return False
    if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
        logger.warning("hour window %r is not a usable range — ignoring", spec)
        return False
    hour = (now or _dt.datetime.now()).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end  # wraps midnight


def _in_local_batch_window(now: _dt.datetime | None = None) -> bool:
    """True when split mode should keep batch work on the local GPU.

    Window is ``settings.llm_local_batch_hours`` as "HH-HH" in server local
    time and may wrap midnight ("23-07").
    """
    return _in_hour_window(settings.llm_local_batch_hours, now)


def _clock_window_seconds_left(
    spec: str, tz_name: str, now: _dt.datetime | None = None
) -> float:
    """Seconds until the end of an "HH:MM-HH:MM" window, 0.0 when outside it.

    The window is read in ``tz_name`` and may wrap midnight ("23:00-01:30").
    Start is inclusive, end exclusive. A malformed spec or an unknown timezone
    disables the window (returns 0.0) with a warning — a typo must cost a
    quiet hour, never stop the job for good. A tz-aware ``now`` is converted
    to ``tz_name``; a naive one is taken as already being local time there.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    spec = (spec or "").strip()
    if not spec:
        return 0.0
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("timezone %r unknown — ignoring clock window %r", tz_name, spec)
        return 0.0
    try:
        start_s, end_s = spec.split("-", 1)
        sh, sm = (int(x) for x in start_s.strip().split(":", 1))
        eh, em = (int(x) for x in end_s.strip().split(":", 1))
        if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
            raise ValueError(spec)
    except ValueError:
        logger.warning("clock window %r is not 'HH:MM-HH:MM' — ignoring it", spec)
        return 0.0
    start, end = sh * 60 + sm, eh * 60 + em
    if start == end:
        return 0.0
    if now is None:
        now = _dt.datetime.now(tz)
    elif now.tzinfo is not None:
        now = now.astimezone(tz)
    cur = now.hour * 60 + now.minute + now.second / 60
    if start < end:
        inside = start <= cur < end
        left = end - cur
    else:  # wraps midnight
        inside = cur >= start or cur < end
        left = (end - cur) if cur < end else (24 * 60 - cur + end)
    return left * 60 if inside else 0.0


def fact_extraction_blackout_seconds(now: _dt.datetime | None = None) -> float:
    """Seconds left in ``settings.fact_extraction_blackout``, 0.0 when outside."""
    return _clock_window_seconds_left(
        settings.fact_extraction_blackout, settings.night_window_tz, now
    )


def in_night_window(now: _dt.datetime | None = None) -> bool:
    """True inside ``settings.night_window`` ("HH-HH", ``settings.night_window_tz``).

    Used by jobs that run a bigger batch / shorter interval only off-peak
    (fact_extraction, key_expansion). Independent of ``llm_local_batch_hours``:
    this is about job cadence, not which LLM leg (local/remote) a call takes.

    Explicitly timezone-aware (unlike ``_in_local_batch_window``, which uses
    naive server-local time) because the container's own clock may not be
    in the timezone the window was specified in — a wrong hour here would
    silently shift the whole window. A tz-aware ``now`` (e.g. a UTC
    timestamp, as a test might pass) is converted to ``night_window_tz``
    before use; a naive ``now`` is trusted as already being the right
    local hour.
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        tz = ZoneInfo(settings.night_window_tz)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning(
            "night_window_tz=%r is not a known timezone — ignoring the window",
            settings.night_window_tz,
        )
        return False
    if now is None:
        now = _dt.datetime.now(tz)
    elif now.tzinfo is not None:
        now = now.astimezone(tz)
    return _in_hour_window(settings.night_window, now)


# Backwards-compatible alias
_in_night_window = in_night_window


def split_prefers_remote(caller_kind: str) -> bool:
    """In split mode, does this caller's work belong on the remote leg?"""
    if caller_kind == "live":
        return False
    return not _in_local_batch_window()


# Backwards-compatible alias
_split_prefers_remote = split_prefers_remote


def _get_ollama_client() -> httpx.AsyncClient:
    """Client for Ollama (embeddings only)."""
    global _ollama_client
    if _ollama_client is None or _ollama_client.is_closed:
        _ollama_client = httpx.AsyncClient(
            base_url=settings.ollama_url, timeout=180.0
        )
    return _ollama_client


# ──────────────────────────────────────────────
# Deep LLMGateway interface (injectable transport + GPU arbiter)
# ──────────────────────────────────────────────
class LLMTransport(Protocol):
    """Adapter boundary for executing local and remote structured completions."""

    async def complete_local(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        model: str | None = None,
        temperature: float = 0.7,
        num_ctx: int = 8192,
        timeout: float = ...,
        max_retries: int = ...,
        keep_alive: str = "24h",
        think: bool = False,
        caller_kind: str = "scheduler",
    ) -> dict: ...

    async def complete_remote(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        temperature: float = 0.7,
        think: bool = False,
    ) -> dict: ...


class GpuArbiter(Protocol):
    """Adapter boundary for GPU pause switches, render leases, and split-mode routing."""

    def gate_live_pause(self) -> None: ...

    async def wait_for_pause(self) -> None: ...

    def lease_held(self) -> bool: ...

    async def gpu_idle_for_batch(self) -> bool: ...

    def split_prefers_remote(self, caller_kind: str) -> bool: ...


class _RuntimeTransport:
    """Default production transport backed by ``_ollama_chat_local`` and ``_remote_chat``."""

    async def complete_local(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        model: str | None = None,
        temperature: float = 0.7,
        num_ctx: int = 8192,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        max_retries: int = DEFAULT_LLM_MAX_RETRIES,
        keep_alive: str = "24h",
        think: bool = False,
        caller_kind: str = "scheduler",
    ) -> dict:
        return await _ollama_chat_local(
            system,
            user,
            schema,
            model=model,
            temperature=temperature,
            num_ctx=num_ctx,
            timeout=timeout,
            max_retries=max_retries,
            keep_alive=keep_alive,
            think=think,
            caller_kind=caller_kind,
        )

    async def complete_remote(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        temperature: float = 0.7,
        think: bool = False,
    ) -> dict:
        return await _remote_chat(
            system, user, schema, temperature=temperature, think=think
        )


class _RuntimeGpuArbiter:
    """Default production arbiter delegating to module-level GPU/pause helpers."""

    def gate_live_pause(self) -> None:
        _llm_pause_gate_live()

    async def wait_for_pause(self) -> None:
        await _wait_for_llm_pause()

    def lease_held(self) -> bool:
        return gpu_lease_held()

    async def gpu_idle_for_batch(self) -> bool:
        return await _gpu_idle_for_batch()

    async def gpu_busy_now(self, probe_timeout: float | None = None) -> bool:
        return await gpu_busy_now(probe_timeout)

    def split_prefers_remote(self, caller_kind: str) -> bool:
        return _split_prefers_remote(caller_kind)


class LLMGateway:
    """Deep structured-completion gateway hiding routing, pause, lease, and
    fallback/parallel policies behind injectable transport + arbiter seams."""

    def __init__(
        self,
        *,
        transport: LLMTransport | None = None,
        arbiter: GpuArbiter | None = None,
        remote_enabled_fn: Any = None,
        remote_mode_fn: Any = None,
        batch_local_fallback_fn: Any = None,
    ) -> None:
        self._transport = transport or _RuntimeTransport()
        self._arbiter = arbiter or _RuntimeGpuArbiter()
        self._remote_enabled_fn = remote_enabled_fn or (lambda: _remote_enabled())
        self._remote_mode_fn = remote_mode_fn or (lambda: settings.llm_remote_mode)
        self._batch_local_fallback_fn = batch_local_fallback_fn or (
            lambda: settings.llm_batch_local_fallback
        )

    async def chat(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        model: str | None = None,
        temperature: float = 0.7,
        num_ctx: int = 8192,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        max_retries: int = DEFAULT_LLM_MAX_RETRIES,
        keep_alive: str = "24h",
        think: bool = False,
        caller_kind: str = "scheduler",
    ) -> dict:
        if caller_kind == "live":
            self._arbiter.gate_live_pause()
        else:
            await self._arbiter.wait_for_pause()

        kwargs = dict(
            model=model, temperature=temperature, num_ctx=num_ctx, timeout=timeout,
            max_retries=max_retries, keep_alive=keep_alive, think=think,
            caller_kind=caller_kind,
        )
        if caller_kind != "live":
            return await self._route(system, user, schema, **kwargs)
        # Live callers (search enhancements) get ONE deadline for the whole
        # route, local + remote + any fallback. Before 2026-12-12 a local
        # timeout fell through to an unbounded remote retry (or the reverse)
        # and a 2.5 s enhancement held a GPU slot for ~80 s.
        try:
            return await asyncio.wait_for(
                self._route(system, user, schema, **kwargs), timeout=timeout
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise LiveLLMSkipped(
                f"live LLM deadline {timeout:.1f}s exceeded; retrieval without enhancement"
            ) from exc

    async def _gpu_busy(self, deadline_s: float) -> bool:
        """Live pre-check. The probe may use at most a fifth of the live
        deadline (cap 0.5 s), so a slow llama-swap costs the local leg, not
        the whole enhancement (redteam, nobrainr#220)."""
        probe = getattr(self._arbiter, "gpu_busy_now", None)
        if probe is None:
            return False
        return bool(await probe(probe_timeout=min(0.5, max(0.05, deadline_s / 5))))

    async def _route(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        model: str | None,
        temperature: float,
        num_ctx: int,
        timeout: float,
        max_retries: int,
        keep_alive: str,
        think: bool,
        caller_kind: str,
    ) -> dict:
        if not self._remote_enabled_fn():
            return await self._transport.complete_local(
                system,
                user,
                schema,
                model=model,
                temperature=temperature,
                num_ctx=num_ctx,
                timeout=timeout,
                max_retries=max_retries,
                keep_alive=keep_alive,
                think=think,
                caller_kind=caller_kind,
            )

        local_call = self._transport.complete_local(
            system,
            user,
            schema,
            model=model,
            temperature=temperature,
            num_ctx=num_ctx,
            timeout=timeout,
            max_retries=max_retries,
            keep_alive=keep_alive,
            think=think,
            caller_kind=caller_kind,
        )

        def remote_call():
            return self._transport.complete_remote(
                system, user, schema, temperature=temperature, think=think
            )

        if caller_kind != "live" and self._arbiter.lease_held():
            local_call.close()
            return await remote_call()

        # Live call while another model (or another caller) is generating on
        # the GPU: never queue behind it locally — remote, or skip on deadline.
        if caller_kind == "live" and await self._gpu_busy(timeout):
            local_call.close()
            return await remote_call()

        mode = self._remote_mode_fn()
        if mode == "parallel":
            return await _race_local_remote(local_call, remote_call)

        if mode == "split" and self._arbiter.split_prefers_remote(caller_kind):
            try:
                result = await remote_call()
            except asyncio.CancelledError:
                local_call.close()
                raise
            except Exception as exc:
                batch_fb = self._batch_local_fallback_fn()
                if not batch_fb and await self._arbiter.gpu_idle_for_batch():
                    logger.warning(
                        "remote LLM unavailable (%s: %.120s) — GPU idle, falling back to local",
                        type(exc).__name__,
                        str(exc),
                    )
                    return await local_call
                if not batch_fb:
                    local_call.close()
                    logger.warning(
                        "remote LLM unavailable (%s: %.120s) — local batch fallback disabled, failing this call",
                        type(exc).__name__,
                        str(exc),
                    )
                    raise
                logger.warning(
                    "remote LLM unavailable (%s: %.120s) — falling back to local",
                    type(exc).__name__,
                    str(exc),
                )
                return await local_call
            local_call.close()
            return result

        try:
            return await local_call
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "local LLM unavailable (%s: %.120s) — retrying on remote %s/%s",
                type(exc).__name__,
                str(exc),
                settings.llm_remote_url,
                settings.llm_remote_model,
            )
            return await remote_call()


default_gateway = LLMGateway()


async def _remote_chat(
    system: str,
    user: str,
    schema: dict,
    *,
    temperature: float = 0.7,
    think: bool = False,
) -> dict:
    """Single-shot schema-constrained call against the remote LLM.

    Deliberately thin: no retry ladder, no GPU-yield bookkeeping, no
    scheduler accounting. The remote endpoint exists to answer when the
    local slot cannot, so a failure here must surface fast rather than
    spend another minute backing off.

    Payload is byte-for-byte the shape ``_ollama_chat_local`` sends, minus
    the model name. Verified 2026-08-20 against Hetzner's vLLM: strict
    json_schema and enum constraints are honoured, and
    ``enable_thinking: false`` suppresses the reasoning trace that
    Qwen3.8 otherwise emits by default.
    """
    payload: dict = {
        "model": settings.llm_remote_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": 4096,
        "temperature": temperature,
        "top_p": 0.8,
        "top_k": 20,
        "min_p": 0.0,
        "stream": False,
    }
    if schema:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "structured_output",
                "strict": True,
                "schema": _wrap_schema_strict(schema),
            },
        }
    if not think:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    client = _get_remote_client()
    attempts = max(0, settings.llm_remote_rate_limit_retries) + 1
    for attempt in range(attempts):
        await _remote_rate_gate()
        async with _get_remote_semaphore():
            resp = await client.post("/v1/chat/completions", json=payload)
        if resp.status_code != 429:
            break
        # 429 means "retry shortly", not "this backend is broken". Falling
        # straight through to the local GPU costs far more than waiting:
        # local runs ~17 tok/s. Honour Retry-After when the server sends it.
        if attempt == attempts - 1:
            logger.warning(
                "remote rate-limited %d times; giving up to the local leg. "
                "Consider lowering llm_remote_rate_limit_per_min (now %d).",
                attempts, settings.llm_remote_rate_limit_per_min,
            )
            break
        try:
            delay = float(resp.headers.get("retry-after", ""))
        except ValueError:
            delay = _next_jitter_sleep(_JITTER_BASE)
        logger.info(
            "remote 429 (attempt %d/%d) — waiting %.1fs before retrying remote",
            attempt + 1, attempts, delay,
        )
        await asyncio.sleep(min(delay, 60.0))
    resp.raise_for_status()
    data = resp.json()
    content = (
        data.get("choices", [{}])[0].get("message", {}).get("content", "")
    )
    if not content or not content.strip():
        raise ValueError("Empty remote LLM content")
    return _extract_json(content, schema)


async def ollama_chat(
    system: str,
    user: str,
    schema: dict,
    *,
    model: str | None = None,
    temperature: float = 0.7,
    num_ctx: int = 8192,
    timeout: float = DEFAULT_LLM_TIMEOUT,
    max_retries: int = DEFAULT_LLM_MAX_RETRIES,
    keep_alive: str = "24h",
    think: bool = False,
    caller_kind: str = "scheduler",
) -> dict:
    """Schema-constrained chat routed through ``default_gateway``."""
    return await default_gateway.chat(
        system,
        user,
        schema,
        model=model,
        temperature=temperature,
        num_ctx=num_ctx,
        timeout=timeout,
        max_retries=max_retries,
        keep_alive=keep_alive,
        think=think,
        caller_kind=caller_kind,
    )


async def _race_local_remote(local_coro, remote_factory) -> dict:
    """Run local and remote concurrently; return the first usable result.

    If the first finisher raises, the other is awaited rather than
    propagating — the whole point of racing is that either side alone is
    sufficient. Only when both fail does the local error surface, since
    that is the one operators can act on.
    """
    local_task = asyncio.ensure_future(local_coro)
    remote_task = asyncio.ensure_future(remote_factory())
    pending = {local_task, remote_task}
    local_exc: Exception | None = None
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if task is local_task:
                        local_exc = exc
                    logger.warning(
                        "%s LLM leg failed in parallel mode (%s: %.120s)",
                        "local" if task is local_task else "remote",
                        type(exc).__name__, str(exc),
                    )
                    continue
                return result
        raise local_exc or RuntimeError("both LLM legs failed with no error captured")
    finally:
        for task in (local_task, remote_task):
            if not task.done():
                task.cancel()


async def _ollama_chat_local(
    system: str,
    user: str,
    schema: dict,
    *,
    model: str | None = None,
    temperature: float = 0.7,
    num_ctx: int = 8192,
    timeout: float = DEFAULT_LLM_TIMEOUT,
    max_retries: int = DEFAULT_LLM_MAX_RETRIES,
    keep_alive: str = "24h",
    think: bool = False,
    caller_kind: str = "scheduler",
) -> dict:
    """Send a schema-constrained request to llama-server (OpenAI-compatible API).

    Uses /v1/chat/completions with ``response_format: json_schema`` for
    grammar-constrained decoding. Confirmed working with
    Qwen3.5-35B-A3B-UD-Q4_K_XL on llama.cpp build b8580 (2026-04-09):
    the ``json_schema`` variant takes a different code path than the broken
    ``json_object`` variant and honours the schema cleanly, including enums.

    Falls back to robust JSON extraction + natural-language salvage on the
    (rare) occasions the server drops the schema constraint.

    Sampling defaults match Qwen3 team's official non-thinking-mode params
    (temp=0.7, top_p=0.8, top_k=20, min_p=0) per the Qwen3 model card.

    Args:
        system: System prompt.
        user: User message.
        schema: JSON schema — passed as ``response_format.json_schema.schema``
            AND summarised in the prompt for double-reinforcement.
        model: Ignored (llama-server serves a single model).
        temperature: LLM temperature (default matches Qwen3 official params).
        num_ctx: Context window size (managed by llama-server config).
        timeout: HTTP timeout in seconds.
        keep_alive: Ignored (llama-server keeps model loaded permanently).
        think: Enable model thinking/reasoning (disable for structured tasks).

    Returns:
        Parsed JSON dict from the LLM response.
    """
    global _llm_active_calls, _scheduler_in_flight

    # Architectural commitment (2026-05-01): live retrieval NEVER queues
    # at llama-server behind scheduler work. n_parallel=1 means the second
    # caller waits until the first completes — which can be minutes for
    # extraction/distill/etc. So if a scheduler/write-queue call is
    # currently holding the GPU, raise LiveLLMSkipped immediately and let
    # the caller fall back to its cheap path (retrieval without LLM
    # enhancement). Retrieval result quality drops slightly under load,
    # but latency stays predictable.
    if caller_kind == "live" and _scheduler_in_flight > 0:
        raise LiveLLMSkipped(
            f"GPU busy with {_scheduler_in_flight} scheduler call(s); "
            "skipping live LLM enhancement"
        )

    # Priority cooldown: scheduler calls yield briefly if a live MCP call
    # fired in the last few seconds. Live callers skip this entirely and
    # bump the timestamp so subsequent scheduler traffic backs off.
    if caller_kind == "live":
        if gpu_lease_held():
            raise LiveLLMSkipped(
                "host GPU lease held (render); skipping live LLM enhancement"
            )
        _mark_live_call()
    else:
        await _wait_for_gpu_lease()
        await _wait_for_live_quiet(caller_kind)

    # Record LLM call for dashboard observability. We push the start
    # marker now and patch it with the outcome + duration below.
    track_scheduler = caller_kind != "live"
    if track_scheduler:
        _scheduler_in_flight += 1
    call_start_ts = time.monotonic()
    # Short, bounded prompt preview (never leaks full prompts — just
    # enough for the user to know *what kind* of work is in flight).
    _prompt_preview = (user or system or "")[:600].strip()
    call_record = {
        "started_at": time.time(),
        "caller_kind": caller_kind,
        "prompt_preview": _prompt_preview,
        "status": "in_flight",
        "duration_ms": 0,
    }
    _llm_recent_calls.append(call_record)
    _llm_active_calls += 1

    client = _get_llm_client()

    # Model resolves to whatever llama-swap exposes (canonical name or alias).
    # Hardcoding "qwen3-35b" silently broke after the Qwen3.6 migration —
    # llama-swap renamed the slot to qwen3-36b-opencode (alias qwen3.6:35b)
    # and started returning 400 "could not find real modelID for qwen3-35b".
    payload: dict = {
        "model": model or settings.extraction_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": 4096,
        "temperature": temperature,
        "top_p": 0.8,
        "top_k": 20,
        "min_p": 0.0,
        "stream": False,
    }

    # Grammar-constrained decoding via OpenAI-compatible json_schema.
    # Works on current llama.cpp build; injects additionalProperties:false
    # recursively so "strict" mode is safe for all in-repo schemas.
    if schema:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "structured_output",
                "strict": True,
                "schema": _wrap_schema_strict(schema),
            },
        }

    # Disable thinking for structured output (saves tokens + time)
    if not think:
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    total_attempts = max_retries + 1
    last_exc: Exception | None = None
    prev_sleep = _JITTER_BASE

    for attempt in range(total_attempts):
        try:
            resp = await client.post(
                "/v1/chat/completions", json=payload, timeout=timeout,
            )
            if resp.status_code in RETRYABLE_STATUSES:
                last_exc = httpx.HTTPStatusError(
                    f"HTTP {resp.status_code}",
                    request=resp.request, response=resp,
                )
                if attempt < max_retries:
                    prev_sleep = _next_jitter_sleep(prev_sleep)
                    logger.warning(
                        "llama-server HTTP %d (attempt %d/%d), "
                        "sleeping %.1fs with decorrelated jitter before retry",
                        resp.status_code, attempt + 1, total_attempts, prev_sleep,
                    )
                    await asyncio.sleep(prev_sleep)
                    continue
                _llm_finalize(call_record, call_start_ts, "error")
                raise last_exc

            # Non-retryable HTTP error (e.g. 404, 400) — surface immediately.
            resp.raise_for_status()

            raw_text = resp.text
            if not raw_text or not raw_text.strip():
                last_exc = ValueError("Empty response body")
                if attempt < max_retries:
                    prev_sleep = _next_jitter_sleep(prev_sleep)
                    logger.warning(
                        "llama-server empty body (attempt %d/%d), sleeping %.1fs",
                        attempt + 1, total_attempts, prev_sleep,
                    )
                    await asyncio.sleep(prev_sleep)
                    continue
                _llm_finalize(call_record, call_start_ts, "error")
                raise last_exc

            data = resp.json()
            content = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )

            if not content or not content.strip():
                last_exc = ValueError("Empty LLM content")
                if attempt < max_retries:
                    prev_sleep = _next_jitter_sleep(prev_sleep)
                    logger.warning(
                        "llama-server empty content (attempt %d/%d), "
                        "sleeping %.1fs",
                        attempt + 1, total_attempts, prev_sleep,
                    )
                    await asyncio.sleep(prev_sleep)
                    continue
                _llm_finalize(call_record, call_start_ts, "error", track_scheduler=track_scheduler)
                raise last_exc

            _llm_finalize(call_record, call_start_ts, "ok", track_scheduler=track_scheduler)
            return _extract_json(content, schema)

        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            # IMPORTANT: do NOT retry on client-side timeouts.
            # llama-server is single-slot (n_parallel=1 is required for
            # Qwen3.5-35B-A3B hybrid SWA — see memory 019d3f0e). Requests
            # queue inside the server; a ReadTimeout here means the client's
            # timeout is shorter than the server's processing time. Retrying
            # sends a NEW request to the queue behind the still-running first
            # one, doubling load instead of freeing the server.
            logger.warning(
                "llama-server %s after %.0fs — NOT retrying "
                "(server is likely still processing; caller should "
                "lengthen timeout or accept the failure)",
                type(exc).__name__, timeout,
            )
            _llm_finalize(call_record, call_start_ts, "timeout", track_scheduler=track_scheduler)
            raise

        except RETRYABLE_EXCEPTIONS as exc:
            last_exc = exc
            if attempt < max_retries:
                prev_sleep = _next_jitter_sleep(prev_sleep)
                logger.warning(
                    "llama-server %s (attempt %d/%d), sleeping %.1fs",
                    type(exc).__name__, attempt + 1, total_attempts, prev_sleep,
                )
                await asyncio.sleep(prev_sleep)
                continue
            _llm_finalize(call_record, call_start_ts, "error", track_scheduler=track_scheduler)
            raise

        except json.JSONDecodeError as exc:
            last_exc = exc
            if attempt < max_retries:
                prev_sleep = _next_jitter_sleep(prev_sleep)
                logger.warning(
                    "llama-server malformed JSON (attempt %d/%d), "
                    "sleeping %.1fs: %.80s",
                    attempt + 1, total_attempts, prev_sleep, str(exc),
                )
                await asyncio.sleep(prev_sleep)
                continue
            _llm_finalize(call_record, call_start_ts, "error", track_scheduler=track_scheduler)
            raise

    # Unreachable — each branch either returns or raises — but keep a guard
    # for type-checker completeness.
    _llm_finalize(call_record, call_start_ts, "error", track_scheduler=track_scheduler)
    raise last_exc or RuntimeError("ollama_chat exhausted retries with no error captured")


async def ollama_generate(
    prompt: str,
    *,
    system: str | None = None,
    model: str | None = None,
    temperature: float = 0.3,
    num_ctx: int = 2048,
    timeout: float = DEFAULT_LLM_TIMEOUT,
    max_retries: int = DEFAULT_LLM_MAX_RETRIES,
    keep_alive: str = "24h",
    max_tokens: int = 512,
) -> str:
    """Generate plain text using llama-server.

    Used for HyDE hypothetical document generation and query decomposition.

    Same retry + timeout policy as :func:`ollama_chat` (see module docstring).
    ``ReadTimeout`` / ``WriteTimeout`` propagate to the caller; HyDE and
    query-decomposition callers are opt-in enhancements that gracefully
    degrade to un-enhanced search, so a raised timeout is fine.
    Both callers are live paths, so the pause switch skips instead of parking.
    """
    _llm_pause_gate_live()
    client = _get_llm_client()
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": model or settings.extraction_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }

    total_attempts = max_retries + 1
    last_exc: Exception | None = None
    prev_sleep = _JITTER_BASE

    for attempt in range(total_attempts):
        try:
            resp = await client.post(
                "/v1/chat/completions", json=payload, timeout=timeout,
            )
            if resp.status_code in RETRYABLE_STATUSES:
                last_exc = httpx.HTTPStatusError(
                    f"HTTP {resp.status_code}",
                    request=resp.request, response=resp,
                )
                if attempt < max_retries:
                    prev_sleep = _next_jitter_sleep(prev_sleep)
                    logger.warning(
                        "ollama_generate HTTP %d (attempt %d/%d), "
                        "sleeping %.1fs with decorrelated jitter before retry",
                        resp.status_code, attempt + 1, total_attempts, prev_sleep,
                    )
                    await asyncio.sleep(prev_sleep)
                    continue
                raise last_exc
            resp.raise_for_status()
            content = (
                resp.json()
                .get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            return content.strip() if content else ""

        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            # Do NOT retry — see ollama_chat above for rationale.
            logger.warning(
                "ollama_generate %s after %.0fs — NOT retrying",
                type(exc).__name__, timeout,
            )
            raise

        except RETRYABLE_EXCEPTIONS as exc:
            last_exc = exc
            if attempt < max_retries:
                prev_sleep = _next_jitter_sleep(prev_sleep)
                logger.warning(
                    "ollama_generate %s (attempt %d/%d), sleeping %.1fs",
                    type(exc).__name__, attempt + 1, total_attempts, prev_sleep,
                )
                await asyncio.sleep(prev_sleep)
                continue
            raise

    raise last_exc or RuntimeError("ollama_generate exhausted retries with no error captured")
