"""§17.934 — stop the test suite writing into the operator's LIVE engine.

`make test` runs INSIDE the orchestrator container. That container exports
`SCAFFOLD_API_KEY`, and `scaffold-orchestrator:8000` resolves to itself — so a
test that reaches the network authenticates as the MASTER key against the real
database. `pipelines/scaffold_router.py` needs no valve to get there:
`_auth_headers()` falls back to `os.getenv("SCAFFOLD_API_KEY", "")` and
`orchestrator_url` already defaults to `http://scaffold-orchestrator:8000`.

What that cost, twice, on the operator's box: the `test_scaffold_router_*` lane
drove real turns through the live pipeline, and §17.770 sticky-continuity bound
them to the sole active assist session. Its fixtures — *"I want to build a
markdown linter"*, *"anything"*, *"assist with the completion and
implementation of the homelab"* — landed as DURABLE `assist_turns` on the
operator's in-flight steps (61 rows across 2026-08-31 → 09-05, removed by
hand). It was already known that this lane FAILS when a live session exists;
that it also WRITES was not.

That matters more after §17.928: the transcript window is now the NEWEST turns,
so injected fixtures are precisely what the model reads as current context.
This is `feedback_never_verify_with_synthetic_input` arriving by a back door —
nobody typed the synthetic input, the test lane typed it.

The guard is deliberately NOISY rather than silent. Returning a canned 401
would leave a non-hermetic test half-working and hide the dependency; raising
names the offending URL and the test that made the call, so the fix is obvious.

§17.944 — the guard also blocks LIVE INFERENCE.

§17.943 was a unit test calling Ollama: `grounding_gate_enabled` defaults True,
so a synthesis-override test ran `score_faithfulness` for real, and when the
model happened to score low the gate prepended a banner to the value the test
asserted on. It failed one run in five for weeks.

A sweep instrumented every outbound httpx call across the lane. Fifteen tests
in six files were reaching `POST /api/chat` or `/api/generate`; twenty-one more
made Ollama GET probes. But blocking Ollama and re-running the FULL lane gave
**5,241 passed / 1 skipped / 0 failed** — byte-identical to the unblocked
baseline. Not one unit test's assertions actually depend on live model output;
they mock the call and assert the mocked return, while an unmocked side-path
quietly talks to the model anyway.

So inference is dead weight in this lane: it costs seconds per test, makes the
suite fail when Ollama is down, and — the §17.943 case — occasionally lets a
real model response reach an assertion. Blocking it is free, and it converts
that whole class from "flakes five runs later" into "fails here, by name".

Exemptions:
  * `tests/integration/` legitimately drives live services — the conftest hook
    skips anything marked `integration`, except that the LIVE ORCHESTRATOR
    stays blocked for them too (`install_engine_guard`, §17.2085).
  * `SCAFFOLD_ALLOW_LIVE_TEST_WRITES=1` disables the guard wholesale, for
    deliberately driving the live engine from a throwaway box.
"""
from __future__ import annotations

import contextlib
import os
from urllib.parse import urlparse

#: Hosts that ARE the operator's live engine. A request to any of these from a
#: unit test is a bug regardless of method — a GET reveals the same
#: non-hermeticity that lets a POST corrupt a session.
_LIVE_HOSTS = {
    "scaffold-orchestrator",
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "::1",
}
_LIVE_PORTS = {8000, None}

_ENV_ESCAPE = "SCAFFOLD_ALLOW_LIVE_TEST_WRITES"


def _inference_netloc() -> tuple[str, int | None]:
    """§17.944 — (host, port) of the configured model endpoint.

    Read from settings rather than hardcoded: `ollama_base_url` is
    deployment-specific (172.18.0.1:11434 on this box, because containers reach
    the host Ollama through the bridge gateway) and a guard pinned to one
    address would silently stop guarding anywhere else.
    """
    try:
        from app.config import settings

        parsed = urlparse(str(settings.ollama_base_url))
        return (parsed.hostname or "").lower(), parsed.port
    except Exception:  # noqa: BLE001 — never break collection over a guard
        return "", None


def targets_inference(url: str) -> bool:
    """True when `url` points at the configured model endpoint."""
    host, port = _inference_netloc()
    if not host:
        return False
    try:
        parsed = urlparse(url if "//" in str(url) else f"//{url}")
    except Exception:  # noqa: BLE001
        return False
    return (parsed.hostname or "").lower() == host and parsed.port == port


class LiveEngineWriteBlocked(RuntimeError):
    """A unit test tried to reach the operator's live orchestrator."""


#: §17.1108 (Phase 1 ledger L-2) — the DB half of the guard. The HTTP hooks
#: below stop a test reaching the live ENGINE; nothing stopped a test's real
#: session reaching the live DATABASE. `make test` used to run inside the
#: orchestrator container with the production DATABASE_URL: unit tests wrote
#: 3,042 fake-model `llm_call_logs` rows and 59 false CRITICAL
#: `migration.failed` alerts, and the integration lane's "List three sorting
#: algorithms" jobs, into the operator's data in 14 days. A test database is
#: any database whose name ends in this suffix; conftest refuses anything else.
TEST_DB_SUFFIX = "_test"


def database_name(url: str) -> str:
    """The database name in a SQLAlchemy/libpq URL ('' when there is none)."""
    path = urlparse(url).path or ""
    return path.rsplit("/", 1)[-1].split("?", 1)[0]


