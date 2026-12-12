"""§17.2603 — unauthenticated /health no longer fans out live probes per call, and a hung Milvus does not
park a new default-executor thread per poll."""
from __future__ import annotations

import asyncio
import threading
from unittest.mock import patch

import pytest

from app import health

pytestmark = pytest.mark.asyncio

_real_wait_for = asyncio.wait_for


async def _short_wait_for(aw, timeout):
    return await _real_wait_for(aw, min(timeout, 0.2))


async def test_concurrent_and_repeated_polls_probe_once():
    calls = []

    async def build(app, state):
        calls.append(1)
        await asyncio.sleep(0.05)
        return {"status": "healthy", "n": len(calls)}

    with patch.object(health, "build_health_response", build), \
         patch.object(health.settings, "health_cache_ttl_s", 5.0):
        outs = await asyncio.gather(*[health.cached_health_response(None, None) for _ in range(8)])
        again = await health.cached_health_response(None, None)
    assert len(calls) == 1 and all(o["n"] == 1 for o in outs) and again["n"] == 1


async def test_ttl_zero_probes_every_call():
    calls = []

    async def build(app, state):
        calls.append(1)
        return {"status": "healthy"}

    with patch.object(health, "build_health_response", build), \
         patch.object(health.settings, "health_cache_ttl_s", 0):
        for _ in range(3):
            await health.cached_health_response(None, None)
    assert len(calls) == 3


async def test_a_hung_milvus_parks_at_most_one_thread():
    """Milvus hangs: each probe times out, and later polls start no new thread while the first is stuck."""
    release = threading.Event()
    started = []

    class _Hung:
        def list_collections(self):
            started.append(threading.current_thread().name)
            release.wait(10)
            return []

    from app import main as m
    with patch.object(m, "get_milvus_client", lambda: _Hung()), \
         patch.object(health.asyncio, "wait_for", _short_wait_for):
        try:
            outs = [await health.build_health_response(m.app, None) for _ in range(3)]
        finally:
            release.set()
    assert all(o["checks"]["milvus"]["status"] == "down" for o in outs)
    assert len(started) == 1 and started[0].startswith("health-milvus")
