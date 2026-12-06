"""§17.2250 — scripts/redeploy_server.sh: the server redeploy is a fixed program, not an LLM-drafted node.

Bash-level: the script runs for real with `git` and `ssh` replaced by fakes on PATH (the fake ssh records each phase
and answers with canned guest output; nothing leaves the container). Covers the dry run (never contacts the guest),
the local refusals, the phase order, and each refusal on the guest's answers.
"""
from __future__ import annotations

import os
import pathlib
import re
import stat
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "redeploy_server.sh"

ON_MAIN = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
OFF_MAIN = "ffff0000ffff0000ffff0000ffff0000ffff0000"

_FAKE_GIT = r"""#!/bin/bash
# fake: -C DIR rev-parse --verify --quiet X^{commit}   |   -C DIR merge-base --is-ancestor SHA REF
case "$3" in
  rev-parse) x="${6%^\{commit\}}"; for c in $FAKE_COMMITS; do case "$c" in "$x"*) echo "$c"; exit 0 ;; esac; done; exit 1 ;;
  merge-base) for c in $FAKE_ON_MAIN; do [ "$c" = "$5" ] && exit 0; done; exit 1 ;;
esac
exit 99
"""

_FAKE_SSH = r"""#!/usr/bin/env python3
import os, re, sys
d = os.environ["FAKE_SSH_DIR"]
cmd = sys.argv[-1]
m = re.search(r'sudo -n bash "\$f" (\w+)', cmd)
phase = m.group(1) if m else "?"
prog = sys.stdin.read()
open(os.path.join(d, "program.sh"), "w").write(prog)
open(os.path.join(d, "calls.log"), "a").write(phase + "\n")
sys.stdout.write(os.environ.get("FAKE_" + phase.upper(), "").replace("\\n", "\n"))
sys.exit(int(os.environ.get("FAKE_RC_" + phase.upper(), "0")))
"""


def _exe(path: pathlib.Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def rig(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _exe(bin_dir / "git", _FAKE_GIT)
    _exe(bin_dir / "ssh", _FAKE_SSH)
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir()
    settings = tmp_path / "server-deploy.env"
    settings.write_text("# guest settings\nOLLAMA_COMPOSE_DIR=/opt/ollama\nCOMPOSE_PROFILES=owui\nMODEL_ROUTER=qwen3:4b\n")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_COMMITS": f"{ON_MAIN} {OFF_MAIN}", "FAKE_ON_MAIN": ON_MAIN, "FAKE_SSH_DIR": str(ssh_dir),
        "SCAFFOLD_OPS_STATE": str(tmp_path), "REDEPLOY_POLL_S": "0", "REDEPLOY_WAIT_S": "30",
        "FAKE_PREFLIGHT": "running_turns=0\\ncurrent=0000\\nunit=inactive\\n",
        "FAKE_START": f"started scaffold-redeploy-{ON_MAIN[:12]} at {ON_MAIN[:7]} fix\\n",
        "FAKE_STATUS": "rc=0\\n",
        "FAKE_VERIFY": (f"head={ON_MAIN}\\nhealth=healthy\\n"
                        "ollama_files=/opt/ollama/docker-compose.yml,/opt/ollama/docker-compose.nogpu.yml\\n"),
    }
    env.pop("SCAFFOLD_SERVER_SSH", None)
    env.pop("SCAFFOLD_REDEPLOY_CLOCK_CHECK", None)

    class Rig:
        pass

    r = Rig()
    r.env, r.settings, r.ssh_dir = env, settings, ssh_dir

    def run(*args, **extra_env):
        e = {**env, **{k: str(v) for k, v in extra_env.items()}}
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env=e, timeout=60)

    def calls():
        f = ssh_dir / "calls.log"
        return f.read_text().split() if f.exists() else []

    r.run, r.calls = run, calls
    return r


def test_the_script_parses():
    assert subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True).returncode == 0


def test_the_dry_run_never_contacts_the_guest_and_prints_the_fixed_program(rig):
    out = rig.run("--sha", ON_MAIN[:8], "--target", "deploy@guest.lan")
    assert out.returncode == 0, out.stderr
    assert "DRY RUN" in out.stdout and "bash -n OK" in out.stdout
    assert rig.calls() == [], "a dry run must not call ssh"
    assert f"SHA={ON_MAIN}" in out.stdout                         # the short sha is resolved to the full commit
    assert 'checkout --quiet --detach "$SHA"' in out.stdout      # the named commit, not "whatever main is now"
    assert "checkout --quiet --detach origin/main" not in out.stdout
    assert "MODEL_ROUTER=qwen3:4b" in out.stdout and "# guest settings" not in out.stdout