def explain_non_test_database() -> str | None:
    """Why the suite must not start, or None when it may.

    Only an EXPLICIT ``DATABASE_URL`` is judged: the host-side static lanes
    (ci-tier-0, the cloud ci-smoke job) set none and never open a session. The
    same ``SCAFFOLD_ALLOW_LIVE_TEST_WRITES=1`` that disables the network guard
    disables this one — deliberately, loudly, from a throwaway box.
    """
    url = os.environ.get("DATABASE_URL", "")
    if not url or guard_disabled():
        return None
    name = database_name(url)
    if name.endswith(TEST_DB_SUFFIX):
        return None
    return (
        f"REFUSING TO RUN: DATABASE_URL points at database {name!r}, which is not a "
        f"test database (name must end in {TEST_DB_SUFFIX!r}). `make test` provisions "
        f"and uses scaffold_engine_test (§17.1108); the integration lane is "
        f"`make test-integration-lane` (a throwaway container on the test DB, §17.2062), or "
        f"`make test-integration` to drive the live engine. Set SCAFFOLD_ALLOW_LIVE_TEST_WRITES=1 only to drive "
        f"the live engine deliberately from a throwaway box."
    )


def guard_disabled() -> bool:
    return os.getenv(_ENV_ESCAPE, "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# §17.2180d — a test lane never points at the LIVE Milvus unless it says so.
# ---------------------------------------------------------------------------
# 2026-12-04 23:06:42Z: a unit test imported scripts/create_toon_v2.py, whose module body (on main) dropped and
# recreated `toon_v2`. The lane ran with the live .env, so `milvus_uri` was the live engine's Milvus, and the
# corpus (5,245 rows) was dropped -- restored from binlogs, minus the 99 deduped rows. The §17.2082 write guard
# did not stop it: it was installed by an autouse FIXTURE, i.e. after collection, and collection is when a test
# module's imports run. Two structural answers, both here:
#   1. a lane whose MILVUS_URI resolves to the live engine's Milvus refuses to start (like the non-test DB guard)
#      unless it opts in with SCAFFOLD_ALLOW_LIVE_MILVUS=1 -- the integration lanes, which read it on purpose;
#   2. the write guard is installed when conftest is imported, before any test module is collected.

#: the opt-in for lanes that READ the live Milvus on purpose (writes stay blocked by the corpus guard)
_MILVUS_ESCAPE = "SCAFFOLD_ALLOW_LIVE_MILVUS"
#: the engine's own Milvus service name (compose) and its loopback-published port
LIVE_MILVUS_HOST = "milvus-standalone"
LIVE_MILVUS_PORT = 19530
#: what `app.config.Settings.milvus_uri` defaults to when MILVUS_URI is unset
DEFAULT_MILVUS_URI = "http://milvus-standalone:19530"


def live_milvus_allowed() -> bool:
    return os.getenv(_MILVUS_ESCAPE, "").strip().lower() in ("1", "true", "yes", "on")


def _answers(host: str, port: int, timeout: float = 0.3) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def targets_live_milvus(uri: str, *, probe=_answers, resolves=None) -> bool:
    """Is ``uri`` the live engine's Milvus? The service name always is (wherever it resolves, it is the engine's);
    a loopback ``:19530`` is when something answers there (the live Milvus publishes 127.0.0.1:19530 on the
    host; a CI container's own loopback has nothing on it)."""
    try:
        p = urlparse(uri if "://" in uri else f"http://{uri}")
        host, port = (p.hostname or "").lower(), p.port or LIVE_MILVUS_PORT
    except ValueError:
        return False
    if host == LIVE_MILVUS_HOST:
        if resolves is None:
            import socket
            try:
                socket.getaddrinfo(host, port)
                return True
            except OSError:
                return False          # the name does not resolve here (a cloud runner): nothing to reach
        return bool(resolves)
    if host in ("127.0.0.1", "localhost", "::1") and port == LIVE_MILVUS_PORT:
        return probe(host, port)
    return False


# §17.2188 — Redis. `app.modules.run_broker` mirrors every frame to settings.redis_url (default: the live
# scaffold-redis), and the chat map, embedding/fetch/LLM/RAG caches all live there too. On 2026-12-05 the live
# Redis held `runframes:job-1`…`job-13` and `runframes:disconnect-test-job` from the run-broker tests. Nothing in
# any lane needs the live Redis (every Redis user is fail-soft), so instead of refusing, the suite is POINTED at
# a dead address before `app` is imported. A lane that really wants it sets SCAFFOLD_ALLOW_LIVE_REDIS=1.
_REDIS_ESCAPE = "SCAFFOLD_ALLOW_LIVE_REDIS"
LIVE_REDIS_HOST = "scaffold-redis"
LIVE_REDIS_PORT = 6379
#: what `app.config.Settings.redis_url` defaults to when REDIS_URL is unset
DEFAULT_REDIS_URL = "redis://scaffold-redis:6379/0"
DEAD_REDIS_URL = "redis://127.0.0.1:9/0"


def targets_live_redis(url: str, *, probe=_answers) -> bool:
    """Is ``url`` the live engine's Redis? The service name always is; a loopback ``:6379`` is when something
    answers there. Unlike Milvus no DNS check: the name is the engine's wherever it resolves."""
    try:
        p = urlparse(url if "://" in url else f"redis://{url}")
        host, port = (p.hostname or "").lower(), p.port or LIVE_REDIS_PORT
    except ValueError:
        return False
    if host == LIVE_REDIS_HOST:
        return True
    if host in ("127.0.0.1", "localhost", "::1") and port == LIVE_REDIS_PORT:
        return probe(host, port)
    return False


def pin_dead_redis(environ=None, *, probe=_answers) -> str | None:
    """Point REDIS_URL at a dead address when it (or the default it falls back to) is the live Redis.
    Returns what was replaced, or None when nothing was. Must run before `app` is imported."""
    env = os.environ if environ is None else environ
    if env.get(_REDIS_ESCAPE, "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    url = env.get("REDIS_URL", "").strip() or DEFAULT_REDIS_URL
    if not targets_live_redis(url, probe=probe):
        return None
    env["REDIS_URL"] = DEAD_REDIS_URL
    return url


#: §17.2834 — settings whose live value makes a test reach the OUTSIDE world: the alert webhook (the LAN ntfy
#: that buzzes the operator's phone), the alert file sink (the live log volume), and the Ollama Cloud web-search
#: key. Blanked before `app` is imported, the way REDIS_URL is re-pointed; the egress allow-list in install()
#: is the second layer for whatever this list does not name.
_ALERT_ESCAPE = "SCAFFOLD_ALLOW_LIVE_ALERTS"
#: name -> the value that turns it off. OTEL_ENABLED: the live .env exports spans to scaffold-phoenix; a lane's
#: background span exporter posted 61 batches there during one full unit run (caught by the allow-list).
QUIET_SINK_ENV = {"ALERT_WEBHOOK_URL": "", "ALERT_FILE_PATH": "", "OTEL_ENABLED": "false"}
#: Blanked in the unit lanes only: an integration lane that reads live services (SCAFFOLD_ALLOW_LIVE_MILVUS=1)
#: may search the web on purpose.
UNIT_ONLY_BLANK_ENV = ("OLLAMA_WEB_SEARCH_KEY",)


def pin_quiet_sinks(environ=None) -> list[str]:
    """Turn off the alert sinks and OTel export (every lane) and the cloud web-search key (unit lanes). Returns
    the names that held a live value. Must run before `app` is imported (Settings reads the environment once)."""
    env = os.environ if environ is None else environ
    quiet: dict[str, str] = {}
    if env.get(_ALERT_ESCAPE, "").strip().lower() not in ("1", "true", "yes", "on"):
        quiet.update(QUIET_SINK_ENV)
    if env.get(_MILVUS_ESCAPE, "").strip().lower() not in ("1", "true", "yes", "on"):
        quiet.update(dict.fromkeys(UNIT_ONLY_BLANK_ENV, ""))
    replaced = [n for n, off in quiet.items() if env.get(n, "").strip() and env.get(n, "").strip() != off]
    env.update(quiet)
    return replaced


def explain_live_milvus(*, probe=_answers, resolves=None) -> str | None:
    """Why the suite must not start against this Milvus, or None when it may."""
    if live_milvus_allowed():
        return None
    uri = os.environ.get("MILVUS_URI", "").strip() or DEFAULT_MILVUS_URI
    if not targets_live_milvus(uri, probe=probe, resolves=resolves):
        return None
    return (
        f"REFUSING TO RUN: MILVUS_URI resolves to the LIVE engine's Milvus ({uri}) (§17.2180d). On 2026-12-04 a "
        "test-module import dropped the live toon_v2 this way. The unit lanes run with MILVUS_URI set to a dead "
        "address (make test / wtest.sh do this). A lane that READS the live corpus on purpose (the integration "
        f"lanes) sets {_MILVUS_ESCAPE}=1; writes stay blocked by the corpus guard."
    )


def targets_live_engine(url: str) -> bool:
    """True when `url` points at the live orchestrator.

    Port-aware so a test hitting, say, Ollama on 172.18.0.1:11434 or a local
    stub on 127.0.0.1:9099 is not swept up — only the orchestrator's own
    surface is off-limits.
    """
    try:
        parsed = urlparse(url if "//" in str(url) else f"//{url}")
    except Exception:  # noqa: BLE001 — an unparseable URL is not our business
        return False
    host = (parsed.hostname or "").lower()
    if host not in _LIVE_HOSTS:
        return False
    port = parsed.port
    # A bare orchestrator hostname with no port still means the engine.
    if host == "scaffold-orchestrator":
        return True
    return port in _LIVE_PORTS


#: §17.945 — the simulation sidecars. Nothing in the unit lane legitimately
#: reaches them: the adapter tests stub `httpx.MockTransport` and the health
#: tests hand in MagicMock clients. Listed so that if a unit test ever DOES
#: open a real connection to one, it says so by name.
_SIDECAR_HOSTS = {
    "scaffold-ngspice", "ngspice",
    "scaffold-verilator", "verilator",
    "scaffold-symbiyosys", "symbiyosys",
    "scaffold-coderunner", "coderunner",
}


def _searxng_netloc() -> tuple[str, int | None]:
    """§17.946 — (host, port) of the configured SearXNG, from settings.

    Same reasoning as the inference endpoint: `searxng_url` is deployment
    specific (`http://searxng:8080` here) and a hardcoded guess would silently
    stop guarding. Worth stating because I hardcoded the wrong port into a test
    assertion earlier in this very arc.
    """
    try:
        from app.config import settings

        parsed = urlparse(str(settings.searxng_url))
        return (parsed.hostname or "").lower(), parsed.port
    except Exception:  # noqa: BLE001
        return "", None


def targets_search(url: str) -> bool:
    """True when `url` points at the configured SearXNG."""
    host, port = _searxng_netloc()
    if not host:
        return False
    try:
        parsed = urlparse(url if "//" in str(url) else f"//{url}")
    except Exception:  # noqa: BLE001
        return False
    return (parsed.hostname or "").lower() == host and parsed.port == port


def _explain_milvus() -> str:
    return (
        "\n\n§17.946 BLOCKED: a unit test constructed a real MilvusClient.\n\n"
        "Milvus speaks gRPC, not httpx, so it needs its own block.\n\n"
        "§17.947 — if you are seeing this from a live-retrieval test, it will "
        "now FAIL with 'Milvus is UNREACHABLE' rather than skip: "
        "`skip_if_milvus_empty` no longer conflates a blocked service with an "
        "empty collection, which is how 7 golden-retrieval parametrizations "
        "once hid in the unit lane.\n\n"
        "Fix the TEST: mock `app.main.get_milvus_client` / the collection "
        "helper. If it genuinely needs a populated Milvus it belongs in the "
        "integration lane — mark it `pytest.mark.integration`, the way "
        "tests/test_retrieval_golden.py now is.\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


def _explain_search(method: str, url: str) -> str:
    return (
        f"\n\n§17.946 BLOCKED: a unit test opened a real connection to "
        f"SearXNG.\n    {method} {url}\n\n"
        "No unit test needs live web search — the whole lane passes without "
        "it (measured: zero SearXNG traffic across 5,247 tests). Results from "
        "a real search engine are not reproducible, so a test that depends on "
        "them is a flake waiting for the index to change.\n\n"
        "Fix the TEST: patch the helper the code under test calls "
        "(`_searxng_search`) or mock `get_searxng_client`, as "
        "tests/test_research_searxng_engines.py already does. If it genuinely "
        "needs live search it belongs in tests/integration/ (marked "
        "`integration`, which is exempt).\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


def targets_sidecar(url: str) -> bool:
    try:
        parsed = urlparse(url if "//" in str(url) else f"//{url}")
    except Exception:  # noqa: BLE001
        return False
    return (parsed.hostname or "").lower() in _SIDECAR_HOSTS


def _explain_sidecar(method: str, url: str) -> str:
    return (
        f"\n\n§17.945 BLOCKED: a unit test opened a real connection to a "
        f"simulation sidecar.\n    {method} {url}\n\n"
        "No unit test needs one. The adapter tests stub `httpx.MockTransport` "
        "(a real AsyncClient with a fake transport, which this guard "
        "deliberately does NOT intercept) and the health tests hand in "
        "MagicMock clients — both stay hermetic without a live sidecar.\n\n"
        "Fix the TEST: stub the transport or mock the client getter, the way "
        "tests/test_sim_ngspice_adapter.py and tests/test_health_cleanup.py "
        "already do. If it genuinely needs a running sidecar it belongs in "
        "tests/integration/ (marked `integration`, which is exempt).\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


def _explain_inference(method: str, url: str) -> str:
    return (
        f"\n\n§17.944 BLOCKED: a unit test tried to call LIVE INFERENCE.\n"
        f"    {method} {url}\n\n"
        "No unit test's assertions depend on real model output — the whole lane "
        "passes with this blocked (5,241 passed, measured). A live call here is "
        "dead weight at best, and at worst it is §17.943: a real response "
        "reaching an assertion and failing one run in five.\n\n"
        "Fix the TEST: mock the model call. Patch the specific function the code "
        "under test calls (`model_router.generate` / `.chat` / `.tool_call`, or "
        "the helper that wraps it), or pin the valve that gates it — "
        "`grounding_gate_enabled` is the one that caused §17.943.\n"
        "If it genuinely needs a model it belongs in tests/integration/ "
        "(marked `integration`, which is exempt).\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


def _explain(method: str, url: str) -> str:
    return (
        f"\n\n§17.934 BLOCKED: a test tried to call the LIVE orchestrator.\n"
        f"    {method} {url}\n\n"
        "This process runs inside the orchestrator container, so that request "
        "would authenticate with the operator's master SCAFFOLD_API_KEY and "
        "write to the real database — this is how the scaffold_router lane "
        "injected 61 fixture turns into a live assist session.\n\n"
        "Fix the TEST, not the guard: mock the HTTP call (`patch.object(pipe, "
        "'_call_...')` or patch `requests.post`) so the unit stays hermetic.\n"
        "If this test genuinely needs live services it belongs in "
        "tests/integration/ (marked `integration`, which is exempt).\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


# ---------------------------------------------------------------------------
# §17.2834 — the unit lane's egress is an ALLOW-list, not a deny-list.
# ---------------------------------------------------------------------------
# The hooks above name the hosts a unit test must not reach (the engine, the
# model, SearXNG, the sim sidecars). Everything else passed — and on 2026-12-12
# the operator's phone held 14 'test.kind | hello' pushes: the lanes run with
# the live .env, ALERT_WEBHOOK_URL points at the LAN ntfy, and
# test_observability_alerts::TestEmit calls the real alerts.emit(). A deny-list
# stops guarding the day a new egress appears (a webhook, a cloud provider, a
# new sync client); an allow-list fails closed. A unit test may open a real
# connection only to loopback (its own stub servers, the dead :9 ports the
# lanes pin Milvus/Redis to), to names that can never resolve (RFC 6761
# .invalid / .test / .localhost), or to hosts a lane names in
# SCAFFOLD_TEST_EGRESS_ALLOW (comma-separated). In-process transports
# (httpx.MockTransport / ASGITransport, `responses`, `requests_mock`) are other
# code paths and pass untouched. Attempts are RECORDED as well as raised:
# alerts.emit() and most other egress is fail-soft, so the raise alone would
# vanish into a WARNING — the conftest fails the test that made one.
_EGRESS_ALLOW_ENV = "SCAFFOLD_TEST_EGRESS_ALLOW"
_LOOPBACK_HOSTS = {"localhost", "::1", "0.0.0.0"}
_NEVER_RESOLVES = (".invalid", ".test", ".localhost")
#: Every blocked egress attempt in this process: {"method", "url", "test"}.
_egress_attempts: list[dict] = []


class LiveEgressBlocked(ConnectionError):
    """A unit test opened a real connection to a host off the egress allow-list.

    A ConnectionError, not the RuntimeError the engine guard raises: production code reads a RuntimeError from
    its client getters as 'shared client not initialized' and retries on a one-shot client (alerts._post_webhook
    does), so a RuntimeError here would send the same request twice. 'Could not connect' is what a fail-soft
    caller already handles."""


def egress_allowed(url: str, environ=None) -> bool:
    """May a unit test open a real connection to ``url``?"""
    env = os.environ if environ is None else environ
    try:
        parsed = urlparse(url if "//" in str(url) else f"//{url}")
        host = (parsed.hostname or "").lower().rstrip(".")
    except Exception:  # noqa: BLE001 — an unparseable URL goes nowhere real
        return True
    if not host:
        return True
    if host in _LOOPBACK_HOSTS or host.startswith("127."):
        return True
    if host.endswith(_NEVER_RESOLVES) or host in {h.lstrip(".") for h in _NEVER_RESOLVES}:
        return True
    extra = {h.strip().lower() for h in env.get(_EGRESS_ALLOW_ENV, "").split(",") if h.strip()}
    return host in extra


def take_egress_attempts() -> list[dict]:
    """The blocked egress attempts since the last call (and forget them)."""
    out = list(_egress_attempts)
    _egress_attempts.clear()
    return out


def _explain_egress(method: str, url: str) -> str:
    return (
        f"\n\n§17.2834 BLOCKED: a unit test opened a real connection off the egress allow-list.\n"
        f"    {method} {url}\n\n"
        "The unit lanes run with the live .env, so an unmocked client reaches whatever it names: "
        "on 2026-12-12 the alert tests pushed 'test.kind | hello' to the operator's phone through "
        "the LAN ntfy. Allowed: loopback, .invalid/.test/.localhost names, and hosts listed in "
        f"{_EGRESS_ALLOW_ENV}.\n\n"
        "Fix the TEST: stub the transport (httpx.MockTransport), patch the client getter, or pin "
        "the setting that turns the egress off. If it genuinely needs the network it belongs in "
        "tests/integration/ (marked `integration`, which is exempt).\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


def _check_unit_egress(method: str, url: str) -> None:
    """Raise for a real connection a unit test may not open (named reasons first)."""
    if targets_inference(url):
        raise LiveEngineWriteBlocked(_explain_inference(method, url))
    if targets_live_engine(url):
        raise LiveEngineWriteBlocked(_explain(method, url))
    if targets_sidecar(url):
        raise LiveEngineWriteBlocked(_explain_sidecar(method, url))
    if targets_search(url):
        raise LiveEngineWriteBlocked(_explain_search(method, url))
    if not egress_allowed(url):
        test = os.environ.get("PYTEST_CURRENT_TEST") or f"<pid {os.getpid()}, no current test>"
        _egress_attempts.append({"method": method, "url": url, "test": test})
        raise LiveEgressBlocked(_explain_egress(method, url))


_installed = False
_original_request = None
#: §17.944/§17.945 — the app talks to the orchestrator with `requests` and to
#: the model with `httpx`, so the guard needs both.
#:
#: §17.945 — the httpx hook is on the TRANSPORT, not on `AsyncClient.send`.
#: `send` sits ABOVE the transport, so a test using `httpx.MockTransport` — a
#: real AsyncClient with a stubbed transport, which is exactly how the sim
#: adapter tests stay hermetic — was intercepted even though its request was
#: never going to leave the process. Blocking at `send` failed 11 already-
#: correct tests. `AsyncHTTPTransport.handle_async_request` is real network
#: egress; MockTransport is a different class and passes through untouched.
_original_httpx_transport = None
#: §17.946 — Milvus does NOT go over httpx. `pymilvus` speaks gRPC, so the
#: transport hook above is blind to it and adding `milvus-standalone` to a
#: host list would have been false assurance. Blocking it means intercepting
#: client construction instead.
_original_milvus_init = None
#: §17.2834 — the sync httpx transport and the requests adapter (real egress too).
_original_httpx_sync_transport = None
_original_requests_send = None
#: The real key, stashed on first install so `uninstall()` can hand it back.
#: `make test` runs unit and integration tests in ONE process, so a unit test
#: that strips the key permanently would break every integration test that
#: happens to run after it — the guard must be fully reversible, not just
#: patch-reversible.
_saved_api_key: str | None = None


def install() -> None:
    """Patch `requests.Session.request` — the chokepoint every `requests` entry
    point funnels through, module-level `requests.post` included (it builds a
    Session internally). Idempotent.

    Also clears `SCAFFOLD_API_KEY` from the test process so that even a code
    path that escapes the patch (a socket call, a vendored client) cannot
    authenticate as the operator.
    """
    global _installed, _original_request, _original_httpx_transport
    global _original_milvus_init, _saved_api_key
    global _original_httpx_sync_transport, _original_requests_send
    if _engine_guard_installed:
        uninstall_engine_guard()  # §17.2085 — never stack on the engine-only guard
    if _installed or guard_disabled():
        return

    # Belt: without the master key an escaped request can only 401, never write.
    if _saved_api_key is None:
        _saved_api_key = os.environ.get("SCAFFOLD_API_KEY", "")
    os.environ["SCAFFOLD_API_KEY"] = ""

    try:
        import requests
    except ImportError:  # pragma: no cover — requests is a hard dep here
        return

    _original_request = requests.Session.request

    def _guarded(self, method, url, *args, **kwargs):
        if targets_live_engine(str(url)):
            raise LiveEngineWriteBlocked(_explain(str(method).upper(), str(url)))
        return _original_request(self, method, url, *args, **kwargs)

    requests.Session.request = _guarded

    # §17.944 — inference goes out over httpx, not requests.
    try:
        import httpx
    except ImportError:  # pragma: no cover — httpx is a hard dep here
        _installed = True
        return

    _original_httpx_transport = httpx.AsyncHTTPTransport.handle_async_request
    _original_httpx_sync_transport = httpx.HTTPTransport.handle_request

    async def _guarded_transport(self, request, *a, **kw):
        _check_unit_egress(str(request.method).upper(), str(request.url))
        return await _original_httpx_transport(self, request, *a, **kw)

    def _guarded_sync_transport(self, request, *a, **kw):
        _check_unit_egress(str(request.method).upper(), str(request.url))
        return _original_httpx_sync_transport(self, request, *a, **kw)

    httpx.AsyncHTTPTransport.handle_async_request = _guarded_transport
    httpx.HTTPTransport.handle_request = _guarded_sync_transport

    # §17.2834 — `requests` egress: the adapter's send is the real socket path (`responses` patches this
    # same attribute for its mocked block and restores ours after; `requests_mock` mounts its own adapter).
    import requests.adapters

    _original_requests_send = requests.adapters.HTTPAdapter.send

    def _guarded_requests_send(self, request, *a, **kw):
        _check_unit_egress(str(request.method).upper(), str(request.url))
        return _original_requests_send(self, request, *a, **kw)

    requests.adapters.HTTPAdapter.send = _guarded_requests_send

    # §17.946 — Milvus over gRPC.
    try:
        import pymilvus
    except ImportError:  # pragma: no cover
        _installed = True
        return

    _original_milvus_init = pymilvus.MilvusClient.__init__

    def _guarded_milvus(self, *a, **kw):
        raise LiveEngineWriteBlocked(_explain_milvus())

    pymilvus.MilvusClient.__init__ = _guarded_milvus
    _installed = True


def uninstall() -> None:
    """Restore the real `requests.Session.request` (used by the conftest hook to
    exempt `integration`-marked tests)."""
    global _installed
    if _saved_api_key is not None:
        os.environ["SCAFFOLD_API_KEY"] = _saved_api_key
    if not _installed or _original_request is None:
        return
    import requests

    requests.Session.request = _original_request
    if _original_httpx_transport is not None:
        import httpx

        httpx.AsyncHTTPTransport.handle_async_request = _original_httpx_transport
    if _original_httpx_sync_transport is not None:
        import httpx

        httpx.HTTPTransport.handle_request = _original_httpx_sync_transport
    if _original_requests_send is not None:
        import requests.adapters

        requests.adapters.HTTPAdapter.send = _original_requests_send
    if _original_milvus_init is not None:
        import pymilvus

        pymilvus.MilvusClient.__init__ = _original_milvus_init
    _installed = False


# ---------------------------------------------------------------------------
# §17.2085 — the integration lane never asks the LIVE engine either.
# ---------------------------------------------------------------------------
# `uninstall()` lifts the whole network guard for `integration`-marked tests:
# they reach Ollama, SearXNG and (read-only) Milvus on purpose. That also lifted
# the one block no test needs: the operator's orchestrator. Every integration
# test asks an engine on ITS OWN database — in process (`client` /
# `engine_client`, `httpx.ASGITransport`) or a subprocess it starts on its own
# port (8001-8003) — because this process is pinned to the *_test database
# (§17.1108) and the running engine reads production (§17.2053).
# tests/test_integration.py::test_job_submission did not: it POSTed /ideas to
# http://localhost:8000. In the throwaway lane nothing listens there and it
# failed every run (ConnectError); inside the orchestrator container it created
# a real job in the production database. So the integration lane keeps an
# ENGINE-ONLY guard: `targets_live_engine` (the suite's one definition, shared
# with the §17.2053 static gate) over `requests`, sync and async httpx.
# ASGITransport/MockTransport are other classes and pass through.
_engine_guard_installed = False
_eg_original_request = None
_eg_original_async_transport = None
_eg_original_sync_transport = None


def _explain_integration(method: str, url: str) -> str:
    return (
        f"\n\n§17.2085 BLOCKED: an integration test tried to call the LIVE orchestrator.\n"
        f"    {method} {url}\n\n"
        "This process is pinned to the *_test database (§17.1108); the running "
        "orchestrator reads PRODUCTION. Run from a throwaway lane, nothing listens "
        "there and the test fails on ConnectError; run inside the orchestrator "
        "container, it writes the operator's real data.\n\n"
        "Ask an engine on this process's database instead: the in-process `client` / "
        "`engine_client` fixture (httpx.ASGITransport(app=app)), or an engine "
        "subprocess the test starts on its own port (tests/integration/"
        "test_runner_loop_live.py).\n"
        f"To bypass deliberately on a throwaway box: {_ENV_ESCAPE}=1\n"
    )


def install_engine_guard() -> None:
    """Block requests to the live orchestrator only (the integration lane's
    guard). Idempotent; a no-op under SCAFFOLD_ALLOW_LIVE_TEST_WRITES=1. Never
    stacked on the full guard: that one is lifted first, so each restores the
    originals it saved."""
    global _engine_guard_installed, _eg_original_request
    global _eg_original_async_transport, _eg_original_sync_transport
    if _installed:
        uninstall()
    if _engine_guard_installed or guard_disabled():
        return
    import httpx
    import requests

    _eg_original_request = requests.Session.request
    _eg_original_async_transport = httpx.AsyncHTTPTransport.handle_async_request
    _eg_original_sync_transport = httpx.HTTPTransport.handle_request

    def _guarded(self, method, url, *args, **kwargs):
        if targets_live_engine(str(url)):
            raise LiveEngineWriteBlocked(_explain_integration(str(method).upper(), str(url)))
        return _eg_original_request(self, method, url, *args, **kwargs)

    async def _guarded_async(self, request, *a, **kw):
        if targets_live_engine(str(request.url)):
            raise LiveEngineWriteBlocked(
                _explain_integration(str(request.method).upper(), str(request.url)))
        return await _eg_original_async_transport(self, request, *a, **kw)

    def _guarded_sync(self, request, *a, **kw):
        if targets_live_engine(str(request.url)):
            raise LiveEngineWriteBlocked(
                _explain_integration(str(request.method).upper(), str(request.url)))
        return _eg_original_sync_transport(self, request, *a, **kw)

    requests.Session.request = _guarded
    httpx.AsyncHTTPTransport.handle_async_request = _guarded_async
    httpx.HTTPTransport.handle_request = _guarded_sync
    _engine_guard_installed = True


def uninstall_engine_guard() -> None:
    global _engine_guard_installed
    if not _engine_guard_installed:
        return
    import httpx
    import requests

    requests.Session.request = _eg_original_request
    httpx.AsyncHTTPTransport.handle_async_request = _eg_original_async_transport
    httpx.HTTPTransport.handle_request = _eg_original_sync_transport
    _engine_guard_installed = False


def engine_guard_installed() -> bool:
    return _engine_guard_installed


def guard_for_test(*, integration: bool) -> None:
    """The guard a test runs under (tests/conftest.py calls this per test): the
    full network guard for a unit test; for an `integration`-marked one, the
    key restored and live services open — except the live orchestrator."""
    if integration:
        uninstall()
        install_engine_guard()
    else:
        install()


# ---------------------------------------------------------------------------
# §17.2082 — the integration lane never writes the LIVE corpus.
# ---------------------------------------------------------------------------
# The engine guard above blocks MilvusClient CONSTRUCTION, but only for unit
# tests: the conftest hook uninstalls it for `integration`-marked tests, which
# drive live services on purpose. The integration lane runs on the TEST
# database with the live `.env`, so `milvus_uri` is the live `toon_v2` — and
# reads there are legitimate (schema parity, retrieval eval, the §17.2074
# real-schema filter check), but WRITES are not: test_assist_flow.py completed
# assist sessions, assist finalize called `flywheel.maybe_ingest_exemplar`
# (ingest ON by default since §17.2058), and every run left "Exemplar — job
# <id8> (assist_completed)" rows built from test fixtures in the corpus the
# operator's retrieval reads (4 on 2026-11-28 22:08Z; 10 more removed earlier
# that day). Their jobs exist in no database — the test teardown deleted them.
#
# So every lane keeps a SECOND guard: each MilvusClient method that is not on a
# READ allow-list raises `LiveCorpusWriteBlocked`. An allow-list, not a
# deny-list: pymilvus 3.0 exposes ~140 public methods (insert, upsert, delete,
# flush, flush_all, compact, truncate_collection, rename_collection,
# restore_snapshot, drop_*/create_*/alter_*/update_* …) and adds more each
# release; a deny-list silently stops guarding the day one appears, an
# allow-list fails closed. Attempts are also RECORDED, because the production
# write paths are fail-soft (`ingest_entries` swallows a failed upsert,
# `withdraw_exemplar` and the sweeps log and return None) — the raise alone
# would vanish into a WARNING; the conftest fails the test that made it.
#
# The lane's own engines (uvicorn subprocesses of test_runner_loop_live /
# test_auto_mode_live / test_detached_run_live) are separate interpreters the
# class patch cannot reach: `corpus_guard_subprocess_env()` puts
# tests/_corpus_guard_site on PYTHONPATH, whose `sitecustomize` installs this
# same guard at interpreter start, and turns exemplar ingest + the orphan sweep
# off by env.

#: Escape hatch for deliberately writing a corpus from a test (a throwaway
#: Milvus). Separate from SCAFFOLD_ALLOW_LIVE_TEST_WRITES on purpose: driving
#: the live ENGINE deliberately is not a licence to write the shared corpus.
_CORPUS_ESCAPE = "SCAFFOLD_ALLOW_LIVE_CORPUS_WRITES"
#: Set in a subprocess's environment to make `sitecustomize` install the guard.
CORPUS_GUARD_ENV = "SCAFFOLD_CORPUS_WRITE_GUARD"
CORPUS_GUARD_SITE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_corpus_guard_site")

#: Methods that only READ (or only build client-side objects). Everything else
#: public on the client is a write as far as this guard is concerned.
#: `load_collection` / `load_partitions` change no data — they ask the server
#: to keep an already-built collection in memory, and `milvus_utils.get_client`
#: calls `load_collection` on every cold load, so every read path needs it.
MILVUS_READ_METHODS = frozenset({
    "close",
    "query", "query_iterator", "search", "search_iterator", "hybrid_search", "get",
    "run_analyzer",
    "load_collection", "load_partitions",
    "use_database", "using_database",
    # client-side builders (classmethods; no server call)
    "create_schema", "create_field_schema", "create_struct_field_schema", "prepare_index_params",
})
MILVUS_READ_PREFIXES = ("describe_", "get_", "has_", "list_")


class LiveCorpusWriteBlocked(LiveEngineWriteBlocked):
    """A test (or an engine the integration lane started) tried to write Milvus."""


def corpus_guard_disabled() -> bool:
    return os.getenv(_CORPUS_ESCAPE, "").strip().lower() in ("1", "true", "yes", "on")


def is_milvus_read(name: str) -> bool:
    return name in MILVUS_READ_METHODS or name.startswith(MILVUS_READ_PREFIXES)


def _milvus_client_classes() -> list[type]:
    try:
        import pymilvus
    except ImportError:  # pragma: no cover — pymilvus is a hard dep here
        return []
    # §17.2180d — and the ORM: `Collection(...).drop()/insert()`, `Partition` writes. The engine uses only the
    # client, but a script or a test can reach Milvus either way, and the guard must not depend on which.
    return [c for c in (getattr(pymilvus, "MilvusClient", None),
                        getattr(pymilvus, "AsyncMilvusClient", None),
                        getattr(pymilvus, "Collection", None),
                        getattr(pymilvus, "Partition", None)) if isinstance(c, type)]


#: §17.2180d — module-level functions in `pymilvus.utility` that only read or convert timestamps
_UTILITY_READ_PREFIXES = ("wait_for_", "loading_progress", "index_building_progress", "mkts_", "hybridts_",
                          "unixtime_", "connections")


def milvus_utility_writes() -> list[str]:
    """Every public function in `pymilvus.utility` that may write: `drop_collection`, `rename_collection`,
    `do_bulk_insert` (the bulk import), `create_*`/`drop_*` aliases, users, resource groups … (allow-list)."""
    try:
        from pymilvus import utility
    except ImportError:  # pragma: no cover
        return []
    import inspect

    return sorted(n for n, f in vars(utility).items()
                  if not n.startswith("_") and inspect.isfunction(f) and f.__module__ == utility.__name__
                  and not is_milvus_read(n) and not n.startswith(_UTILITY_READ_PREFIXES))


def milvus_write_methods(cls: type) -> list[str]:
    """Every public callable on ``cls`` that is not on the read allow-list."""
    import inspect

    names = []
    for name in dir(cls):
        if name.startswith("_") or is_milvus_read(name):
            continue
        attr = inspect.getattr_static(cls, name)
        if isinstance(attr, (staticmethod, classmethod)) or callable(attr):
            names.append(name)
    return sorted(names)


_corpus_installed = False
#: (class, name) -> the attribute that was in cls.__dict__ (or _ABSENT).
_corpus_originals: dict[tuple[type, str], object] = {}
_ABSENT = object()
#: Every blocked attempt in this process: {"method", "collection", "test"}.
_corpus_attempts: list[dict] = []


def take_corpus_write_attempts() -> list[dict]:
    """The blocked attempts since the last call (and forget them)."""
    out = list(_corpus_attempts)
    _corpus_attempts.clear()
    return out


def _collection_of(args: tuple, kwargs: dict) -> str:
    name = kwargs.get("collection_name")
    if name is None:
        name = next((a for a in args if isinstance(a, str)), None)
    return str(name) if name is not None else "?"


def _explain_corpus(method: str, collection: str, test: str) -> str:
    return (
        f"\n\n§17.2082 BLOCKED: MilvusClient.{method}() on collection {collection!r}.\n"
        f"    test: {test}\n\n"
        "The integration lane runs on the TEST database but the LIVE Milvus "
        "(`milvus_uri` from the live .env): a write here lands test fixtures in the "
        "operator's corpus, where ordinary retrieval returns them — §17.2082 found "
        "'Exemplar — job <id8> (assist_completed)' rows from test_assist_flow there.\n\n"
        "Reads (query/search/get/describe_*/list_*/has_*/get_*) pass. Fix the TEST: "
        "hand the code under test a fake client (`monkeypatch.setattr(rag_pipeline, "
        "'_get_client', lambda: fake)`, as the §17.2074/§17.2076 tests do), or stub the "
        "writer (`flywheel.maybe_ingest_exemplar`, `rag_pipeline.ingest_entries`). "
        "Exemplar ingest is already OFF in this lane (tests/integration/conftest.py).\n"
        f"To write a THROWAWAY corpus deliberately: {_CORPUS_ESCAPE}=1\n"
    )


def _blocked_method(method: str, original: object):
    import functools

    is_static = isinstance(original, (staticmethod, classmethod))

    def _blocked(*args, **kwargs):
        test = os.environ.get("PYTEST_CURRENT_TEST") or f"<pid {os.getpid()}, no current test>"
        collection = _collection_of(args if is_static else args[1:], kwargs)
        _corpus_attempts.append({"method": method, "collection": collection, "test": test})
        raise LiveCorpusWriteBlocked(_explain_corpus(method, collection, test))

    target = original.__func__ if is_static else original
    with contextlib.suppress(AttributeError, TypeError):   # a target with no copyable metadata: the name is enough
        _blocked = functools.wraps(target)(_blocked)  # type: ignore[arg-type]
    _blocked.__corpus_guard__ = True  # type: ignore[attr-defined]
    return staticmethod(_blocked) if is_static else _blocked


def install_corpus_guard() -> None:
    """Block every non-read MilvusClient/AsyncMilvusClient method. Idempotent."""
    global _corpus_installed
    if _corpus_installed or corpus_guard_disabled():
        return
    import inspect

    for cls in _milvus_client_classes():
        for name in milvus_write_methods(cls):
            original = inspect.getattr_static(cls, name)
            _corpus_originals[(cls, name)] = cls.__dict__.get(name, _ABSENT)
            setattr(cls, name, _blocked_method(name, original))
    # §17.2180d — `pymilvus.utility.drop_collection(...)` / `do_bulk_insert(...)`: module functions, not methods
    try:
        from pymilvus import utility as _utility
    except ImportError:  # pragma: no cover
        _utility = None
    if _utility is not None:
        for name in milvus_utility_writes():
            original = getattr(_utility, name)
            _corpus_originals[(_utility, name)] = original      # type: ignore[index]
            setattr(_utility, name, _blocked_method(f"utility.{name}", staticmethod(original)).__func__)
    _corpus_installed = True


def uninstall_corpus_guard() -> None:
    global _corpus_installed
    for (cls, name), original in list(_corpus_originals.items()):
        if original is _ABSENT:
            try:
                delattr(cls, name)
            except AttributeError:
                pass
        else:
            setattr(cls, name, original)
    _corpus_originals.clear()
    _corpus_installed = False


def corpus_guard_installed() -> bool:
    return _corpus_installed


def corpus_guard_subprocess_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    """The variables that make a child interpreter (an engine or helper the
    integration lane starts) unable to write the corpus: the guard, via
    sitecustomize, and exemplar ingest + the orphan sweep off by setting."""
    environ = os.environ if environ is None else environ
    parts = [p for p in environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    if CORPUS_GUARD_SITE_DIR not in parts:
        parts.insert(0, CORPUS_GUARD_SITE_DIR)
    return {
        CORPUS_GUARD_ENV: "1",
        "PYTHONPATH": os.pathsep.join(parts),
        "EXEMPLAR_INGEST_ENABLED": "false",
        "EXEMPLAR_ORPHAN_SWEEP_ENABLED": "false",
    }
