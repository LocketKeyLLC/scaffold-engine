"""§17.2852 — setup_github_runner.sh's fork-PR preflight checks the checkout's workflows from any directory.

It globbed the relative `.github/workflows/*.yml`: run from anywhere but the repo root it matched nothing and
passed ("none — ok"), and *.yaml files were never read. Now it resolves the repo root, reads *.yml and *.yaml,
fails on an empty directory, and treats pull_request_target and workflow_run as fork-reachable too.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "setup_github_runner.sh"
pytest.importorskip("yaml")


def _preflight(cwd, workflows_dir=None):
    env = {**os.environ}
    if workflows_dir is not None:
        env["WORKFLOWS_DIR"] = str(workflows_dir)
    return subprocess.run(["bash", str(SCRIPT), "--preflight-only"], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=60)


def test_run_from_elsewhere_it_still_reads_the_checkouts_workflows(tmp_path):
    if not (ROOT / ".github" / "workflows").is_dir():
        pytest.skip("host-only: .github not mounted")
    r = _preflight(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    n = int(r.stdout.split("(")[1].split()[0])
    assert n >= 5, r.stdout


def test_an_empty_workflow_directory_fails(tmp_path):
    (tmp_path / "wf").mkdir()
    r = _preflight(tmp_path, tmp_path / "wf")
    assert r.returncode != 0 and "NO workflow files" in r.stdout


@pytest.mark.parametrize("name,trigger,runs_on,ok", [
    ("a.yaml", "pull_request_target", "self-hosted", False),
    ("b.yml", "workflow_run", "[self-hosted, scaffold-engine-host]", False),
    ("c.yaml", "pull_request", "scaffold-engine-host", False),
    ("d.yml", "pull_request", "ubuntu-latest", True),
    ("e.yml", "schedule", "self-hosted", True),
])
def test_each_fork_reachable_trigger_on_a_self_hosted_job_fails(tmp_path, name, trigger, runs_on, ok):
    wf = tmp_path / "wf"
    wf.mkdir()
    (wf / name).write_text(f"on:\n  {trigger}: {{}}\njobs:\n  j:\n    runs-on: {runs_on}\n    steps: []\n")
    r = _preflight(tmp_path, wf)
    assert (r.returncode == 0) is ok, r.stdout + r.stderr
