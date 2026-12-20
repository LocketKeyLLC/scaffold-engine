"""§17.934 — the guard that stops the suite writing into the operator's engine.

Background: `make test` runs INSIDE the orchestrator container, which exports
SCAFFOLD_API_KEY and resolves scaffold-orchestrator:8000 to itself. Any test
that escaped its mocks authenticated as the MASTER key against the real
database. The `test_scaffold_router_*` lane did exactly that and injected 61
fixture turns into the operator's live assist session.
"""
import os
from unittest.mock import MagicMock, patch

import pytest
import requests

from tests import _live_write_guard
from tests._live_write_guard import (
    LiveEngineWriteBlocked,
    targets_live_engine,
)


# ── which hosts count as "the live engine" ────────────────────────────────


@pytest.mark.parametrize("url", [
    "http://scaffold-orchestrator:8000/assist/abc/message",
    "http://scaffold-orchestrator:8000/work",
    "http://scaffold-orchestrator/anything",          # bare hostname
    "http://localhost:8000/health",
    "http://127.0.0.1:8000/v1/chat/completions",
    "http://0.0.0.0:8000/route",
])
def test_orchestrator_urls_are_blocked(url):
    assert targets_live_engine(url) is True


@pytest.mark.parametrize("url", [
    "http://172.18.0.1:11434/api/generate",   # Ollama on the bridge gateway
    "http://searxng:8888/search",
    "http://milvus-standalone:19530",
    "http://127.0.0.1:9099/pipelines",        # a local stub on another port
    "https://example.com/whatever",
    "",
    "not-a-url",
])
def test_other_hosts_are_untouched(url):
    """The guard must not become a blanket no-network rule — tests legitimately
    talk to stubs and non-orchestrator services on other ports."""
    assert targets_live_engine(url) is False


# ── the tripwire itself ───────────────────────────────────────────────────


def test_request_to_live_engine_raises(_ensure_guard):
    with pytest.raises(LiveEngineWriteBlocked) as exc:
        requests.post("http://scaffold-orchestrator:8000/assist/x/track", json={}, timeout=5)
    msg = str(exc.value)
    # The message has to be actionable on its own — it is what a future
    # engineer sees at 2am when a test they did not write starts failing.
    assert "POST http://scaffold-orchestrator:8000/assist/x/track" in msg
    assert "Fix the TEST, not the guard" in msg
    assert "tests/integration/" in msg
    assert "SCAFFOLD_ALLOW_LIVE_TEST_WRITES" in msg


def test_reads_are_blocked_too(_ensure_guard):
    """A GET is not "safe": it proves the same non-hermeticity that lets a POST
    corrupt a session, and /work is precisely how the router lane found the
    operator's live session."""
    with pytest.raises(LiveEngineWriteBlocked):
        requests.get("http://scaffold-orchestrator:8000/work", timeout=5)


def test_non_orchestrator_calls_still_dispatch(_ensure_guard):
    """The guard must delegate, not swallow. Patch the underlying send so no
    real socket is opened, and assert the call went THROUGH the guard to it."""
    sentinel = MagicMock(name="response")
    with patch.object(_live_write_guard, "_original_request",
                      return_value=sentinel) as orig:
        out = requests.get("http://searxng:8888/search", timeout=5)
    assert out is sentinel
    assert orig.called


def test_install_is_idempotent(_ensure_guard):
    before = requests.Session.request
    _live_write_guard.install()
    _live_write_guard.install()
    assert requests.Session.request is before


def test_api_key_is_stripped_from_the_test_process(_ensure_guard):
    """Belt to the tripwire's braces: even a path that escapes the patch (a raw
    socket, a vendored client) must not be able to authenticate as the
    operator."""
    assert os.environ.get("SCAFFOLD_API_KEY", "") == ""


