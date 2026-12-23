"""§17.2313 — the engine says whether its runner ANSWERS, keeps the runner's reason, and alerts when it stops.

Live 2026-12-12: the host runner answered every request ``401 {"error":"bad token"}`` for a week (the engine's
copy of its token was overwritten 12-05) while the console said "Connected", every failure read "Server returned
an error response", and nothing told the operator.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import mcp_client, runner_reach
from app.modules.mcp_registry import McpServerSpec


@pytest.fixture(autouse=True)
def _clean():
    runner_reach._cache.clear(); runner_reach._inflight.clear()
    runner_reach._bad_since.clear(); runner_reach._last_sent.clear(); mcp_client._refusals.clear()
    yield
    runner_reach._cache.clear(); runner_reach._inflight.clear()
    runner_reach._bad_since.clear(); runner_reach._last_sent.clear(); mcp_client._refusals.clear()


async def _refusing_server(status: int, body: dict):
    """A real HTTP server that answers every request with ``status`` and ``body`` (the helper's token guard)."""
    payload = json.dumps(body).encode()

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            n = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":", 1)[1])
            if n:
                await reader.readexactly(n)
            writer.write(b"HTTP/1.1 %d Refused\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                         b"Connection: close\r\n\r\n" % (status, len(payload)) + payload)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):    # the client hung up first
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def _spec(port: int, token: str = "wrong") -> McpServerSpec:
    return McpServerSpec(name="pve-runner", transport="streamable_http", endpoint=f"http://127.0.0.1:{port}/mcp/",
                         headers={"X-Runner-Token": token}, enabled=True)


# ── fix 2: the runner's own words survive the SDK ───────────────────────────

async def test_a_rejected_token_is_named_through_the_real_client():
    server, port = await _refusing_server(401, {"error": "bad token"})
    try:
        with pytest.raises(mcp_client.McpRefused) as ei:
            await mcp_client.call_tool(_spec(port), "run_readonly", {"command": "pct list"})
    finally:
        server.close(); await server.wait_closed()
        mcp_client.close_sessions("pve-runner")
    err = ei.value
    assert err.status == 401 and err.reason == "bad token" and err.token_rejected
    assert "refused the engine's token (HTTP 401: bad token)" in str(err)
    assert "Server returned an error response" not in str(err)


async def test_list_tools_names_it_too_and_a_5xx_is_not_called_a_token():
    server, port = await _refusing_server(502, {"detail": "upstream down"})
    try:
        with pytest.raises(mcp_client.McpRefused) as ei:
            await mcp_client.list_tools(_spec(port), use_cache=False)
    finally:
        server.close(); await server.wait_closed()
        mcp_client.close_sessions("pve-runner")
    assert ei.value.status == 502 and not ei.value.token_rejected
    assert "refused the request (HTTP 502: upstream down)" in str(ei.value)


def test_explain_leaves_an_unrelated_failure_alone():
    spec = NS(name="pve-runner")
    exc = RuntimeError("boom")
    err = mcp_client.explain(spec, exc, " tool 'x'")
    assert type(err) is mcp_client.McpError and "RuntimeError: boom" in str(err)
    # a stale refusal (older than the window) does not explain a new failure
    mcp_client._refusals["pve-runner"] = (401, "bad token", -1e9)
    assert not isinstance(mcp_client.explain(spec, exc, ""), mcp_client.McpRefused)


async def test_a_2xx_answer_clears_the_recorded_refusal():
    hook = mcp_client._refusal_hook("r")
    class R:
        def __init__(self, code, body=b""):
            self.status_code, self.content = code, body
        async def aread(self):
            return self.content
    await hook(R(401, b'{"error":"bad token"}'))
    assert mcp_client._refusals["r"][:2] == (401, "bad token")
    await hook(R(404, b"x"))                       # the SDK's own session signal: not recorded over it
    assert mcp_client._refusals["r"][0] == 401
    await hook(R(200))
    assert "r" not in mcp_client._refusals


def test_the_activity_log_says_what_the_runner_answered():
    from app.modules import runner_activity
    with patch.object(runner_activity, "record") as rec:
        runner_activity.note_failure(NS(name="pve-runner"), "run_readonly", {"command": "pct list"},
                                     mcp_client.McpRefused("x", status=401, reason="bad token"), None)
    why = rec.call_args.kwargs["why"]
    assert "refused the engine's token" in why and "did not come back" not in why


# ── fix 1: "connected" is earned ────────────────────────────────────────────

def test_summary_is_connected_only_on_an_answer():
    assert runner_reach.summary({"state": "ok", "checked_at": "t"}, registered=True, paused=False)["ok"] is True
    bad = runner_reach.summary({"state": "token_rejected", "detail": "d"}, registered=True, paused=False)
    assert bad["ok"] is False and bad["label"] == "Token rejected"
    assert runner_reach.summary(None, registered=True, paused=False)["state"] == "checking"
    assert runner_reach.summary(None, registered=True, paused=True)["state"] == "paused"
    assert runner_reach.summary(None, registered=False, paused=False)["state"] == "unregistered"


def test_probe_classes_map_to_states():
    assert runner_reach.state_of("ok") == "ok"
    # §17.2767 — an older helper answers but is NOT ok; the diagnosis must survive a page reload
    assert runner_reach.state_of("stale_helper") == "stale_helper"
    assert runner_reach.state_of("not_runner") == "not_runner"
    assert runner_reach.state_of("token") == "token_rejected"
    assert {runner_reach.state_of(c) for c in ("port_closed", "port_filtered", "host_down")} == {"unreachable"}
    assert runner_reach.state_of("unknown") == "error" and runner_reach.state_of(None) == "error"


async def test_the_real_probe_classes_a_401_runner_as_token_rejected():
    server, port = await _refusing_server(401, {"error": "bad token"})
    try:
        rec = await runner_reach.check(_spec(port))
    finally:
        server.close(); await server.wait_closed()
        mcp_client.close_sessions("pve-runner")
    assert rec["state"] == "token_rejected", rec


async def test_current_caches_by_token_and_shares_one_check():
    calls = []
    async def fake(spec):
        calls.append(spec.headers["X-Runner-Token"])
        await asyncio.sleep(0.01)
        return {"class": "ok", "detail": ""}
    with patch("app.modules.engine_setup.diagnose_runner_path", side_effect=fake):
        a = _spec(1, "t1")
        r1, r2 = await asyncio.gather(runner_reach.current(a, max_age=60), runner_reach.current(a, max_age=60))
        assert r1["state"] == r2["state"] == "ok" and calls == ["t1"]
        await runner_reach.current(a, max_age=60)
        assert calls == ["t1"]                     # fresh: not asked again
        await runner_reach.current(_spec(1, "t2"), max_age=60)
        assert calls == ["t1", "t2"]               # a new token is a new question


async def test_a_slow_check_returns_the_last_answer_instead_of_hanging():
    async def slow(spec):
        await asyncio.sleep(0.5)
        return {"class": "host_down", "detail": ""}
    spec = _spec(1)
    runner_reach.record(spec, "token", "old")
    runner_reach._cache[runner_reach.fingerprint(spec)]["at"] -= 10_000          # stale
    with patch.object(runner_reach, "WAIT_S", 0.05), \
         patch("app.modules.engine_setup.diagnose_runner_path", side_effect=slow):
        rec = await runner_reach.current(spec, max_age=60)
        assert rec["state"] == "token_rejected"                               # the previous answer, at once
        await asyncio.sleep(0.6)
    assert runner_reach._cache[runner_reach.fingerprint(spec)]["state"] == "unreachable"


# ── fix 3: one push when it stops, one when it answers again ────────────────

@pytest.mark.parametrize("state,last,bad_for,want", [
    ("token_rejected", None, 0, runner_reach.DOWN),            # not transient: at once
    ("token_rejected", runner_reach.RECOVERED, 0, runner_reach.DOWN),
    ("token_rejected", runner_reach.DOWN, 9999, None),         # once per episode
    ("unreachable", None, 60, None),                           # a scheduled reboot is not an alert
    ("unreachable", None, 900, runner_reach.DOWN),
    ("ok", runner_reach.DOWN, 0, runner_reach.RECOVERED),
    ("ok", None, 0, None),
    ("ok", runner_reach.RECOVERED, 0, None),
])
def test_decide(state, last, bad_for, want):
    assert runner_reach.decide(state, last, bad_for, 900) == want


async def test_tick_pushes_once_then_recovers():
    spec = _spec(1)
    emitted = []
    async def emit(**kw):
        emitted.append(kw)
        return {"emitted": True}
    answers = iter([{"class": "token", "detail": "rejected"}] * 2 + [{"class": "ok", "detail": ""}] * 2)
    async def diag(_):
        return next(answers)
    session = mock_session()
    session.__aenter__.return_value = session
    session.execute.side_effect = RuntimeError("no alert store")                # falls back to memory
    with patch("app.database.async_session", return_value=session), \
         patch("app.modules.assist_local_runner.runner_spec", AsyncMock(return_value=spec)), \
         patch("app.modules.engine_setup.diagnose_runner_path", side_effect=diag), \
         patch("app.observability.alerts.emit", side_effect=emit):
        for _ in range(4):
            await runner_reach.tick()
    assert [e["kind"] for e in emitted] == [runner_reach.DOWN, runner_reach.RECOVERED]
    down = emitted[0]
    assert down["severity"] == "critical" and "token" in down["message"]
    assert down["payload"]["href"] == "#/settings/machines" and down["payload"]["runner"] == "pve-runner"


async def test_tick_skips_a_paused_or_missing_runner():
    session = mock_session()
    session.__aenter__.return_value = session
    with patch("app.database.async_session", return_value=session), \
         patch("app.modules.assist_local_runner.runner_spec", AsyncMock(return_value=None)):
        assert (await runner_reach.tick()) == {"skipped": "no runner in use"}


# ── §17.2767 (review-1212 clients3-25): only "ok" is ok ─────────────────────

def test_every_mapped_state_but_ok_is_not_ok_and_has_a_label():
    for cls, st in runner_reach.STATES.items():
        out = runner_reach.summary({"state": st, "class": cls, "detail": "d"}, registered=True, paused=False)
        assert out["ok"] is (st == "ok"), (cls, st)
        assert st in runner_reach.LABELS, f"state {st!r} has no label"
        assert out["class"] == cls


def test_a_stale_helper_reload_keeps_the_diagnosis():
    spec = _spec(1)
    runner_reach.record(spec, "stale_helper", "the helper running there is version 21 and the engine ships 23")
    rec = runner_reach._cache[runner_reach.fingerprint(spec)]
    out = runner_reach.summary(rec, registered=True, paused=False)
    assert out["state"] == "stale_helper" and out["ok"] is False and out["label"] == "Older helper"
    assert "version 21" in out["detail"]


@pytest.mark.parametrize("state,last,want", [
    ("stale_helper", runner_reach.DOWN, runner_reach.RECOVERED),   # it answers again
    ("stale_helper", None, None),                                   # answering: no down alert
    ("not_runner", runner_reach.RECOVERED, None),                   # grace first, like unreachable
])
def test_decide_for_the_answering_and_wrong_service_states(state, last, want):
    assert runner_reach.decide(state, last, 0, 900) == want
