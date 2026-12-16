"""§17.3060 — the running engine says which build it is.

The image's ENGINE_COMMIT / ENGINE_VERSION (Dockerfile build args → ENV → Settings) reach callers through
``app.version.engine_identity``: the keyed /health body (deploy_smoke.sh compares its commit to the deployed HEAD)
and /auth/whoami. Driven through the real /health route with the same probe seam as the §17.2940 tests."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import health
from app.authz import ADMIN_PRINCIPAL
from app.config import Settings, settings
from app.main import app
from app.routers import auth_info
from app.version import engine_identity

_KEY = {"X-API-Key": settings.scaffold_api_key.get_secret_value()}
_SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def client():
    async def probe(name, _probe):
        return {"status": "up", "latency_ms": 1, "models_loaded": [], "collection_count": 0, "entry_count": 0}

    async def up(*_a):
        return {"status": "up", "latency_ms": 1}

    with patch.object(health, "probe_cached", probe), patch.object(health, "_check_sidecar_cached", up), \
         patch.object(health, "_check_searxng", up):
        yield TestClient(app)


@pytest.mark.parametrize("commit,version,want", [
    (_SHA, "v1.7.0", {"version": "v1.7.0", "commit": _SHA, "dirty": False}),
    (f"{_SHA}-dirty", "v1.7.0-3-g0123456-dirty",
     {"version": "v1.7.0-3-g0123456-dirty", "commit": f"{_SHA}-dirty", "dirty": True}),
    ("", "", {"version": "unknown", "commit": "unknown", "dirty": False}),
    ("  ", "\n", {"version": "unknown", "commit": "unknown", "dirty": False}),
])
def test_identity_reads_the_settings_and_names_what_the_build_never_got(commit, version, want):
    with patch.object(settings, "engine_commit", commit), patch.object(settings, "engine_version", version):
        assert engine_identity() == want


def test_the_image_env_fills_the_settings(monkeypatch):
    # the Dockerfile's ENV names are the settings' own env names
    monkeypatch.setenv("ENGINE_COMMIT", _SHA)
    monkeypatch.setenv("ENGINE_VERSION", "v1.7.0")
    s = Settings()
    assert (s.engine_commit, s.engine_version) == (_SHA, "v1.7.0")


def test_a_keyed_health_carries_the_engine_and_the_liveness_body_does_not(client):
    with patch.object(settings, "engine_commit", _SHA), patch.object(settings, "engine_version", "v1.7.0"):
        keyed = client.get("/health", headers=_KEY).json()
        open_ = client.get("/health").json()
    assert keyed["detail"] == "full"
    assert keyed["engine"] == {"version": "v1.7.0", "commit": _SHA, "dirty": False}
    assert open_["detail"] == "liveness" and "engine" not in open_
    assert _SHA not in str(open_)


@pytest.mark.asyncio
async def test_whoami_names_the_engine():
    with patch.object(settings, "engine_commit", _SHA), patch.object(settings, "engine_version", "v1.7.0"):
        out = await auth_info.whoami(principal=ADMIN_PRINCIPAL)
    assert out["engine"] == {"version": "v1.7.0", "commit": _SHA, "dirty": False}
