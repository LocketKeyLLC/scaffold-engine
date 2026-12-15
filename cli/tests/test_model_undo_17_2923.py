"""§17.2923 — ``scaffold model undo`` / ``scaffold model changes`` drive the engine's change-set API.

The undo shows the engine's own dry run (what it will restore, every check done), asks, then undoes THAT change-set
by id — a change made between the prompt and the answer is not what gets undone. A refusal (409: a role drifted)
exits 1 with the engine's reason.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from scaffold_cli.client import CLIError
from scaffold_cli.main import cli

CS = "6b0f3c55-0000-4000-8000-00000000c0de"
PREVIEW = {
    "dry_run": True, "change_set": None,
    "undone": {"id": CS, "scope": "roles-reset", "actor": "alice", "created_at": "2026-12-14T10:00:00+00:00",
               "changes": {"model_coder": {"before": {"model": "coder-a:7b", "provider": "anthropic"}, "after": None},
                           "model_general": {"before": {"model": "gen-a:7b", "provider": None}, "after": None}}},
    "restore": {"model_coder": {"model": "coder-a:7b", "provider": "anthropic"},
                "model_general": {"model": "gen-a:7b", "provider": None}},
}
DONE = {"dry_run": False, "undone": PREVIEW["undone"], "change_set": {"id": "cs-undo-1", "scope": "undo"}}


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for v in ("SCAFFOLD_API_URL", "SCAFFOLD_API_KEY", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(v, raising=False)


def test_undo_previews_asks_and_undoes_the_previewed_change_set(runner):
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.post.side_effect = [PREVIEW, DONE]
        res = runner.invoke(cli, ["model", "undo"], input="y\n")
    assert res.exit_code == 0, res.output
    assert "coder: (env default) -> coder-a:7b [anthropic]" in res.output
    assert "general: (env default) -> gen-a:7b" in res.output
    assert "EVERY job" in res.output and "cs-undo-1" in res.output
    first, second = c.post.call_args_list
    assert first.args == ("/models/undo",) and first.kwargs["json"] == {"dry_run": True}
    assert second.kwargs["json"] == {"change_set_id": CS}          # the confirm names what was shown


def test_undo_declined_changes_nothing(runner):
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.post.side_effect = [PREVIEW, DONE]
        res = runner.invoke(cli, ["model", "undo"], input="n\n")
    assert res.exit_code == 0 and "Nothing changed." in res.output
    assert c.post.call_count == 1                                  # only the dry run


def test_undo_by_id_with_yes_skips_the_prompt(runner):
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.post.side_effect = [PREVIEW, DONE]
        res = runner.invoke(cli, ["model", "undo", CS, "--yes"])
    assert res.exit_code == 0, res.output
    assert c.post.call_args_list[0].kwargs["json"] == {"dry_run": True, "change_set_id": CS}
    assert c.post.call_args_list[1].kwargs["json"] == {"change_set_id": CS}


def test_a_refused_undo_exits_1_with_the_engines_reason(runner):
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.post.side_effect = CLIError("Conflict (409): undo refused for: model_general")
        res = runner.invoke(cli, ["model", "undo"])
    assert res.exit_code == 1
    assert "undo refused for: model_general" in res.output


def test_changes_lists_each_role_before_and_after(runner):
    rows = {"changes": [
        {"id": "cs-2", "scope": "role", "actor": "bob", "created_at": "t2", "undoable": True,
         "changes": {"model_coder": {"before": None, "after": {"model": "x:7b", "provider": "ollama"}}}},
        {"id": "cs-1", "scope": "profile", "actor": "alice", "created_at": "t1", "undoable": False,
         "changes": {"model_verifier": {"before": {"model": "v:7b", "provider": None},
                                        "after": {"model": "k:cloud", "provider": "ollama"}}}},
    ]}
    with patch("scaffold_cli.main.Client") as ClientCls:
        c = ClientCls.return_value.__enter__.return_value
        c.get.return_value = rows
        res = runner.invoke(cli, ["model", "changes", "--limit", "5"])
    assert res.exit_code == 0, res.output
    assert c.get.call_args.kwargs["params"] == {"limit": 5}
    assert "coder: (env default) -> x:7b [ollama]" in res.output
    assert "verifier: v:7b -> k:cloud [ollama]" in res.output
    line = {ln.split("id=")[1].split()[0]: ln for ln in res.output.splitlines() if "id=" in ln}
    assert "(not undoable here)" in line["cs-1"] and "(not undoable here)" not in line["cs-2"]
