"""§17.3233 — `make doctor` says whether the Open WebUI pipelines still hold the engine's master key.

The doctor's §17.3233 block (scripts/doctor.sh) runs scripts/pipelines_key_check.sh and relays each line. Here the
block runs for real against a scratch repo (the real scripts copied in), with ``docker`` and ``curl`` replaced by
stand-ins on PATH: one planted master key — in the pipelines container's environment or in one valves.json of five —
turns the report red, the clean install is green, and no key is ever printed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash") or "/bin/bash"
MASTER = "sk-scaffold-made-up-master-3233"
NAMES = ("scaffold_router", "execution_handler", "dag_viewer", "gt_browser", "prompt_inspector")
FD_SHARED = {"mode": "shared", "on": False, "pipelines_token_configured": True, "key_readable": False,
             "shared_key_id": 7, "shared_key_readable": True, "shared_key_collected_at": None}

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

_FAKE_DOCKER = r'''#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
if a[:1] == ["ps"]:
    print("scaffold-orchestrator\nopen-webui-pipelines"); sys.exit(0)
if a[:1] == ["exec"] and a[2:] == ["printenv", "SCAFFOLD_API_KEY"]:
    sys.exit(0 if os.environ.get("FAKE_PIPES_MASTER") == "1" else 1)
sys.exit(1)
'''
_FAKE_CURL = r'''#!/usr/bin/env python3
import os, sys
sys.stdin.read() if "@-" in sys.argv else None
sys.stdout.write(os.environ["FAKE_FD"])
'''


def _doctor_block() -> str:
    src = (REPO / "scripts" / "doctor.sh").read_text()
    m = re.search(r"^# \(c\) §17\.3233.*?^fi$", src, re.S | re.M)
    assert m, "the §17.3233 pipelines-key block is missing from scripts/doctor.sh"
    return m.group(0)


def _run(tmp_path: Path, saved: dict, *, env_master: bool = False, fd: dict = FD_SHARED) -> subprocess.CompletedProcess:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    for s in ("pipelines_key_check.sh", "pipelines_valves_scrub.py", "engine_key.sh"):
        shutil.copy2(REPO / "scripts" / s, root / "scripts" / s)
    for name, key in saved.items():
        (root / "pipelines" / name).mkdir(parents=True)
        (root / "pipelines" / name / "valves.json").write_text(json.dumps({"api_key": key}))
    env_file = root / ".env"
    env_file.write_text(f"SCAFFOLD_API_KEY={MASTER}\nCOMPOSE_PROFILES=owui\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("docker", _FAKE_DOCKER), ("curl", _FAKE_CURL)):
        (bindir / name).write_text(body.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1))
        (bindir / name).chmod(0o755)
    fake = ('pass(){ echo "PASS $*"; }; fail(){ echo "FAIL $*"; }; info(){ echo "INFO $*"; }; warn(){ echo "WARN $*"; }\n'
            f'REPO_ROOT="{root}"; ENV_FILE="{env_file}"; _compose_profiles=owui\n')
    env = {k: v for k, v in os.environ.items() if k not in ("SCAFFOLD_API_KEY", "SCAFFOLD_ENV_FILE")}
    env.update(PATH=f"{bindir}:{os.environ['PATH']}", FAKE_FD=json.dumps(fd), FAKE_PIPES_MASTER="1" if env_master else "0",
               HOME=str(tmp_path))
    return subprocess.run([BASH, "-c", fake + _doctor_block()], env=env,  # noqa: S603 — fixed argv
                          capture_output=True, text=True, timeout=60)


def test_a_clean_install_is_green(tmp_path):
    r = _run(tmp_path, {n: "" for n in NAMES} | {"gt_browser": "hand-typed-made-up"})
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert [ln for ln in lines if ln.startswith("FAIL")] == [], r.stdout
    assert any("environment holds no SCAFFOLD_API_KEY" in ln for ln in lines)
    assert any("none of the 5 valves files holds the engine's master key" in ln for ln in lines)
    assert any("own key #7 (not the master key)" in ln for ln in lines)


@pytest.mark.parametrize("planted", ["scaffold_router", "prompt_inspector"])
def test_one_planted_master_key_in_five_valves_files_fails_the_doctor(tmp_path, planted):
    r = _run(tmp_path, {n: "" for n in NAMES} | {"gt_browser": "hand-typed-made-up", planted: MASTER})
    fails = [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")]
    assert len(fails) == 1 and f"pipelines/{planted}/valves.json still hold the engine's master key" in fails[0], r.stdout
    assert MASTER not in r.stdout + r.stderr


def test_the_master_key_in_the_pipelines_environment_fails_the_doctor(tmp_path):
    r = _run(tmp_path, {n: "" for n in NAMES}, env_master=True)
    fails = [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")]
    assert len(fails) == 1 and "still has SCAFFOLD_API_KEY" in fails[0], r.stdout
    assert MASTER not in r.stdout + r.stderr


def test_an_engine_that_cannot_hand_out_a_key_fails_and_a_not_yet_collected_one_is_information(tmp_path):
    r = _run(tmp_path, {}, fd={**FD_SHARED, "pipelines_token_configured": False})
    assert any(ln.startswith("FAIL") and "no OPENWEBUI_PIPELINES_KEY" in ln for ln in r.stdout.splitlines()), r.stdout
    r = _run(tmp_path / "b", {}, fd={**FD_SHARED, "shared_key_id": None})
    assert not [ln for ln in r.stdout.splitlines() if ln.startswith("FAIL")], r.stdout
    assert any(ln.startswith("INFO") and "has not collected its own engine key yet" in ln for ln in r.stdout.splitlines())


def test_the_doctor_no_longer_prints_key_fingerprints_or_expects_the_key_in_the_pipelines():
    src = (REPO / "scripts" / "doctor.sh").read_text()
    assert "${vkey:0:11}" not in src and "${okey:0:11}" not in src and "${pkey:0:11}" not in src
    assert "open-webui-pipelines printenv SCAFFOLD_API_KEY" not in src
