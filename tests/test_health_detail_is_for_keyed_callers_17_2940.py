"""§17.2940 — /health stays key-less for container healthchecks and uptime pingers, but only a caller holding a valid
X-API-Key gets the per-dependency detail (model names, pool URLs, cache sizes, alert destinations, warning text).

Driven through the real route (`app.main.health` via TestClient), the real key check (`app.auth.caller_holds_a_key`
-> `authenticate_request`) and the real body builder; only the three gating probes' answers are supplied, in the shape
the real `_check_pg` / `_check_ollama` / `_check_milvus` return."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import auth, health
from app.config import settings
from app.main import app

_MODEL = "made-up-coder:7b"
_KEY = {"X-API-Key": settings.scaffold_api_key.get_secret_value()}
_LIVENESS_KEYS = {"status", "warnings", "timestamp", "checks", "auth_enabled", "detail"}


def _probes(pg="up", ollama="up", milvus="up"):
    answers = {
        "postgresql": {"status": pg, "latency_ms": 2},
        "ollama": {"status": ollama, "latency_ms": 4, "models_loaded": [_MODEL] if ollama == "up" else []},
        "milvus": {"status": milvus, "latency_ms": 3, "collection_count": 2 if milvus == "up" else 0,
                   "entry_count": 4321 if milvus == "up" else 0},
    }
    seen: list[str] = []

    async def fake_probe_cached(name, probe):
        seen.append(name)
        return dict(answers[name])
    return fake_probe_cached, seen


@pytest.fixture
def client():
    sidecar_calls: list[str] = []

    async def no_sidecar(label):
        sidecar_calls.append(label)
        return {"status": "up", "latency_ms": 1}

    async def no_searxng():
        return {"status": "up", "latency_ms": 1}

    with patch.object(health, "_check_sidecar_cached", no_sidecar), \
         patch.object(health, "_check_searxng", no_searxng):
        c = TestClient(app)
        c.sidecar_calls = sidecar_calls  # type: ignore[attr-defined]
        yield c


def test_a_caller_without_a_key_gets_the_verdict_and_no_detail(client):
    fake, seen = _probes()
    with patch.object(health, "probe_cached", fake):
        r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == _LIVENESS_KEYS
    assert body["status"] == "healthy" and body["detail"] == "liveness"
    assert body["checks"] == {} and body["warnings"] == []
    assert _MODEL not in r.text and "4321" not in r.text and "entry_count" not in r.text
    assert sorted(seen) == ["milvus", "ollama", "postgresql"], "only the three gating probes run key-less"
    assert client.sidecar_calls == [], "a key-less poll must not fan out to the sidecars"


@pytest.mark.parametrize("bad", ["not-the-key", "", " "])
def test_a_wrong_or_empty_key_gets_no_detail(client, bad):
    fake, _ = _probes()
    with patch.object(health, "probe_cached", fake):
        r = client.get("/health", headers={"X-API-Key": bad})
    assert r.status_code == 200
    assert r.json()["detail"] == "liveness" and r.json()["checks"] == {}
    assert _MODEL not in r.text


def test_a_keyed_caller_gets_every_dependency(client):
    fake, _ = _probes()
    with patch.object(health, "probe_cached", fake):
        r = client.get("/health", headers=_KEY)
    assert r.status_code == 200
    body = r.json()
    assert body["detail"] == "full" and body["status"] == "healthy"
    assert body["checks"]["ollama"]["models_loaded"] == [_MODEL]
    assert body["checks"]["milvus"]["entry_count"] == 4321
    for name in ("postgresql", "redis", "reranker", "ngspice", "searxng", "alerts"):
        assert name in body["checks"], name


@pytest.mark.parametrize("pg,ollama,milvus,expected", [
    ("up", "up", "up", "healthy"),
    ("up", "up", "down", "degraded"),
    ("down", "up", "up", "unhealthy"),
    ("up", "down", "up", "unhealthy"),
    ("down", "down", "down", "unhealthy"),
])
def test_the_key_less_verdict_tracks_the_dependencies_and_matches_the_keyed_one(client, pg, ollama, milvus, expected):
    fake, _ = _probes(pg, ollama, milvus)
    with patch.object(health, "probe_cached", fake):
        unkeyed = client.get("/health")
        keyed = client.get("/health", headers=_KEY)
    assert unkeyed.status_code == keyed.status_code == 200
    assert unkeyed.json()["status"] == expected
    assert keyed.json()["status"] == expected


def test_a_probe_that_raised_counts_as_down_key_less(client):
    import asyncio

    async def raising(name, probe):
        if name == "milvus":
            raise asyncio.CancelledError()
        return {"status": "up", "latency_ms": 1}
    with patch.object(health, "probe_cached", raising):
        r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "degraded"


def test_a_failing_scoped_key_lookup_fails_closed_not_500(client):
    fake, _ = _probes()

    async def broken_resolve(session, key):
        raise RuntimeError("database is down")
    with patch.object(health, "probe_cached", fake), \
         patch.object(settings, "multi_user_enabled", True), \
         patch.object(auth, "resolve_key", broken_resolve):
        r = client.get("/health", headers={"X-API-Key": "a-scoped-key-that-is-not-the-master"})
    assert r.status_code == 200
    assert r.json()["detail"] == "liveness" and r.json()["status"] == "healthy"


def test_a_live_scoped_key_gets_the_detail(client):
    from app.authz import Principal
    fake, _ = _probes()

    async def resolve(session, key):
        return object() if key == "scoped-made-up-key" else None
    with patch.object(health, "probe_cached", fake), \
         patch.object(settings, "multi_user_enabled", True), \
         patch.object(auth, "resolve_key", resolve), \
         patch.object(auth, "principal_for_key_row", lambda row: Principal(identity="alice", role="user")):
        good = client.get("/health", headers={"X-API-Key": "scoped-made-up-key"})
        bad = client.get("/health", headers={"X-API-Key": "revoked-made-up-key"})
    assert good.json()["detail"] == "full" and good.json()["checks"]["ollama"]["models_loaded"] == [_MODEL]
    assert bad.json()["detail"] == "liveness"


def test_with_auth_disabled_every_caller_gets_the_detail(client):
    fake, _ = _probes()
    with patch.object(health, "probe_cached", fake), patch.object(settings, "scaffold_auth_disabled", True):
        r = client.get("/health")
    assert r.json()["detail"] == "full" and r.json()["auth_enabled"] is False


def test_a_milvus_probe_that_finishes_after_its_loop_closed_does_not_leave_milvus_down():
    """The busy flag read an asyncio wrapper completed through its loop; a probe thread that returned after that loop
    closed left it pending forever, so every later /health said Milvus was down (order-dependent test flake)."""
    import asyncio
    import threading

    from app import main as m
    release = threading.Event()
    real_wait_for = asyncio.wait_for

    class _Milvus:
        def __init__(self, hang):
            self.hang = hang

        def list_collections(self):
            if self.hang:
                release.wait(10)
            return ["toon_v2"]

        def get_collection_stats(self, name):
            return {"row_count": 5}

    async def short_wait_for(aw, timeout):
        return await real_wait_for(aw, min(timeout, 0.2))

    health.clear_health_cache()
    with patch.object(m, "get_milvus_client", lambda: _Milvus(True)), \
         patch.object(health.asyncio, "wait_for", short_wait_for):
        first = asyncio.run(health.build_health_response(m.app, None, detail=True))   # loop A times out, then closes
    assert first["checks"]["milvus"]["status"] == "down"
    release.set()                            # the probe thread returns only now, after loop A is gone
    for _ in range(100):
        if not health.milvus_probe_busy():
            break
        threading.Event().wait(0.05)
    assert not health.milvus_probe_busy(), "the finished probe still reads as running"
    health.clear_health_cache()
    with patch.object(m, "get_milvus_client", lambda: _Milvus(False)):
        later = asyncio.run(health.build_health_response(m.app, None, detail=True))   # loop B
    assert later["checks"]["milvus"]["status"] == "up"
