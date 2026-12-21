"""§17.3163 — scaffold.local follows the host's address with no human action (scripts/scaffold_lan_name.sh).

The real script runs under bash with stand-ins first on PATH: `ip` answers the default route from a state file (the
test moves the "DHCP address" by rewriting it), `avahi-publish` records its argv and stays up like the real one,
`avahi-resolve`, `systemctl`, `loginctl` answer from the test. Every pass writes lan.json, which the engine reads.
"""
from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess

import pytest

from tests import _lan_publisher_guard

ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "scripts/scaffold_lan_name.sh"

_IP = """#!/bin/bash
case "$*" in
  "-4 route get 1.1.1.1") [ -s "$IPSTATE" ] && echo "1.1.1.1 via 192.168.57.1 dev wlx0 src $(cat "$IPSTATE") uid 1000";;
  "-4 -o addr show dev wlx0") echo "3: wlx0    inet $(cat "$IPSTATE")/24 brd 192.168.57.255 scope global dynamic wlx0";;
esac
exit 0
"""
_AVAHI_PUBLISH = """#!/bin/bash
echo "$*" >> "$PUBLOG"
echo "$$" >> "$PUBLOG.pids"
[ -n "$PUB_FAIL" ] && { echo "Failed to add address: Local name collision"; exit 1; }
echo "Established under name '$3'"
exec -a avahi-publish sleep 300
"""
_AVAHI_RESOLVE = """#!/bin/bash
[ -s "$RESOLVED" ] && printf '%s\\t%s\\n' "$3" "$(cat "$RESOLVED")"
exit 0
"""
_SYSTEMCTL = """#!/bin/bash
echo "systemctl $*" >> "$SYSLOG"
[ "$2" = is-active ] && { echo "${UNIT_STATE:-active}"; [ "${UNIT_STATE:-active}" = active ]; exit; }
exit 0
"""
_LOGINCTL = """#!/bin/bash
echo "loginctl $*" >> "$SYSLOG"
[ "$1" = show-user ] && echo yes
exit 0
"""


@pytest.fixture
def rig(tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    stubs = {"ip": _IP, "avahi-publish": _AVAHI_PUBLISH, "avahi-resolve": _AVAHI_RESOLVE,
             "systemctl": _SYSTEMCTL, "loginctl": _LOGINCTL}
    for name, body in stubs.items():
        (b / name).write_text(body)
        (b / name).chmod(0o755)
    state = tmp_path / "lan"
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "ipstate").write_text("192.168.57.42")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("SCAFFOLD_LAN")},
           "PATH": f"{b}:{os.environ['PATH']}", "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
           "SCAFFOLD_LAN_STATE_DIR": str(state), "SCAFFOLD_ENV_FILE": str(tmp_path / "no.env"),
           "IPSTATE": str(tmp_path / "ipstate"), "PUBLOG": str(tmp_path / "publog"), "SYSLOG": str(tmp_path / "syslog"),
           "RESOLVED": str(tmp_path / "resolved"), "SCAFFOLD_LAN_NAME_SETTLE": "0.3", "PUB_FAIL": ""}
    yield tmp_path, env, state
    _lan_publisher_guard.reap(tmp_path)    # §17.3164d
    pids = tmp_path / "publog.pids"
    for pid in (pids.read_text().split() if pids.exists() else []):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (OSError, ValueError):
            pass


def _sh(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)  # noqa: S603, S607 — the repo script under test, fixed argv


def _lan(state):
    return json.loads((state / "lan.json").read_text())


def _alive(pid: int) -> bool:
    """Running (a killed child of a non-reaping PID 1 lingers as a zombie: that is not running)."""
    try:
        status = pathlib.Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return False
    return "\nState:\tZ" not in status


def _pid(state):
    return int((state / ".publisher").read_text().split()[0])


def test_the_first_pass_publishes_the_name_for_the_default_route_address(rig):
    tmp, env, state = rig
    r = _sh(env, "tick")
    assert r.returncode == 0, r.stderr
    lan = _lan(state)
    assert lan["name"] == "scaffold.local" and lan["address"] == "192.168.57.42" and lan["interface"] == "wlx0"
    assert lan["network"] == "192.168.57.0/24" and lan["prefix"] == 24 and lan["connected"] is True
    assert lan["previous_address"] is None and lan["publisher"] == {"available": True, "running": True, "error": None}
    assert (tmp / "publog").read_text().splitlines() == ["-a -R scaffold.local 192.168.57.42"]


