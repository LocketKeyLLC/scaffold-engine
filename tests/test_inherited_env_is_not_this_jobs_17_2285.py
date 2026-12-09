"""§17.2285 — a ledger inherited from the owner's other work (§17.1607) is not
this job's environment. Rendered as this job's standing constraints, it made a
laptop-only Docker job's fix say the last command ran "on your Proxmox host
(root@pve)" when the paste showed a bare `$` (live 2026-12-09)."""
from __future__ import annotations

from app.modules import runbook_inputs as ri
from app.modules.prompt_assembly import build_base_prompt

_PROFILE = "Operator runs commands as root@labhost in ONE interactive shell."
_FACTS = [
    "ENGINE MEASURED: container 205 cannot resolve names (getent hosts printed nothing)",
    "Docker volume app_data on the lab host holds 12 GB of docker volume backups",
    "Operator decision (D1): keep the docker volume report read-only",
]
_NODE = {"node_key": "T2", "title": "Report each docker volume size",
         "prompt_template": "Write a script that reports each docker volume size and flags any over 10 GB.",
         "description": ""}


def _env(inherited: bool) -> dict:
    env = {"profile": _PROFILE, "facts": list(_FACTS), "substitutions": {}}
    if inherited:
        env["inherited_from"] = "00000000-0000-0000-0000-000000000001"
    return env


def test_an_inherited_profile_is_never_this_jobs_standing_constraint():
    p = build_base_prompt(_NODE, {}, _env(inherited=True))
    assert "standing constraints" not in p
    assert "WHAT THE ENGINE HAS MEASURED about the machines this step touches" not in p
    block = p.split("FROM THE OPERATOR'S OTHER WORK", 1)[1]
    assert "root@labhost" in block                               # the values still reach the model
    assert "app_data" in block                                   # a matching fact rides with them
    assert "never take it as where this step's commands run" in block
    # the job's OWN decisions are not inherited: they keep their own heading
    assert "THE OPERATOR'S DECISIONS" in p and "keep the docker volume report read-only" in p.split(
        "THE OPERATOR'S DECISIONS", 1)[1]


def test_the_jobs_own_ledger_keeps_its_authority():
    p = build_base_prompt(_NODE, {}, _env(inherited=False))
    assert "THE OPERATOR'S ENVIRONMENT — standing constraints" in p and "root@labhost" in p
    assert "WHAT THE ENGINE HAS MEASURED about the machines this step touches" in p
    assert "FROM THE OPERATOR'S OTHER WORK" not in p


def test_an_inherited_profile_with_no_matching_fact_still_says_where_it_is_from():
    env = {"profile": _PROFILE, "facts": [], "substitutions": {}, "inherited_from": "x"}
    p = build_base_prompt(_NODE, {}, env)
    assert "FROM THE OPERATOR'S OTHER WORK" in p and "root@labhost" in p and "standing constraints" not in p


def test_an_inherited_shell_user_is_offered_as_the_other_works_shell():
    own = ri.suggest_for("SSH_USER", _env(inherited=False))
    other = ri.suggest_for("SSH_USER", _env(inherited=True))
    assert own[0]["value"] == other[0]["value"] == "root"
    assert own[0]["source"] == "the shell you work in"
    assert other[0]["source"] == "the shell of your other work"
