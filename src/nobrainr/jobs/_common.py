"""Shared helpers for background scheduler jobs."""

import asyncio
import socket

from nobrainr.config import settings

async def _yield_to_live_requests():
    """Brief pause between batch LLM calls to let live requests through."""
    await asyncio.sleep(settings.scheduler_inter_request_delay)

def _hostname() -> str:
    return socket.gethostname()
