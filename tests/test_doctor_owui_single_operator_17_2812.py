"""§17.2812 — `make doctor` says when the OWUI chat front door is not single-operator.

The OWUI pipelines send ONE engine key (the admin key) for every OWUI user and
forward no user identity, so a second OWUI account — or open sign-up — acts
with admin rights outside the §17.810 ownership/RBAC layer. The doctor block is
run by bash with `docker` replaced by a shell function per case (no live
containers are touched).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

DOCTOR = Path(__file__).resolve().parents[1] / "scripts" / "doctor.sh"

if shutil.which("bash") is None:
    pytest.skip("bash not available", allow_module_level=True)


def _block() -> str:
    src = DOCTOR.read_text(encoding="utf-8")
    m = re.search(r"^# §17\.2812.*?^fi$", src, re.S | re.M)
    assert m, "the §17.2812 OWUI block is missing from scripts/doctor.sh"
    return m.group(0)


def _run(users: str, signup: str, multi: str) -> str:
    fake = f'''
pass(){{ echo "PASS $*"; }}; warn(){{ echo "WARN $*"; }}; info(){{ echo "INFO $*"; }}
docker() {{
  case "$1 $2" in
    "ps --format") printf 'open-webui\\nscaffold-orchestrator\\n' ;;
    "exec open-webui")
      if [[ "$3" == printenv ]]; then [[ -n "{signup}" ]] && echo "{signup}" || return 1
      else [[ "{users}" == ERR ]] && echo "" || echo "{users}"; fi ;;
    "exec scaffold-orchestrator") echo "{multi}" ;;
  esac
}}
'''
    out = subprocess.run(["bash", "-c", fake + _block()], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_one_account_and_signup_off_passes():
    out = _run("1", "false", "false")
    assert "PASS Open WebUI has 1 account" in out
    assert "WARN" not in out


@pytest.mark.parametrize("users,signup,multi,expect", [
    ("3", "false", "false", "Open WebUI has 3 accounts"),
    ("1", "", "false", "sign-up is not disabled (ENABLE_SIGNUP=<unset"),
    ("1", "true", "false", "sign-up is not disabled (ENABLE_SIGNUP=true)"),
    ("2", "false", "true", "multi_user_enabled ownership does not apply"),
])
def test_more_than_one_operator_warns(users, signup, multi, expect):
    out = _run(users, signup, multi)
    assert "WARN" in out and expect in out, out


def test_unreadable_user_table_is_info_not_pass():
    out = _run("ERR", "false", "false")
    assert "INFO could not count Open WebUI accounts" in out
    assert "PASS" not in out
