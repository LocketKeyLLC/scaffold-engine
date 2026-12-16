"""§17.3050 — ``scaffold template …`` drives the workflow-template API: save, list, show, run (with parameters and an
optional approval), version (from a job or an edited DAG file), diff, runs, share."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from scaffold_cli.main import cli

TID = "0b7c4e2a-6f1d-4c3e-9a8b-5d2e1f0a9c87"
JOB = "5e1f9a3c-2b7d-4e8f-a1c6-9d0b3e7f2a54"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for v in ("SCAFFOLD_API_URL", "SCAFFOLD_API_KEY", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(v, raising=False)


def _client(ClientCls):
    return ClientCls.return_value.__enter__.return_value


def test_save_posts_the_job_and_names_the_new_template():
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = _client(ClientCls)
        c.post.return_value = {"template_id": TID, "version": 1}
        res = CliRunner().invoke(cli, ["template", "save", JOB, "--name", "Jellyfin", "--shared"])
    assert res.exit_code == 0, res.output
    assert c.post.call_args.args == ("/templates",)
    assert c.post.call_args.kwargs["json"] == {"job_id": JOB, "name": "Jellyfin", "description": "", "shared": True}
    assert f"Saved template {TID} (version 1)" in res.output


def test_run_binds_each_param_and_approve_starts_the_chain():
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = _client(ClientCls)
        c.post.side_effect = [
            {"job_id": JOB, "version": 2, "node_count": 4, "params": {"JELLYFIN_IP": "10.73.9.40"},
             "missing_secrets": ["MEDIA_PASSWORD"]},
            {"chain": "running", "phase": "research"},
        ]
        res = CliRunner().invoke(cli, ["template", "run", TID, "-p", "JELLYFIN_IP=10.73.9.40", "-p",
                                       "MEDIA_VAULT_VMID=215", "--version", "2", "--approve", "--execute"])
    assert res.exit_code == 0, res.output
    first, second = c.post.call_args_list
    assert first.args == (f"/templates/{TID}/instantiate",)
    assert first.kwargs["json"] == {"params": {"JELLYFIN_IP": "10.73.9.40", "MEDIA_VAULT_VMID": "215"}, "version": 2}
    assert second.args == (f"/jobs/{JOB}/approve",) and second.kwargs["json"] == {"execute": True, "assist": False}
    assert "Store these secrets before it runs: MEDIA_PASSWORD" in res.output and "Approved" in res.output


def test_run_refuses_a_param_without_a_value_shape():
    with patch("scaffold_cli.main.Client") as ClientCls:
        res = CliRunner().invoke(cli, ["template", "run", TID, "-p", "JELLYFIN_IP"])
    assert res.exit_code == 2 and "NAME=VALUE" in res.output
    assert not _client(ClientCls).post.called


def test_version_from_an_edited_dag_file_sends_its_parts(tmp_path):
    f = tmp_path / "edited.json"
    f.write_text(json.dumps({"version": {"nodes": [{"node_key": "T1", "title": "x"}], "parameters": [],
                                         "provenance": {"ignored": True}}}))
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = _client(ClientCls)
        c.post.return_value = {"template_id": TID, "version": 3}
        res = CliRunner().invoke(cli, ["template", "version", TID, "--file", str(f), "--base", "2", "--note", "n"])
    assert res.exit_code == 0, res.output
    assert c.post.call_args.kwargs["json"] == {"note": "n", "nodes": [{"node_key": "T1", "title": "x"}],
                                               "parameters": [], "base_version": 2}
    assert "Added version 3" in res.output
    both = CliRunner().invoke(cli, ["template", "version", TID, "--job", JOB, "--file", str(f)])
    assert both.exit_code == 2


def test_diff_and_runs_render_what_the_engine_answers():
    diff = {"nodes_added": ["T6"], "nodes_removed": ["T3"], "parameters_added": ["LIBRARY_PATH"],
            "parameters_removed": [], "parameters_changed": [], "edges_added": [["T2", "T6"]],
            "edges_removed": [["T2", "T3"]], "brief_diff": "",
            "nodes_changed": [{"node_key": "T5", "fields": ["prompt_template"],
                               "text_diffs": {"prompt_template": "+Also check the mount."}}]}
    hist = {"versions": [{"version": 1, "runs": 3, "success_rate": 2 / 3, "mean_duration_s": 900.0,
                          "cost_usd": 0.75}],
            "runs": [{"job_id": JOB, "version": 1, "status": "completed", "duration_s": 600.0, "cost_usd": 0.25}]}
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = _client(ClientCls)
        c.get.side_effect = [diff, hist]
        d = CliRunner().invoke(cli, ["template", "diff", TID, "1", "2"])
        r = CliRunner().invoke(cli, ["template", "runs", TID])
    assert d.exit_code == 0 and r.exit_code == 0, d.output + r.output
    assert c.get.call_args_list[0].kwargs["params"] == {"from": 1, "to": 2}
    assert "steps added: T6" in d.output and "- T2 → T3" in d.output and "+Also check the mount." in d.output
    assert "v1: 3 runs, 67% succeeded, mean 15.0 min, $0.7500" in r.output
