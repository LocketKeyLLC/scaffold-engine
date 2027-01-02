"""§17.4300 — a draft the engine runs through a runner is told the runner's output limit before it drafts.

Live (job c937f020 T11 "Confirm Ollama qwen3:4b reachable", 2027-01-02 16:11): `curl … /api/show -d '{"model":"qwen3:4b"}'`
printed Ollama's whole model description -- over 20,000 characters -- so the `details` block the check needed was cut
and `a_read_was_cut` failed the step. The drafter had never been told the limit.
"""
from __future__ import annotations

import inspect

from app.modules import supervised_runs as sr
from app.modules.rehearsal import RUNNER_OUTPUT_CAP


def test_the_rule_names_the_same_cap_the_failure_uses():
    rule = sr.output_cap_rule()
    assert f"{RUNNER_OUTPUT_CAP:,}" in rule and "cut silently" in rule
    assert "never the raw reply" in rule and "`grep -o` in a check" in rule
    assert "RUNNER_OUTPUT_CAP" in inspect.getsource(sr.a_read_was_cut)   # the failure judges by the same constant


def test_only_a_draft_the_engine_runs_is_told():
    src = inspect.getsource(sr.draft_runbook)
    i = src.index("prompt += output_cap_rule()")
    assert "if for_channel:" in src[i - 60:i]