def test_escape_hatch_disables_install(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_ALLOW_LIVE_TEST_WRITES", "1")
    _live_write_guard.uninstall()
    _live_write_guard.install()
    assert _live_write_guard._installed is False
    assert _live_write_guard.guard_disabled() is True


@pytest.fixture
def _ensure_guard():
    """The conftest autouse fixture already installs it for unguarded tests;
    this makes each case independent of ordering."""
    _live_write_guard.install()
    yield


def test_uninstall_restores_the_api_key():
    """`make test` runs unit and integration tests in ONE process. A unit test
    that stripped SCAFFOLD_API_KEY permanently would break every integration
    test scheduled after it, so the guard must be fully reversible."""
    real = _live_write_guard._saved_api_key
    if not real:
        pytest.skip("no SCAFFOLD_API_KEY in this environment to restore")
    _live_write_guard.install()
    assert os.environ["SCAFFOLD_API_KEY"] == ""
    _live_write_guard.uninstall()
    assert os.environ["SCAFFOLD_API_KEY"] == real
    _live_write_guard.install()  # leave the process guarded


# ── §17.944 — live inference is blocked too ───────────────────────────────


def test_the_inference_endpoint_is_derived_from_settings(_ensure_guard):
    """Hardcoding 172.18.0.1:11434 would silently stop guarding on any other
    deployment — that address is specific to this box, where containers reach
    the host Ollama through the bridge gateway."""
    from app.config import settings
    from app.modules import assist_agent  # noqa: F401 — ensure app is importable

    from tests._live_write_guard import targets_inference

    assert targets_inference(settings.ollama_base_url + "/api/chat") is True
    assert targets_inference(settings.ollama_base_url + "/api/generate") is True
    assert targets_inference("http://example.com:11434/api/chat") is False
    assert targets_inference("http://172.18.0.1:9999/api/chat") is False


async def test_inference_over_httpx_is_blocked(_ensure_guard):
    """The app reaches the orchestrator with `requests` and the model with
    `httpx`; guarding only the first left every §17.943-class call open."""
    import httpx

    from app.config import settings

    async with httpx.AsyncClient() as client:
        with pytest.raises(LiveEngineWriteBlocked) as exc:
            await client.post(settings.ollama_base_url + "/api/chat", json={})
    msg = str(exc.value)
    assert "LIVE INFERENCE" in msg
    assert "grounding_gate_enabled" in msg      # names the §17.943 cause
    assert "tests/integration/" in msg


async def test_a_mock_transport_is_never_intercepted(_ensure_guard):
    """§17.945 — the reason the hook is on the TRANSPORT, not on
    `AsyncClient.send`.

    `httpx.MockTransport` is a real AsyncClient with a stubbed transport — how
    the sim adapter tests stay hermetic without a live sidecar. A `send`-level
    guard intercepted those requests even though they were never going to
    leave the process, failing 11 already-correct tests. Blocking at
    `AsyncHTTPTransport.handle_async_request` (real egress) leaves them alone.
    """
    import httpx

    def _handler(request):
        return httpx.Response(200, json={"stubbed": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as c:
        # a sidecar URL, which the guard blocks on the real transport
        r = await c.get("http://scaffold-ngspice:8001/health")
    assert r.status_code == 200 and r.json() == {"stubbed": True}


async def test_a_real_sidecar_connection_is_blocked(_ensure_guard):
    """The same URL over the REAL transport is refused, by name."""
    import httpx

    async with httpx.AsyncClient() as c:
        with pytest.raises(LiveEngineWriteBlocked) as exc:
            await c.get("http://scaffold-ngspice:8001/health")
    msg = str(exc.value)
    assert "simulation sidecar" in msg
    assert "MockTransport" in msg          # names the hermetic pattern to copy
    assert "tests/integration/" in msg


async def test_non_guarded_hosts_still_dispatch(_ensure_guard):
    """Not a blanket no-network rule: SearXNG, Milvus and anything else stay
    reachable, so this guard never becomes the reason a legitimate test fails."""
    import httpx

    from tests._live_write_guard import (
        targets_inference,
        targets_live_engine,
        targets_sidecar,
    )

    for url in ("http://searxng:8888/search",
                "http://milvus-standalone:19530/",
                "https://example.com/x"):
        assert not targets_inference(url)
        assert not targets_live_engine(url)
        assert not targets_sidecar(url)


async def test_uninstall_restores_the_httpx_transport():
    """`make test` runs unit and integration tests in ONE process, so the
    inference block must lift for the integration lane exactly like the
    orchestrator block does."""
    import httpx

    _live_write_guard.install()
    guarded = httpx.AsyncHTTPTransport.handle_async_request
    _live_write_guard.uninstall()
    assert httpx.AsyncHTTPTransport.handle_async_request is not guarded
    _live_write_guard.install()  # leave the process guarded


# ── §17.946 — search and vector store ─────────────────────────────────────


def test_searxng_endpoint_is_derived_from_settings(_ensure_guard):
    """Hardcoding the port would silently stop guarding — `searxng_url` is
    `searxng:8080` here, and an earlier test in this very arc hardcoded 8888."""
    from app.config import settings

    from tests._live_write_guard import targets_search

    assert targets_search(settings.searxng_url + "/search") is True
    assert targets_search("http://searxng:9999/search") is False
    assert targets_search("http://example.com:8080/search") is False


async def test_live_search_is_blocked(_ensure_guard):
    import httpx

    from app.config import settings

    async with httpx.AsyncClient() as c:
        with pytest.raises(LiveEngineWriteBlocked) as exc:
            await c.get(settings.searxng_url + "/search?q=x")
    msg = str(exc.value)
    assert "SearXNG" in msg
    assert "not reproducible" in msg          # says WHY, not just "no"
    assert "tests/integration/" in msg


def test_a_real_milvus_client_is_blocked(_ensure_guard):
    """Milvus is gRPC, not httpx — the transport hook is blind to it, so
    adding `milvus-standalone` to a host list would have been false
    assurance."""
    import pymilvus

    with pytest.raises(LiveEngineWriteBlocked) as exc:
        pymilvus.MilvusClient(uri="http://milvus-standalone:19530")
    msg = str(exc.value)
    assert "MilvusClient" in msg
    assert "gRPC, not httpx" in msg
    # §17.947 — it must say what the reader will actually see now: a
    # live-retrieval test FAILS as unreachable rather than skipping as empty.
    assert "UNREACHABLE" in msg
    assert "no longer conflates" in msg


def test_uninstall_restores_pymilvus():
    """The integration lane genuinely needs a populated Milvus — verified by
    tests/test_retrieval_golden.py, which passes its 7 parametrizations
    against live Milvus under the exemption."""
    import pymilvus

    _live_write_guard.install()
    guarded = pymilvus.MilvusClient.__init__
    _live_write_guard.uninstall()
    assert pymilvus.MilvusClient.__init__ is not guarded
    _live_write_guard.install()  # leave the process guarded


# ── §17.2085 — the integration lane keeps an ENGINE-ONLY guard ────────────
#
# `integration`-marked tests reach live services on purpose, so the conftest
# lifts the full guard for them — and with it, until §17.2085, the block on the
# operator's orchestrator. tests/test_integration.py::test_job_submission
# POSTed /ideas to http://localhost:8000: ConnectError in every throwaway lane,
# a real production job inside the orchestrator container. These drive
# `guard_for_test`, the function the conftest fixture calls.

_LIVE_ENGINE_URLS = [
    "http://localhost:8000/ideas",
    "http://127.0.0.1:8000/jobs/x/cancel",
    "http://scaffold-orchestrator:8000/work",
    "http://0.0.0.0:8000/health",
]
#: Nothing listens on port 1: a request that gets PAST the guard fails to
#: connect, which proves it was dispatched without leaving the box.
_CLOSED_LOOPBACK = "http://127.0.0.1:1/health"


@pytest.fixture
def _integration_guard():
    _live_write_guard.guard_for_test(integration=True)
    yield
    _live_write_guard.guard_for_test(integration=False)  # leave the process unit-guarded


def _send(kind: str, url: str):
    import asyncio

    import httpx

    if kind == "requests":
        return requests.post(url, json={}, timeout=2)
    if kind == "httpx-sync":
        with httpx.Client(timeout=2) as c:
            return c.post(url, json={})

    async def _go():
        async with httpx.AsyncClient(timeout=2) as c:
            return await c.post(url, json={})
    return asyncio.run(_go())


@pytest.mark.parametrize("kind", ["requests", "httpx-sync", "httpx-async"])
def test_an_integration_test_cannot_reach_the_live_engine(kind, _integration_guard):
    assert _live_write_guard.engine_guard_installed()
    assert not _live_write_guard._installed          # the full guard IS lifted
    blocked, dispatched = [], []
    for url in _LIVE_ENGINE_URLS + [_CLOSED_LOOPBACK]:
        try:
            _send(kind, url)
        except LiveEngineWriteBlocked as exc:
            assert "§17.2085" in str(exc) and url in str(exc)
            blocked.append(url)
        except Exception:  # noqa: BLE001 — a real connect failure: it went through
            dispatched.append(url)
    # every live-engine URL refused, by name; the other loopback port dispatched
    assert blocked == _LIVE_ENGINE_URLS
    assert dispatched == [_CLOSED_LOOPBACK]


async def test_an_integration_test_keeps_its_live_services(_integration_guard):
    """Engine-only: inference and search stay open to the integration lane
    (they are what it exists to reach) — only the orchestrator is refused. The
    real transport is stubbed, so nothing leaves the box."""
    import httpx

    from app.config import settings

    reached = []

    async def _stub(self, request, *a, **kw):
        reached.append(str(request.url))
        return httpx.Response(200, request=request)

    urls = [settings.ollama_base_url + "/api/chat", settings.searxng_url + "/search",
            "http://localhost:8000/ideas"]
    with patch.object(_live_write_guard, "_eg_original_async_transport", _stub):
        async with httpx.AsyncClient() as c:
            for url in urls:
                try:
                    await c.post(url, json={})
                except LiveEngineWriteBlocked:
                    pass
    assert reached == urls[:2]


async def test_an_in_process_engine_at_a_live_looking_url_is_not_blocked(_integration_guard):
    """`client` / `engine_client` use ASGITransport — never real egress — so the
    guard must not care what base_url they carry."""
    import httpx

    async def _app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app),
                                 base_url="http://localhost:8000") as c:
        r = await c.post("/ideas", json={})
    assert r.status_code == 200


def test_the_two_guards_never_stack():
    """Each guard restores the originals it saved, so switching unit and
    integration in any order must end on the real transports."""
    import httpx

    _live_write_guard.uninstall()
    _live_write_guard.uninstall_engine_guard()
    real = (requests.Session.request, httpx.AsyncHTTPTransport.handle_async_request,
            httpx.HTTPTransport.handle_request)
    try:
        for integration in (False, True, True, False, True):
            _live_write_guard.guard_for_test(integration=integration)
            assert _live_write_guard.engine_guard_installed() is integration
            assert _live_write_guard._installed is (not integration)
        _live_write_guard.uninstall()
        _live_write_guard.uninstall_engine_guard()
        assert (requests.Session.request, httpx.AsyncHTTPTransport.handle_async_request,
                httpx.HTTPTransport.handle_request) == real
    finally:
        _live_write_guard.guard_for_test(integration=False)


def test_the_escape_hatch_lifts_the_engine_guard_too(monkeypatch):
    monkeypatch.setenv("SCAFFOLD_ALLOW_LIVE_TEST_WRITES", "1")
    _live_write_guard.uninstall_engine_guard()
    _live_write_guard.guard_for_test(integration=True)
    assert _live_write_guard.engine_guard_installed() is False