@pytest.mark.parametrize("args, settings, why", [
    (["--sha", OFF_MAIN[:10]], None, "not on origin/main"),
    (["--sha", "deadbeef00"], None, "is not a commit"),
    (["--sha", "HEAD"], None, "7-40 lowercase hex"),
    (["--sha", ON_MAIN], "POSTGRES_PASSWORD=x\n", "names a secret"),
    (["--sha", ON_MAIN], "MODEL_ROUTER=a\nSCAFFOLD_API_KEY=x\n", "names a secret"),
    (["--sha", ON_MAIN], "HF_TOKEN=x\n", "names a secret"),
    (["--sha", ON_MAIN], "model_router=a\n", "is not KEY=VALUE"),
    (["--sha", ON_MAIN], "# only a comment\n", "holds no KEY=VALUE"),
    (["--sha", ON_MAIN, "--apply"], None, "needs --target"),
    (["--sha", ON_MAIN, "--apply", "--target", "guest.lan; rm -rf /"], None, "needs --target"),
])
def test_local_refusals(rig, args, settings, why):
    if settings is not None:
        rig.settings.write_text(settings)
    out = rig.run(*args)
    assert out.returncode == 2, (out.stdout, out.stderr)
    assert why in out.stderr
    assert rig.calls() == []


def test_apply_runs_the_phases_in_order_and_reports_the_deployed_commit(rig):
    out = rig.run("--sha", ON_MAIN[:8], "--target", "deploy@guest.lan", "--apply",
                  EXPECT_OLLAMA_COMPOSE="docker-compose.nogpu.yml")
    assert out.returncode == 0, out.stdout + out.stderr
    assert out.stdout.rstrip().endswith(f"deployed {ON_MAIN[:12]}")
    assert rig.calls() == ["preflight", "start", "status", "verify"]
    prog = (rig.ssh_dir / "program.sh").read_text()
    assert subprocess.run(["bash", "-n"], input=prog, text=True, capture_output=True).returncode == 0
    assert not re.search(r"PASSWORD|sudo -S", prog), "the guest program handles no password"
    assert "\nSCAFFOLD_DEPLOY_SETTINGS\n" in prog and "OLLAMA_COMPOSE_DIR=/opt/ollama\n" in prog


def test_running_assist_turns_stop_it_before_anything_changes(rig):
    out = rig.run("--sha", ON_MAIN, "--target", "deploy@guest.lan", "--apply",
                  FAKE_PREFLIGHT="running_turns=2\\nunit=inactive\\n")
    assert out.returncode == 4 and "running assist turns (2)" in out.stderr
    assert rig.calls() == ["preflight"]
    out = rig.run("--sha", ON_MAIN, "--target", "deploy@guest.lan", "--apply", "--allow-busy",
                  FAKE_PREFLIGHT="running_turns=2\\nunit=inactive\\n")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("preflight", ["running_turns=unknown\\nunit=inactive\\n", "running_turns=0\\nunit=active\\n"])
def test_an_unreadable_or_busy_guest_is_not_deployed(rig, preflight):
    out = rig.run("--sha", ON_MAIN, "--target", "deploy@guest.lan", "--apply", FAKE_PREFLIGHT=preflight)
    assert out.returncode == 4
    assert rig.calls() == ["preflight"]


@pytest.mark.parametrize("overrides, code, why, last_phase", [
    ({"FAKE_STATUS": "rc=1\\n"}, 6, "deploy_on_guest.sh exited 1", "status"),
    ({"FAKE_START": "REFUSE: x is not on the guest's origin/main\\n", "FAKE_RC_START": "3"}, 5, "start failed", "start"),
    ({"FAKE_VERIFY": f"head={OFF_MAIN}\\nhealth=healthy\\nollama_files=x\\n"}, 6, "not " + ON_MAIN, "verify"),
    ({"FAKE_VERIFY": f"head={ON_MAIN}\\nhealth=degraded\\nollama_files=x\\n"}, 6, "says 'degraded'", "verify"),
    ({"FAKE_VERIFY": f"head={ON_MAIN}\\nhealth=healthy\\nollama_files=/opt/ollama/docker-compose.yml\\n",
      "EXPECT_OLLAMA_COMPOSE": "docker-compose.nogpu.yml"}, 6, "not docker-compose.nogpu.yml", "verify"),
    ({"FAKE_STATUS": "running\\n", "REDEPLOY_WAIT_S": "0"}, 5, "did not finish", "start"),
])
def test_every_guest_failure_is_a_failure(rig, overrides, code, why, last_phase):
    out = rig.run("--sha", ON_MAIN, "--target", "deploy@guest.lan", "--apply", **overrides)
    assert out.returncode == code, out.stdout + out.stderr
    assert why in out.stderr
    assert rig.calls()[-1] == last_phase
    assert "deployed" not in out.stdout


def test_a_clock_check_that_refuses_stops_it_before_the_guest(rig):
    out = rig.run("--sha", ON_MAIN, "--target", "deploy@guest.lan", "--apply",
                  SCAFFOLD_REDEPLOY_CLOCK_CHECK="exit 1")
    assert out.returncode == 4 and "clock check refused" in out.stderr
    assert rig.calls() == []
