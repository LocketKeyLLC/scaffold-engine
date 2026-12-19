"""§17.3164 — sharing the engine on the home network is one command with ONE explained password prompt.

scripts/lan_setup.sh runs under bash in a scratch checkout with stand-ins first on PATH: `sudo` (records its argv and
runs the command as the test user, marked SCAFFOLD_LAN_SETUP_TEST), `systemctl`, `install`, `chown`, `iptables`,
`docker`, `ip`, `avahi-publish`, `loginctl`. Units land in a scratch SCAFFOLD_SYSTEMD_DIR.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import signal
import subprocess

import pytest

from tests import _lan_publisher_guard

ROOT = pathlib.Path(__file__).parents[1]
SCRIPTS = ("lan_setup.sh", "scaffold_lan_gate.sh", "scaffold_lan_name.sh", "scaffold-lan-gate.service",
           "scaffold-lan-gate-apply.service", "scaffold-lan-gate.path")

_LOGGER = '#!/bin/bash\necho "$(basename "$0") $*" >> "$CALLS"\n'
_STUBS = {
    # `sudo -n true` is the no-terminal probe (§17.3164c), not a password prompt: answered, never logged
    "sudo": '#!/bin/bash\n[ "$1" = -n ] && { [ -n "$SUDO_CACHED" ]; exit; }\n' + _LOGGER.split("\n", 1)[1]
            + 'SCAFFOLD_LAN_SETUP_TEST=1 SCAFFOLD_TEST_HOME="$HOME" exec "$@"\n',
    "systemctl": _LOGGER + '[ "$2" = is-active ] && echo active\nexit 0\n',
    "install": _LOGGER + 'for a; do last="$a"; done; mkdir -p "$last"\n',
    "chown": _LOGGER, "chmod": None, "iptables": _LOGGER + "exit 1\n", "docker": _LOGGER,
    "loginctl": _LOGGER + '[ "$1" = show-user ] && echo yes\nexit 0\n',
    "ip": '#!/bin/bash\ncase "$*" in\n  "-4 route get 1.1.1.1") echo "1.1.1.1 via 10.44.0.1 dev eth9 src 10.44.0.42";;\n'
          '  "-4 -o addr show dev eth9"|"-4 -o addr show") echo "2: eth9    inet 10.44.0.42/24 brd 10.44.0.255 scope global eth9";;\nesac\n',
    "avahi-publish": '#!/bin/bash\necho "$$" >> "$CALLS.pids"\nexec -a avahi-publish sleep 300\n',
}


@pytest.fixture
def rig(tmp_path):
    repo = tmp_path / "scaffold-engine"
    (repo / "scripts").mkdir(parents=True)
    (repo / "app/modules").mkdir(parents=True)
    for f in SCRIPTS:
        shutil.copy(ROOT / "scripts" / f, repo / "scripts" / f)
    shutil.copy(ROOT / "app/modules/lan_access.py", repo / "app/modules/lan_access.py")
    b = tmp_path / "bin"
    b.mkdir()
    for name, body in _STUBS.items():
        if body is None:
            continue
        (b / name).write_text(body)
        (b / name).chmod(0o755)
    units = tmp_path / "units"
    units.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("SCAFFOLD_")},
           "PATH": f"{b}:{os.environ['PATH']}", "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
           "SCAFFOLD_SYSTEMD_DIR": str(units), "SCAFFOLD_SUDO": "sudo", "CALLS": str(tmp_path / "calls"),
           "SCAFFOLD_LAN_NAME_SETTLE": "0.2", "SUDO_CACHED": "1"}
    (repo / ".env").write_text("SCAFFOLD_API_KEY=made-up\nCOMPOSE_FILE=docker-compose.yml\n")
    (repo / ".env").chmod(0o600)
    yield tmp_path, repo, env, units, home
    _lan_publisher_guard.reap(tmp_path)    # §17.3164d
    pids = tmp_path / "calls.pids"
    for pid in (pids.read_text().split() if pids.exists() else []):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (OSError, ValueError):
            pass


def _sh(repo, env, *args):
    return subprocess.run(["bash", str(repo / "scripts/lan_setup.sh"), *args], env=env, capture_output=True,  # noqa: S603, S607 — the repo script under test, fixed argv
                          text=True, timeout=120, stdin=subprocess.DEVNULL)


def _calls(tmp, prog):
    f = tmp / "calls"
    return [ln for ln in (f.read_text().splitlines() if f.exists() else []) if ln.split(" ", 1)[0] == prog]


def _env_line(repo, key):
    return [ln for ln in (repo / ".env").read_text().splitlines() if ln.startswith(key + "=")]


def test_on_asks_for_the_password_once_after_saying_why(rig):
    tmp, repo, env, units, home = rig
    r = _sh(repo, env, "on", "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    sudo = _calls(tmp, "sudo")
    assert len(sudo) == 1 and " root-install " in sudo[0]                   # the ONE privileged command
    out = r.stdout
    assert "needs your\npassword once" in out and "scaffold-lan-gate" in out and "Nothing else on your system" in out
    assert "http://scaffold.local:8000" in out and "(or http://10.44.0.42:8000" in out and "Settings › Network" in out
    state = home / ".cache/scaffold-ops/lan"
    for u in ("scaffold-lan-gate.service", "scaffold-lan-gate-apply.service", "scaffold-lan-gate.path"):
        text = (units / u).read_text()
        assert "/home/youruser" not in text and (str(state) in text)
    assert f"scaffold_lan_gate.sh {repo}/.env {state}/access.json" in (units / "scaffold-lan-gate.service").read_text()
    sysd = [c for c in _calls(tmp, "systemctl") if "--user" not in c]
    assert "systemctl enable --now scaffold-lan-gate.path" in sysd and "systemctl enable scaffold-lan-gate.service" in sysd
    assert f"chown 10001:{os.getgid()} {state}" in _calls(tmp, "chown")
    # a fresh setup: any device at home (the key is still required), managed in the console from then on
    acc = json.loads((state / "access.json").read_text())
    assert acc["enabled"] is True and acc["home_network"] == "10.44.0.0/24" and acc["devices"] == []
    assert _env_line(repo, "COMPOSE_FILE") == ["COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml"]
    assert oct((repo / ".env").stat().st_mode & 0o777) == "0o600"
    assert (home / ".config/systemd/user/scaffold-lan-name.service").exists()
    assert any("compose up -d scaffold-orchestrator" in c for c in _calls(tmp, "docker"))


def test_rerunning_on_needs_no_password_and_changes_nothing(rig):
    tmp, repo, env, units, home = rig
    assert _sh(repo, env, "on", "--yes").returncode == 0
    acc = (home / ".cache/scaffold-ops/lan/access.json").read_text()
    r = _sh(repo, env, "on", "--yes", "--no-restart")
    assert r.returncode == 0 and len(_calls(tmp, "sudo")) == 1 and "already installed" in r.stdout
    assert _env_line(repo, "COMPOSE_FILE") == ["COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml"]
    assert (home / ".cache/scaffold-ops/lan/access.json").read_text() == acc


def test_an_old_setup_is_detected_and_its_devices_carry_over(rig):
    tmp, repo, env, units, home = rig
    (repo / ".env").write_text("COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml:docker-compose.lan-ui.yml\n"
                               "SCAFFOLD_LAN_ADDRESS=10.44.0.45\nSCAFFOLD_LAN_ALLOW=10.44.0.25,10.44.0.26\n"
                               "ALERT_CLICK_BASE_URL=http://10.44.0.45:8000\nNTFY_BASE_URL=http://10.44.0.45:8095\n"
                               "SCAFFOLD_LAN_URL=https://engine.made-up.test\n")
    (units / "scaffold-lan-gate.service").write_text(
        f"ExecStart=/bin/bash {repo}/scripts/scaffold_lan_gate.sh {repo}/.env\n")         # the pre-§17.3160 unit
    r = _sh(repo, env, "needs-switch")
    assert r.returncode == 0
    assert "tied to one address, 10.44.0.45" in r.stdout and f"bash {repo}/scripts/lan_setup.sh on" in r.stdout
    assert _sh(repo, env, "on", "--yes", "--no-restart").returncode == 0
    acc = json.loads((home / ".cache/scaffold-ops/lan/access.json").read_text())
    assert [d["address"] for d in acc["devices"]] == ["10.44.0.25", "10.44.0.26"] and acc["home_network"] is None
    assert _env_line(repo, "COMPOSE_FILE") == [
        "COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml:docker-compose.lan-ui.yml"]
    assert _sh(repo, env, "needs-switch").returncode == 1                   # switched: nothing more to say
    # the URLs that carried the old address now follow the name; a URL by name is the operator's and stays
    assert _env_line(repo, "ALERT_CLICK_BASE_URL") == [] and _env_line(repo, "NTFY_BASE_URL") == []
    text = (repo / ".env").read_text()
    assert "# §17.3164 replaced by the name (follows this computer's address): ALERT_CLICK_BASE_URL=http://10.44.0.45:8000" in text
    assert _env_line(repo, "SCAFFOLD_LAN_URL") == ["SCAFFOLD_LAN_URL=https://engine.made-up.test"]


def test_off_needs_no_password_and_closes_access(rig):
    tmp, repo, env, units, home = rig
    assert _sh(repo, env, "on", "--yes", "--no-restart").returncode == 0
    r = _sh(repo, env, "off", "--no-restart")
    assert r.returncode == 0, r.stderr
    assert len(_calls(tmp, "sudo")) == 1
    assert _env_line(repo, "COMPOSE_FILE") == ["COMPOSE_FILE=docker-compose.yml"]
    assert json.loads((home / ".cache/scaffold-ops/lan/access.json").read_text())["enabled"] is False
    assert not (home / ".config/systemd/user/scaffold-lan-name.service").exists()


def test_uninstall_removes_the_units_with_one_more_password(rig):
    tmp, repo, env, units, home = rig
    assert _sh(repo, env, "on", "--yes", "--no-restart").returncode == 0
    assert _sh(repo, env, "uninstall", "--yes", "--no-restart").returncode == 0
    assert len(_calls(tmp, "sudo")) == 2 and " root-uninstall " in _calls(tmp, "sudo")[1]
    assert not list(units.iterdir())


def test_the_root_half_refuses_what_it_should_not_touch(rig):
    tmp, repo, env, units, home = rig
    env["SCAFFOLD_LAN_SETUP_TEST"] = "1"
    user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()  # noqa: S603, S607 — the repo script under test, fixed argv
    r = _sh(repo, env, "root-install", user, str(repo), "/etc/scaffold")
    assert r.returncode != 0 and "must be inside" in r.stderr
    r = _sh(repo, env, "root-install", user, str(tmp), str(home / ".cache/x"))
    assert r.returncode != 0 and "not a scaffold-engine checkout" in r.stderr
    assert not list(units.iterdir())


def test_without_a_password_nothing_is_half_done(rig):
    tmp, repo, env, units, home = rig
    (tmp / "bin/sudo").write_text('#!/bin/bash\n[ "$1" = -n ] && exit 0\n' + _LOGGER.split("\n", 1)[1]
                                  + "exit 1\n")                                # the user cancelled the prompt
    r = _sh(repo, env, "on", "--yes")
    assert r.returncode != 0 and "nothing else was changed" in r.stderr
    assert _env_line(repo, "COMPOSE_FILE") == ["COMPOSE_FILE=docker-compose.yml"]
    assert not (home / ".config/systemd/user/scaffold-lan-name.service").exists()


def test_bash_n():
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts/lan_setup.sh")]).returncode == 0  # noqa: S603, S607 — the repo script under test, fixed argv


@pytest.mark.parametrize("addr,expect", [("10.44.0.42", "10.44.0.42"),     # still this computer's: stay on it
                                         ("10.44.0.45", "127.0.0.1"),      # DHCP moved on: this computer only
                                         ("", "127.0.0.1")])
def test_until_switched_the_port_never_binds_every_address(rig, addr, expect):
    # §17.3164b — `git pull && make deploy` before `on`: the overlay now publishes on 0.0.0.0, and the older gate
    # guards one address only, so deploy.sh binds where the older gate guards (or loopback) until the switch
    tmp, repo, env, units, home = rig
    (repo / ".env").write_text("COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml\n"
                               + (f"SCAFFOLD_LAN_ADDRESS={addr}\n" if addr else ""))
    (units / "scaffold-lan-gate.service").write_text(
        f"ExecStart=/bin/bash {repo}/scripts/scaffold_lan_gate.sh {repo}/.env\n")
    assert _sh(repo, env, "safe-bind").stdout.strip() == expect
    assert _sh(repo, env, "on", "--yes", "--no-restart").returncode == 0
    assert _sh(repo, env, "safe-bind").stdout.strip() == ""                 # switched: 0.0.0.0, the gate decides


def test_safe_bind_leaves_an_explicit_bind_and_an_overlay_off_alone(rig):
    tmp, repo, env, units, home = rig
    (repo / ".env").write_text("COMPOSE_FILE=docker-compose.yml\nSCAFFOLD_LAN_ADDRESS=10.44.0.42\n")
    assert _sh(repo, env, "safe-bind").stdout.strip() == ""
    (repo / ".env").write_text("COMPOSE_FILE=docker-compose.yml:docker-compose.lan.yml\nSCAFFOLD_LAN_BIND=10.44.0.42\n")
    assert _sh(repo, env, "safe-bind").stdout.strip() == ""


def test_deploy_exports_the_safe_bind_before_compose_up():
    text = (ROOT / "scripts/deploy.sh").read_text()
    i_bind = text.index('lan_setup.sh" safe-bind')
    assert 'export SCAFFOLD_LAN_BIND="$lan_bind"' in text
    assert i_bind < text.index('dl_compose "${P[@]}" up -d --no-build\n')


def _no_tty(env):
    # setsid detaches the controlling terminal, so /dev/tty cannot be opened (as under Claude Code's `!` or cron)
    return {**env, "SUDO_CACHED": ""}


def _sh_detached(repo, env, *args):
    return subprocess.run(["setsid", "bash", str(repo / "scripts/lan_setup.sh"), *args], env=env,  # noqa: S603, S607 — the repo script under test, fixed argv
                          capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)


def test_without_a_terminal_it_says_to_open_one_and_changes_nothing(rig):
    # §17.3164c — live 2026-12-19: run from Claude Code's `!` prompt it printed "/dev/tty: No such device or address"
    tmp, repo, env, units, home = rig
    before = (repo / ".env").read_text()
    r = _sh_detached(repo, _no_tty(env), "on", "--no-restart")
    assert r.returncode == 1
    assert "no terminal here to ask for it" in r.stdout and "Open a Terminal window" in r.stdout
    assert f"cd {repo} && bash scripts/lan_setup.sh on --no-restart" in r.stdout
    assert "/dev/tty" not in r.stdout + r.stderr
    assert (repo / ".env").read_text() == before and not list(units.iterdir())
    assert "lan_setup.sh root-install" not in "".join(_calls(tmp, "sudo"))


def test_without_a_terminal_but_sudo_already_authorised_it_proceeds(rig):
    tmp, repo, env, units, home = rig
    r = _sh_detached(repo, env, "on", "--yes", "--no-restart")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (units / "scaffold-lan-gate.path").exists()
