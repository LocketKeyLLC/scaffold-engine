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


def _keyed_request():
    """§17.2940 — /health gives its detail only to a keyed caller; these tests read the detail, so they call the
    route the way the SPA, doctor and the pipelines do: with the engine's own key."""
    from starlette.requests import Request
    from app.config import settings as _s
    key = _s.scaffold_api_key.get_secret_value()
    return Request({"type": "http", "method": "GET", "path": "/health", "query_string": b"",
                    "headers": [(b"x-api-key", key.encode())]})


async def _short_wait_for(aw, timeout):
    return await _real_wait_for(aw, min(timeout, 0.2))


async def test_concurrent_and_repeated_polls_probe_once_per_dependency():
    calls = {"a": 0, "b": 0}

    def probe(name):
        async def _p():
            calls[name] += 1
            await asyncio.sleep(0.05)
            return {"status": "up", "n": calls[name]}
        return _p

    with patch.object(health.settings, "health_cache_ttl_s", 5.0):
        outs = await asyncio.gather(*[health.probe_cached(n, probe(n)) for n in ("a", "b") * 4])
        again = await health.probe_cached("a", probe("a"))
    assert calls == {"a": 1, "b": 1}                     # one probe per dependency, each under its own name
    assert all(o["n"] == 1 for o in outs) and again["n"] == 1


async def test_ttl_zero_probes_every_call():
    calls = []

    async def probe():
        calls.append(1)
        return {"status": "up"}

    with patch.object(health.settings, "health_cache_ttl_s", 0):
        for _ in range(3):
            await health.probe_cached("a", probe)
    assert len(calls) == 3


async def test_the_engines_own_blocks_are_never_served_from_the_cache():
    """The cache holds only the live probes: two /health calls inside the TTL still read the engine's state
    fresh (live CI, 2026-12-12: a whole-response cache served the first call's OOM blocks to the second)."""
    from app import main as m
    seen = []

    async def fake_build(app, state, *, detail):
        seen.append(1)
        return {"n": len(seen)}

    with patch.object(m, "build_health_response", fake_build), \
         patch.object(health.settings, "health_cache_ttl_s", 60.0):
        assert (await m.health(_keyed_request()))["n"] == 1 and (await m.health(_keyed_request()))["n"] == 2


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
            outs = [await health.build_health_response(m.app, None, detail=True) for _ in range(3)]
        finally:
            release.set()
    assert all(o["checks"]["milvus"]["status"] == "down" for o in outs)
    assert len(started) == 1 and started[0].startswith("health-milvus")
