"""§17.3032 / §17.3034 — ``scaffold audit`` reads GET /audit (filters, paging) and ``scaffold usage`` GET /me/usage."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from scaffold_cli.client import CLIError
from scaffold_cli.main import cli

EV = [
    {"id": 9, "at": "2026-12-16T10:00:00+00:00", "action": "http:POST /jobs/{job_id}/cancel", "outcome": "refused",
     "status_code": 404, "actor": "bob", "role": "user", "key_id": 4, "target_type": "job",
     "target_id": "1234abcd-0000-4000-8000-000000000000", "source_ip": "10.1.2.3", "detail": {}},
    {"id": 8, "at": "2026-12-16T09:00:00+00:00", "action": "sso.login", "outcome": "ok", "actor": "sso:abc",
     "role": "user", "session_ref": "0123456789abcdef", "detail": {}},
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for v in ("SCAFFOLD_API_URL", "SCAFFOLD_API_KEY", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(v, raising=False)


def test_audit_passes_the_filters_and_renders_each_event():
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.get.return_value = {"events": EV, "next_cursor": "cur-1"}
        res = CliRunner().invoke(cli, ["audit", "--actor", "bob", "--action", "http:POST /jobs", "--outcome",
                                       "refused", "--limit", "2"])
    assert res.exit_code == 0, res.output
    assert c.get.call_args.args == ("/audit",)
    assert c.get.call_args.kwargs["params"] == {"actor": "bob", "action": "http:POST /jobs", "outcome": "refused",
                                               "limit": 2}
    assert "refused 404" in res.output and "bob (user, key#4)" in res.output and "job=1234abcd" in res.output
    assert "sso:abc (user, sso:01234567)" in res.output
    assert "--cursor 'cur-1'" in res.output


def test_audit_all_follows_the_cursor_to_the_end_and_json_is_machine_readable():
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.get.side_effect = [{"events": EV[:1], "next_cursor": "cur-1"}, {"events": EV[1:], "next_cursor": None}]
        res = CliRunner().invoke(cli, ["audit", "--all", "--json"])
    assert res.exit_code == 0, res.output
    assert [call.kwargs["params"].get("cursor") for call in c.get.call_args_list] == [None, "cur-1"]
    assert [e["id"] for e in json.loads(res.output)["events"]] == [9, 8]


def test_audit_refused_for_a_user_key_exits_1_with_the_engines_reason():
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.get.side_effect = CLIError("403 Admin privileges required for this operation")
        res = CliRunner().invoke(cli, ["audit"])
    assert res.exit_code == 1 and "Admin privileges" in res.output


def test_usage_shows_each_limit_with_its_reset():
    body = {"identity": "alice", "role": "user", "exempt": False, "limits": {
        "jobs_per_day": {"used": 3, "limit": 10, "unlimited": False, "unit": "jobs", "period": "day",
                         "resets_at": "2026-12-17T00:00:00+00:00"},
        "llm_usd_per_month": {"used": 1.5, "limit": 0, "unlimited": True, "unit": "USD", "period": "month",
                              "resets_at": "2027-01-01T00:00:00+00:00"}}}
    with patch("scaffold_cli.main.Client") as ClientCls:
        ClientCls.return_value.__enter__.return_value.get.return_value = body
        res = CliRunner().invoke(cli, ["usage"])
    assert res.exit_code == 0, res.output
    assert "alice (user)" in res.output
    assert "jobs_per_day" in res.output and "3 / 10" in res.output.replace("  ", " ").replace("  ", " ")
    assert "$1.50 / no limit" in res.output.replace("  ", " ").replace("  ", " ")
    assert "resets 2026-12-17T00:00Z" in res.output
