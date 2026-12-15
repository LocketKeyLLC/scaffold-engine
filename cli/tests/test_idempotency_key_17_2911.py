"""§17.2911 — the CLI sends an Idempotency-Key on `ideate` / `project new` (POST /ideate/start) and on
`assist submit` / `assist skip` (POST /assist/{sid}/submit): one fresh key per command, carried by the SDK onto
every retry of that command's request."""
from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest
from click.testing import CliRunner

from scaffold_cli.client import Client
from scaffold_cli.main import cli


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for v in ("SCAFFOLD_API_URL", "SCAFFOLD_API_KEY", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("scaffold_cli.main._PHASE1_POLL_SECONDS", 0)


def _post_keys(c) -> list:
    return [call.kwargs.get("idempotency_key") for call in c.post.call_args_list]


def test_each_command_sends_its_own_key():
    runner = CliRunner()
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.post.return_value = {"job_id": "abc-123", "status": "refining", "session_id": "s", "node_key": "T2"}
        c.get.return_value = {"id": "abc-123", "status": "awaiting_confirmation"}
        assert runner.invoke(cli, ["ideate", "build", "a", "thing"]).exit_code == 0
        assert runner.invoke(cli, ["assist", "submit", "sess-1", "T2", "--output", "done"]).exit_code == 0
        assert runner.invoke(cli, ["assist", "skip", "sess-1", "T3"]).exit_code == 0
    paths = [call.args[0] for call in c.post.call_args_list]
    assert paths == ["/ideate/start", "/assist/sess-1/submit", "/assist/sess-1/submit"]
    keys = _post_keys(c)
    assert all(keys) and len(set(keys)) == 3


def test_the_cli_client_puts_the_key_on_the_wire_and_reuses_it_on_a_retry(monkeypatch):
    monkeypatch.setattr("scaffold_client.client.time.sleep", lambda s: None)
    seen: list[httpx.Request] = []
    script = [httpx.ConnectError("reset"), httpx.Response(200, json={"job_id": "j"})]

    def handler(request):
        seen.append(request)
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    c = Client("http://engine-under-test", "k")
    c._inner._http = httpx.Client(base_url="http://engine-under-test", transport=httpx.MockTransport(handler))
    assert c.post("/ideate/start", json={"idea": "x"}, idempotency_key="key-2911") == {"job_id": "j"}
    assert [r.headers.get("Idempotency-Key") for r in seen] == ["key-2911", "key-2911"]

    seen.clear()
    script[:] = [httpx.Response(200, json={})]
    c.post("/ideate/confirm", json={"job_id": "j"})            # no key → no header
    assert [r.headers.get("Idempotency-Key") for r in seen] == [None]
