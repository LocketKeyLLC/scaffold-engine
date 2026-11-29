"""§17.2086 — a dependency that is late at boot is not a warning.

Live (server engine, after the 2026-11-29 10:00 ET host reboot): the orchestrator
came up before a CPU-only Ollama answered and before milvus-standalone was up,
and logged ``ollama_connection_failed``, ``milvus_connection_failed``,
``cloud_role_tags: ollama unreachable`` and an ERROR ``Failed to get Milvus
client`` — then recovered on its own. The startup checks now hand a missed
inline probe to a bounded background wait: one INFO line when the dependency
answers, ONE WARNING if it is still down when the window ends, and the startup
cloud-role-tag pull runs once Ollama answers.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest

from app import main  # imported at collection: its setup_logging resets the root handlers (caplog's too)
from app import startup_deps as sd
from app.utils import milvus_utils


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(sd, "RETRY_INTERVAL_S", 0.01)
    monkeypatch.setattr(sd, "ATTEMPT_TIMEOUT_S", 0.2)


def _flaky(fail_times: int, calls: list, name: str, detail: str = ""):
    """A probe that raises ``fail_times`` times, then answers."""
    async def probe() -> str:
        calls.append(name)
        if calls.count(name) <= fail_times:
            raise ConnectionRefusedError(111, "Connection refused")
        return detail
    return probe


def _msgs(caplog, level, logger="scaffold"):
    return [r.getMessage() for r in caplog.records if r.levelno == level and r.name == logger]


async def test_mixed_dependencies_ready_late_or_never(fast, caplog):
    calls: list[str] = []
    pulled: list[str] = []

    async def pull():
        assert calls.count("ollama") == 4, "on_ready runs only after the probe answered"
        pulled.append("cloud_role_tags")

    deps = [
        sd.Dependency("ollama", _flaky(3, calls, "ollama", "models_available=4"),
                      "ollama_connected", "ollama_connection_failed",
                      target="url=http://ollama.test:11434", on_ready=pull),
        sd.Dependency("milvus", _flaky(10**6, calls, "milvus"),
                      "milvus_connected", "milvus_connection_failed",
                      target="uri=http://milvus.test:19530"),
        sd.Dependency("searx", _flaky(0, calls, "searx"), "searx_connected", "searx_connection_failed"),
    ]
    with caplog.at_level(logging.INFO, logger="scaffold"):
        got = await sd.wait_for_dependencies(deps, started_at=time.monotonic(), window_s=0.3)
    assert got == {"ollama": True, "milvus": False, "searx": True}
    assert pulled == ["cloud_role_tags"]
    warns = _msgs(caplog, logging.WARNING)
    assert len(warns) == 1, warns
    assert warns[0].startswith("milvus_connection_failed: uri=http://milvus.test:19530 window_s=0 error=")
    assert "ConnectionRefusedError: [Errno 111] Connection refused" in warns[0]
    infos = _msgs(caplog, logging.INFO)
    assert [m.split(":")[0] for m in infos] == ["searx_connected", "ollama_connected"]
    assert infos[1].startswith("ollama_connected: url=http://ollama.test:11434 models_available=4 after_s=")


async def test_first_probe_miss_hands_over_without_a_warning(fast, caplog):
    calls: list[str] = []
    deps = [sd.Dependency(n, _flaky(1, calls, n), f"{n}_connected", f"{n}_connection_failed")
            for n in ("ollama", "milvus")]
    with caplog.at_level(logging.INFO, logger="scaffold"):
        inline = [await sd.first_probe(d, started_at=time.monotonic(), timeout_s=0.2, window_s=300)
                  for d in deps]
        waited = await sd.wait_for_dependencies(deps, started_at=time.monotonic(), window_s=5)
    assert inline == [False, False] and waited == {"ollama": True, "milvus": True}
    assert _msgs(caplog, logging.WARNING) == []
    infos = [m.split(":")[0] for m in _msgs(caplog, logging.INFO)]
    assert infos == ["ollama_not_ready_at_startup", "milvus_not_ready_at_startup",
                     "ollama_connected", "milvus_connected"]


async def test_no_window_warns_at_once(fast, caplog):
    calls: list[str] = []
    deps = [sd.Dependency(n, _flaky(1, calls, n), f"{n}_connected", f"{n}_connection_failed")
            for n in ("ollama", "milvus")]
    with caplog.at_level(logging.INFO, logger="scaffold"):
        for d in deps:
            assert not await sd.first_probe(d, started_at=time.monotonic(), timeout_s=0.2, window_s=0)
    assert [m.split(":")[0] for m in _msgs(caplog, logging.WARNING)] == [
        "ollama_connection_failed", "milvus_connection_failed"]


async def test_the_wait_is_cancelled_cleanly_on_shutdown(fast, caplog):
    calls: list[str] = []
    deps = [sd.Dependency(n, _flaky(10**6, calls, n), f"{n}_connected", f"{n}_connection_failed")
            for n in ("ollama", "milvus")]
    with caplog.at_level(logging.INFO, logger="scaffold"):
        task = sd.start_dependency_wait(deps, started_at=time.monotonic(), window_s=300)
        await asyncio.sleep(0.05)
        assert calls and not task.done()
        await sd.stop_dependency_wait(task)
    assert task.cancelled()
    assert _msgs(caplog, logging.WARNING) == [], "a shutdown is not the end of the window"
    assert sd.start_dependency_wait([], started_at=time.monotonic(), window_s=300) is None
    await sd.stop_dependency_wait(None)


async def test_a_blocking_probe_never_piles_up_threads(fast):
    started = []
    release = threading.Event()

    def slow_connect():
        started.append(1)
        release.wait(5)
        return object()

    probe = sd.executor_probe(slow_connect, detail="ok")
    for _ in range(3):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(probe(), timeout=0.05)
    release.set()
    assert await asyncio.wait_for(probe(), timeout=2) == "ok"
    assert started == [1], "every attempt waited on the one in-flight call"


def test_milvus_first_use_failure_is_info_inside_the_startup_window(monkeypatch, caplog):
    class _Down:
        def __init__(self, *a, **k):
            raise ConnectionError("Fail connecting to server on milvus.test:19530")

    monkeypatch.setattr(milvus_utils, "MilvusClient", _Down)
    monkeypatch.setattr(milvus_utils, "_cached_client", None)
    monkeypatch.setattr(milvus_utils, "_verified_at", 0.0)
    levels = []
    try:
        for grace in (30.0, 0.0):
            sd.MILVUS_WINDOW.open(grace)
            caplog.clear()
            with caplog.at_level(logging.INFO, logger="scaffold.milvus_utils"):
                assert milvus_utils.get_client() is None
            levels += [(r.levelname, r.getMessage().split(":")[0]) for r in caplog.records
                       if r.name == "scaffold.milvus_utils"]
    finally:
        sd.MILVUS_WINDOW.close()
    assert levels == [("INFO", "milvus_not_ready_yet_at_startup"),
                      ("ERROR", "Failed to get Milvus client")]


def test_the_real_lifespan_waits_then_pulls(monkeypatch, caplog):
    """Through the real app lifespan: Ollama answers on its 3rd attempt, Milvus
    never — one INFO for Ollama, the cloud-tag pull after it, ONE warning for
    Milvus, and the app served /health meanwhile."""
    import httpx
    from fastapi.testclient import TestClient

    from app import model_router
    from app.config import settings
    from app.modules import cloud_role_tags as crt

    tries: list[int] = []

    class _LateOllama:
        async def get(self, url, timeout=None):
            if not url.endswith("/api/tags"):
                raise httpx.ConnectError("", request=httpx.Request("GET", url))
            tries.append(1)
            req = httpx.Request("GET", url)
            if len(tries) < 3:
                raise httpx.ReadTimeout("", request=req)
            return httpx.Response(200, json={"models": [{"name": "a"}, {"name": "b"}]}, request=req)

    pulls: list[int] = []

    async def _pull(*, force=False, tags=None):
        pulls.append(len(tries))
        return {"pulled": [], "failed": {}, "skipped": False}

    def _milvus_down(**kw):
        raise RuntimeError("Failed to get Milvus client: Fail connecting to server on milvus.test:19530")

    monkeypatch.setenv("SCAFFOLD_PREWARM_RERANKER", "false")
    monkeypatch.setattr(settings, "startup_dependency_wait_s", 2)
    monkeypatch.setattr(sd, "RETRY_INTERVAL_S", 0.05)
    monkeypatch.setattr(model_router, "_get_client", lambda: _LateOllama())
    monkeypatch.setattr(crt, "ensure_cloud_role_tags", _pull)
    monkeypatch.setattr(main, "get_milvus_client", _milvus_down)
    with caplog.at_level(logging.INFO, logger="scaffold"):
        with TestClient(main.app) as c:
            assert c.get("/health").status_code in (200, 503)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any(
                    "milvus_connection_failed" in m for m in _msgs(caplog, logging.WARNING)):
                time.sleep(0.05)
    warns = [m for m in _msgs(caplog, logging.WARNING)
             if m.split(":")[0] in ("ollama_connection_failed", "milvus_connection_failed")
             or "ollama unreachable" in m]
    assert len(warns) == 1 and warns[0].startswith("milvus_connection_failed: uri=") \
        and "window_s=2" in warns[0], warns
    ready = [m for m in _msgs(caplog, logging.INFO) if m.startswith("ollama_connected:")]
    assert len(ready) == 1 and "models_available=2" in ready[0], ready
    assert len(pulls) == 1 and pulls[0] >= 3, ("the startup cloud-tag pull ran once, after Ollama answered", pulls)
    assert not sd.MILVUS_WINDOW.is_open() and not sd.OLLAMA_WINDOW.is_open()


async def test_cloud_tag_calls_inside_the_ollama_window_are_info(monkeypatch, caplog):
    """The sibling call sites — the startup pull and the reaper's eager first
    §17.1624 check — log the boot race at INFO while the wait is open, and keep
    their WARNING outside it."""
    import httpx

    from app import model_router
    from app.modules import cloud_role_tags as crt

    class _Down:
        async def get(self, url, timeout=None):
            raise httpx.ReadTimeout("", request=httpx.Request("GET", url))

    monkeypatch.setattr(model_router, "_get_client", lambda: _Down())
    monkeypatch.setattr(crt, "cloud_role_tags", lambda: {"glm-5.3-flash:cloud", "kimi-k3:cloud"})
    monkeypatch.setattr(crt, "_state", {"at": 0.0, "failed": {}, "checked_at": None, "dead": {}})
    seen = []
    try:
        for window in (60.0, 0.0):
            sd.OLLAMA_WINDOW.open(window)
            caplog.clear()
            with caplog.at_level(logging.INFO, logger="scaffold"):
                await crt.ensure_cloud_role_tags(force=True)
                await crt.check_cloud_role_tags(force=True)
            seen += [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "scaffold"]
    finally:
        sd.OLLAMA_WINDOW.close()
    assert seen == [
        ("INFO", "cloud_role_tags: ollama not ready yet at startup: ReadTimeout: <no message>"),
        ("INFO", "cloud_role_tags_check: ollama not ready yet at startup: ReadTimeout: <no message>"),
        ("WARNING", "cloud_role_tags: ollama unreachable: ReadTimeout: <no message>"),
        ("WARNING", "cloud_role_tags_check: ollama unreachable: ReadTimeout: <no message>"),
    ]
