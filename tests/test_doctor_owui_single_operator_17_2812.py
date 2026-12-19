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


def _run(users: str, signup: str, multi: str, service: str = "", effective: str = "", frontdoor: str = "") -> str:
    """``service``: what the api_keys lookup of the pipelines' key answers (t / f / "" = no row or no read).
    ``signup``: the container's ENABLE_SIGNUP env; ``effective``: what OWUI itself reports (§17.3151; "" = no read)."""
    key_hash = "ab" * 32 if service else ""
    fake = f'''
pass(){{ echo "PASS $*"; }}; warn(){{ echo "WARN $*"; }}; info(){{ echo "INFO $*"; }}; fail(){{ echo "FAIL $*"; }}
scaffold_curl() {{ [[ -n '{frontdoor}' ]] && printf '%s' '{frontdoor}' || return 7; }}
docker() {{
  case "$1 $2" in
    "ps --format") printf 'open-webui\\nscaffold-orchestrator\\n' ;;
    "exec open-webui")
      if [[ "$3" == printenv ]]; then [[ -n "{signup}" ]] && echo "{signup}" || return 1
      elif [[ "$*" == *enable_signup* ]]; then echo "{effective}"
      else [[ "{users}" == ERR ]] && echo "" || echo "{users}"; fi ;;
    "exec scaffold-orchestrator") echo "{multi}" ;;
    "exec open-webui-pipelines") echo "{key_hash}" ;;
    "exec scaffold-postgres") echo "{service}" ;;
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


# §17.2960 — with a SERVICE key the pipelines forward each OWUI user, so more accounts are fine


def test_a_service_key_makes_each_owui_account_its_own_user():
    out = _run("3", "", "true", service="t")
    assert "PASS Open WebUI pipelines use a service key" in out, out
    assert "WARN" not in out, out
    assert "INFO Open WebUI sign-up is open" in out, out


@pytest.mark.parametrize("users,multi,service", [
    ("3", "true", "f"),     # an ordinary scoped key: the header is ignored, still one identity
    ("3", "false", "t"),    # multi-user off: scoped keys are never consulted
    ("3", "true", ""),      # the master key (no api_keys row) or an unreadable lookup
])
def test_without_a_working_service_key_more_accounts_still_warn(users, multi, service):
    out = _run(users, "false", multi, service=service)
    assert "WARN Open WebUI has 3 accounts" in out and "service key —" not in out, out


# §17.3151 — the EFFECTIVE value wins: OWUI keeps a saved ui.enable_signup over the env var (2026-12-18 live: env
# false, sign-up still open)


def test_a_saved_open_signup_warns_even_when_the_env_says_false():
    out = _run("1", "false", "false", effective="true")
    assert "WARN" in out and "sign-up is not disabled (ENABLE_SIGNUP=true)" in out, out
    assert "Admin Panel" in out


def test_a_saved_closed_signup_passes_even_when_the_env_is_unset():
    out = _run("1", "", "false", effective="false")
    assert "WARN" not in out, out
    assert "PASS Open WebUI has 1 account" in out


def test_with_no_effective_read_the_env_var_still_decides():
    assert "WARN" not in _run("1", "false", "false", effective="")
    assert "sign-up is not disabled" in _run("1", "true", "false", effective="")


# §17.3184 — the engine's own report of the console switch (GET /admin/frontdoor/owui) is what doctor shows


def _fd(**over) -> str:
    import json
    st = {"mode": "per_user", "on": True, "pipelines_token_configured": True, "key_readable": True,
          "collected_at": "2026-12-18T10:00:00+00:00", "summary": "Per-person workspaces: made-up summary."}
    st.update(over)
    return json.dumps(st)


@pytest.mark.parametrize("fd,line", [
    (_fd(), "PASS Open WebUI: Per-person workspaces: made-up summary. (Settings › Access › Open WebUI)"),
    (_fd(collected_at=None, summary="waiting made-up"), "WARN Open WebUI: waiting made-up"),
    (_fd(pipelines_token_configured=False, summary="no token made-up"), "FAIL Open WebUI: no token made-up"),
    (_fd(key_readable=False, summary="unreadable made-up"), "FAIL Open WebUI: unreadable made-up"),
])
def test_per_person_workspaces_are_reported_from_the_engine_and_silence_the_accounts_warning(fd, line):
    out = _run("3", "false", "false", frontdoor=fd)
    assert line in out, out
    assert "Open WebUI has 3 accounts" not in out and "service key —" not in out, out


def test_a_shared_front_door_is_info_and_the_accounts_warning_names_the_console_switch():
    out = _run("3", "false", "false", frontdoor=_fd(mode="shared", on=False, summary="Shared: made-up."))
    assert "INFO Open WebUI: Shared: made-up." in out, out
    assert "WARN Open WebUI has 3 accounts" in out and "Settings › Access › Open WebUI" in out, out
