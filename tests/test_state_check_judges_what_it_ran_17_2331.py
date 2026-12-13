"""§17.2331–2333 (review 2026-12-12: assistC-3, assistC-12, assistC-13) — the state check judges the output it got,
runs the probe it judged, and retracts the fact it contradicted."""
from unittest.mock import AsyncMock

import pytest

from app.modules import assist_state_check as sc

pytestmark = pytest.mark.asyncio


def _probe(cid, expect, claim, kind="step", command="systemctl is-active jellyfin"):
    return {"id": cid, "command": command, "expect": expect, "claim": claim, "kind": kind, "node_key": "T1"}


@pytest.mark.parametrize("expect,output", [
    ("active", "inactive"), ("healthy", "Up 3 minutes (unhealthy)"), ("running", "jellyfin is not running"),
    ("reachable", "host unreachable"), ("available", "service unavailable"),
])
async def test_a_negated_expectation_is_never_confirmed(expect, output):
    probes = [_probe("S:T1", expect, "jellyfin service running"),
              _probe("S:T2", "listening", "port open", command="ss -tlnp")]
    out = {v["id"]: v for v in await sc.judge_outputs(probes, f"== S:T1 ==\n{output}\n== S:T2 ==\nnothing\n")}
    assert out["S:T1"]["verdict"] != "confirmed", (expect, output, out["S:T1"])


@pytest.mark.parametrize("expect,output", [
    ("active", "active"), ("healthy", "Up 3 minutes (healthy)"), ("running", "status: running"),
])
async def test_the_real_expectation_still_confirms(expect, output):
    out = await sc.judge_outputs([_probe("S:T1", expect, "jellyfin service running")], f"== S:T1 ==\n{output}\n")
    assert out[0]["verdict"] == "confirmed", out


async def test_an_explicit_failure_wins_over_the_expected_word():
    p = _probe("S:T1", "jellyfin", "file present", command="ls /etc/jellyfin/x")
    out = await sc.judge_outputs([p], "== S:T1 ==\nls: cannot access '/etc/jellyfin/x': No such file or directory\n")
    assert out[0]["verdict"] == "contradicted"


async def test_a_probe_over_the_cap_is_refused_not_cut(monkeypatch):
    from app import model_router
    long_cmd = "pct exec 101 -- sh -c 'cat /etc/hostname; " + "echo x; " * 60 + "true'"
    claims = [{"id": "S:T1", "kind": "step", "node_key": "T1", "text": "a"},
              {"id": "F:1", "kind": "fact", "text": "b"}]

    class _Resp:
        text = ""
        tool_calls = [{"name": "plan_state_probes", "arguments": {"probes": [
            {"id": "S:T1", "command": long_cmd, "expect": ""},
            {"id": "F:1", "command": "ss -tlnp | grep 3001", "expect": "LISTEN"}]}}]
    monkeypatch.setattr(model_router, "tool_call", AsyncMock(return_value=_Resp()))
    import app.utils.tool_call_args as tca
    monkeypatch.setattr(tca, "read_tool_args", lambda resp: resp.tool_calls[0]["arguments"])
    assert len(long_cmd) > 300 and sc.read_only_command(long_cmd)
    probes, refused = await sc.plan_probes(claims, {"profile": "root@pve"})
    assert [p["id"] for p in probes] == ["F:1"] and [r["id"] for r in refused] == ["S:T1"]
    assert all(len(p["command"]) <= 300 and sc.read_only_command(p["command"]) for p in probes)


async def test_a_contradicted_long_fact_is_retracted_by_its_whole_text():
    long_fact = "The backend on container 111 listens on port 3001 and " + "serves the panel API " * 20
    probes = [{**_probe("F:1", "LISTEN", long_fact[:300], kind="fact", command="curl -s http://127.0.0.1:3001/"),
               "claim_full": long_fact},
              _probe("S:T2", "active", "x")]
    out = {v["id"]: v for v in await sc.judge_outputs(probes, "== F:1 ==\nConnection refused\n== S:T2 ==\nactive\n")}
    assert out["F:1"]["verdict"] == "contradicted" and out["F:1"]["claim_full"] == long_fact
    src = __import__("inspect").getsource(sc.resolve_state_check)
    assert 'v.get("claim_full") or v["claim"]' in src
