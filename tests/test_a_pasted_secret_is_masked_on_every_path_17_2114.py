"""§17.2114/§17.2115/§17.2117 — a credential never reaches storage or a model prompt on the paths that skipped the funnel.

§17.1064 put redaction at ONE funnel (`ingest_turn`), but `/submit` handed `body.output` raw to the shell-context
capture, the verifier, `submit_step` (assist_steps.evidence, dag_nodes.output_text) and the reconcile; a state-check
probe's output reached the judge LLM unscrubbed (`run_probes`), and a rehearsal refusal quoted the settings GET/PUT
bodies and `file_after` into the redraft prompt.
"""
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from tests.conftest import mock_session, make_mock_db

import pytest

GH_BODY = "16C7e42F292c6912E7710c838347Ae178B4a"
HEX = "0123456789abcdef0123456789abcdef"
PASTE = (f"root@pve:~# cat /etc/app.env\nGITHUB_TOKEN=ghp_{GH_BODY}\nexport SONARR_API_KEY={HEX}\n"
         "root@pve:~# systemctl is-active app\nactive\n")


def _clean(s) -> bool:
    s = str(s)
    return GH_BODY not in s and HEX not in s


@pytest.mark.asyncio
async def test_submit_masks_the_paste_before_every_consumer():
    from app.routers import assist as r
    from app.routers.assist import AssistSubmitInput
    seen: dict[str, str] = {}

    def rec(key, ret=None):
        async def f(*a, **kw):
            seen[key] = str(kw.get("evidence") or kw.get("content") or kw.get("output") or a)
            return ret
        return AsyncMock(side_effect=f)

    with contextlib.ExitStack() as es:
        for name, val in (("assist_decision_deliberation_enabled", False), ("assist_capture_facts_enabled", False),
                          ("assist_block_on_failed_verify", False), ("assist_block_on_incomplete_verify", False),
                          ("assist_verify_on_submit", True), ("assist_redact_secrets_enabled", True),
                          ("assist_commit_reconcile_enabled", False)):   # §17.2950 — a background model call
            es.enter_context(patch.object(r.settings, name, val, create=True))
        es.enter_context(patch.object(r.assist_agent, "ingest_turn", rec("ingest_turn", True)))
        es.enter_context(patch.object(r.assist_agent, "capture_execution_context", rec("capture_execution_context")))
        es.enter_context(patch.object(r.assist_agent, "verify_submit_outcome",
                                      rec("verify_submit_outcome", {"outcome": "succeeded", "reason": "r"})))
        es.enter_context(patch.object(r.assist_agent, "submit_step", rec("submit_step", {"status": "committed"})))
        es.enter_context(patch.object(r.assist_agent, "learn_from_submit", rec("learn_from_submit")))
        es.enter_context(patch.object(r.assist_agent, "get_session",
                                      AsyncMock(return_value={"status": "active", "handoff_policy": "manual"})))
        await r.assist_submit("6f1c2a52-6b1f-4c1e-9a43-0d0f3c1f2b10",
                              AssistSubmitInput(node_key="T1", action="submit", output=PASTE), make_mock_db([]))
    assert {"ingest_turn", "capture_execution_context", "verify_submit_outcome", "submit_step"} <= set(seen), seen
    for k, v in seen.items():
        assert _clean(v), k
    assert "systemctl is-active app" in seen["submit_step"]           # the paste's shape survives


@pytest.mark.asyncio
async def test_submit_step_masks_what_it_stores():
    """The out-of-cursor commit (`_present_and_commit_step`) reaches `submit_step` without the router."""
    from app.modules import assist_agent

    class _Stop(Exception):
        pass
    db = mock_session()
    stored: list[dict] = []

    async def ex(stmt, params=None):
        stored.append(dict(params or {}))
        raise _Stop
    db.execute = AsyncMock(side_effect=ex)
    from app.config import settings
    with patch.object(settings, "assist_redact_secrets_enabled", True, create=True), \
         patch("app.modules.redaction.redact_secrets", wraps=__import__(
             "app.modules.redaction", fromlist=["redact_secrets"]).redact_secrets) as red:
        with pytest.raises(_Stop):
            await assist_agent.submit_step(session_id="s", node_key="T1", evidence=PASTE, db=db)
    assert red.call_args and red.call_args.args[0] == PASTE


@pytest.mark.asyncio
async def test_probe_output_is_scrubbed_for_every_caller(monkeypatch):
    from app.modules import assist_local_runner as lr
    from app.modules import mcp_client as mc
    outs = {"cat /etc/app.env": PASTE, "grep -i apikey /opt/sonarr/config.xml": f"<ApiKey>{HEX}</ApiKey>",
            "uptime": "up 3 days"}

    async def fake_call(spec, tool, args):
        return SimpleNamespace(text=outs[args["command"]], structured=None, is_error=False)
    monkeypatch.setattr(mc, "call_tool", fake_call)
    monkeypatch.setattr(lr, "not_evidence", lambda out, err, *, command: "")
    probes = [{"id": f"P{i}", "command": c} for i, c in enumerate(outs, 1)]
    pasted, executed = await lr.run_probes(SimpleNamespace(name="r"), probes)
    assert _clean(pasted) and all(_clean(e["output"]) for e in executed)
    assert "== P3 ==\nup 3 days" in pasted and "systemctl is-active app" in pasted


def test_a_rehearsal_refusal_quotes_no_key():
    from app.modules import rehearsal
    body = '{"settings": {"apiKey": "' + HEX + '", "password": "hunter2pass", "url": "http://h"}}'
    report = {"roundtrip": {"ok": False, "get_status": 200, "get_body": body, "put_status": 400, "put_body": body,
                            "file_after": f"[main]\napi_key = {HEX}\npassword = hunter2pass\n"},
              "commands": [{"command": "deliver.sh", "exit": 1, "out": f"token=ghp_{GH_BODY} rejected"}],
              "server_log": f"Authorization: Bearer {HEX}"}
    refused = rehearsal.refusal_from(report)
    assert refused and all(_clean(r["why"]) and "hunter2pass" not in r["why"] for r in refused)
    assert "GET answered" in refused[0]["why"]
    accept = {"roundtrip": None, "accept": [{"ok": False, "status": 500, "method": "GET", "url": "http://x/api",
                                             "body": f'{{"apiKey":"{HEX}"}}'}], "commands": []}
    refused2 = rehearsal.refusal_from(accept)
    assert refused2 and all(_clean(r["why"]) for r in refused2)
