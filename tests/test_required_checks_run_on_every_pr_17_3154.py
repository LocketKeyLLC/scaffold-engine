"""§17.3154 — the main ruleset requires the CI checks, so every PR must produce them.

A workflow skipped by a path filter leaves its required checks Pending forever (GitHub: "checks associated with that
workflow will remain in a Pending state"); the docs-only #1419 got "no checks reported". The pull_request trigger of
each workflow whose jobs are required carries no path filter.
"""
from __future__ import annotations

import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
REQUIRED_WORKFLOWS = ("ci.yml", "test.yml")
pytestmark = pytest.mark.skipif(not (ROOT / ".github/workflows").is_dir(), reason="host-only: .github not mounted")


@pytest.mark.parametrize("name", REQUIRED_WORKFLOWS)
def test_the_pull_request_trigger_has_no_path_filter(name):
    wf = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
    on = wf.get("on", wf.get(True))                       # YAML 1.1 reads a bare `on:` key as True
    pr = on["pull_request"] or {}
    assert not ({"paths", "paths-ignore"} & set(pr)), f"{name}: a path filter on pull_request strands required checks"


def test_the_parser_sees_a_filter():
    on = yaml.safe_load("on:\n  pull_request:\n    paths-ignore: ['**.md']\n").get(True)
    assert "paths-ignore" in on["pull_request"]