def test_an_address_change_moves_the_name_with_no_human_action(rig):
    tmp, env, state = rig
    _sh(env, "tick")
    first = _pid(state)
    (tmp / "ipstate").write_text("192.168.57.45")                  # the router handed out a new address
    r = _sh(env, "tick")
    assert "moved from 192.168.57.42 to 192.168.57.45" in r.stdout
    lan = _lan(state)
    assert lan["address"] == "192.168.57.45" and lan["previous_address"] == "192.168.57.42" and lan["changed_at"]
    assert (tmp / "publog").read_text().splitlines()[-1] == "-a -R scaffold.local 192.168.57.45"
    assert _pid(state) != first
    assert not _alive(first)                                       # the old publisher is gone


def test_a_steady_address_keeps_the_same_publisher(rig):
    tmp, env, state = rig
    _sh(env, "tick")
    pid, changed = _pid(state), _lan(state)["changed_at"]
    _sh(env, "tick")
    assert _pid(state) == pid and len((tmp / "publog").read_text().splitlines()) == 1
    assert _lan(state)["changed_at"] == changed and _lan(state)["previous_address"] is None


def test_the_console_can_ask_for_a_republish(rig):
    tmp, env, state = rig
    _sh(env, "tick")
    pid = _pid(state)
    (state / "republish.request").write_text("")
    _sh(env, "tick")
    assert _pid(state) != pid and not (state / "republish.request").exists()
    assert len((tmp / "publog").read_text().splitlines()) == 2


def test_a_name_collision_is_reported_not_hidden(rig):
    tmp, env, state = rig
    env["PUB_FAIL"] = "1"
    _sh(env, "tick")
    pub = _lan(state)["publisher"]
    assert pub["running"] is False and "collision" in pub["error"]


def test_without_avahi_the_address_is_still_recorded(rig):
    tmp, env, state = rig
    env["SCAFFOLD_LAN_AVAHI_PUBLISH"] = "avahi-publish-not-installed-here"
    _sh(env, "tick")
    lan = _lan(state)
    assert lan["address"] == "192.168.57.42" and lan["publisher"]["available"] is False
    assert "avahi-utils" in lan["publisher"]["error"]


def test_offline_keeps_the_last_address_and_says_so(rig):
    tmp, env, state = rig
    _sh(env, "tick")
    (tmp / "ipstate").write_text("")
    _sh(env, "tick")
    lan = _lan(state)
    assert lan["connected"] is False and lan["address"] == "192.168.57.42" and lan["previous_address"] is None


def test_lan_json_is_replaced_atomically(rig):
    _, env, state = rig
    src = SCRIPT.read_text()
    assert 'mktemp "$STATE_DIR/.lan.XXXXXX"' in src and 'mv -f "$tmp" "$LAN_JSON"' in src
    _sh(env, "tick")
    assert not list(state.glob(".lan.*"))


def test_check_passes_when_the_name_resolves_to_the_current_address(rig):
    tmp, env, state = rig
    _sh(env, "tick")
    (tmp / "resolved").write_text("192.168.57.42")
    r = _sh(env, "check")
    assert r.returncode == 0, r.stdout
    assert "PASS  scaffold.local resolves to 192.168.57.42" in r.stdout and "PASS  name service" in r.stdout


def test_check_fails_on_a_stale_name_and_a_stopped_service(rig):
    tmp, env, state = rig
    _sh(env, "tick")
    (tmp / "resolved").write_text("192.168.57.43")
    env["UNIT_STATE"] = "inactive"
    r = _sh(env, "check")
    assert r.returncode != 0
    assert "FAIL  scaffold.local resolves to 192.168.57.43, but this computer is at 192.168.57.42" in r.stdout
    assert "FAIL  name service scaffold-lan-name: inactive" in r.stdout


def test_install_writes_a_user_unit_and_needs_no_sudo(rig):
    tmp, env, state = rig
    r = _sh(env, "install")
    assert r.returncode == 0, r.stderr
    unit = (tmp / "home/.config/systemd/user/scaffold-lan-name.service").read_text()
    assert f"ExecStart=/bin/bash {ROOT}/scripts/scaffold_lan_name.sh run" in unit and "Restart=always" in unit
    log = (tmp / "syslog").read_text()
    assert "systemctl --user enable --now scaffold-lan-name.service" in log and "sudo" not in SCRIPT.read_text()
    assert _sh(env, "uninstall").returncode == 0
    assert not (tmp / "home/.config/systemd/user/scaffold-lan-name.service").exists()


def test_a_name_that_is_not_local_is_refused(rig):
    _, env, _ = rig
    env["SCAFFOLD_LAN_NAME"] = "scaffold.example; reboot"
    assert _sh(env, "tick").returncode == 2


def test_bash_n():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0  # noqa: S603, S607 — the repo script under test, fixed argv
