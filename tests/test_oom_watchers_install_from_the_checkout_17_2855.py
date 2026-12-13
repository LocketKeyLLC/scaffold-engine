"""§17.2855 — the OOM watcher units name the checkout they are installed from, and the host checks say when they
are not running.

scaffold-oom-watcher.service hard-coded /mnt/adamssd/scaffold-engine (the checkout retired at §17.214) and its
install text was a bare `cp`; neither watcher ran on the host. Both units now carry the youruser placeholder the
LAN-gate unit uses, bootstrap-host.sh prints the one-line install when a unit is inactive, and doctor warns.
"""
from __future__ import annotations

import os
import pathlib
import re
import stat
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
UNITS = ("scaffold-oom-watcher", "scaffold-host-oom-watcher")


@pytest.mark.parametrize("unit", UNITS)
def test_the_unit_names_the_placeholder_checkout_never_a_real_path(unit):
    text = (ROOT / "scripts" / f"{unit}.service").read_text()
    paths = re.findall(r"^(?:WorkingDirectory|ExecStart)=.*$", text, re.M)
    assert len(paths) == 2 and all("/home/youruser/scaffold-engine" in p for p in paths), paths
    assert "/mnt/" not in text and "sudo cp scripts/" not in text
    assert f'sed "s#youruser#$USER#g; s#/home/$USER/scaffold-engine#$PWD#g" scripts/{unit}.service' in text


def _fake_bin(tmp_path, active: bool):
    b = tmp_path / "bin"
    b.mkdir()
    f = b / "systemctl"
    f.write_text("#!/bin/bash\n" + ('[ "$1" = is-active ] && exit 0\n' if active else '[ "$1" = is-active ] && exit 3\n')
                 + "exit 0\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    for n in ("docker",):
        g = b / n
        g.write_text("#!/bin/bash\nexit 1\n")
        g.chmod(g.stat().st_mode | stat.S_IEXEC)
    return {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", "SCAFFOLD_REPO_PATH": str(ROOT),
            "SCAFFOLD_DAEMON_JSON": str(tmp_path / "daemon.json")}


def _section5(out: str) -> str:
    return out[out.index("5. OOM watchers"):]


def test_bootstrap_host_prints_the_install_for_an_inactive_watcher(tmp_path):
    (tmp_path / "daemon.json").write_text("{}")
    r = subprocess.run(["bash", str(ROOT / "scripts" / "bootstrap-host.sh"), "check"],
                       env=_fake_bin(tmp_path, active=False), capture_output=True, text=True, timeout=60)
    out = _section5(r.stdout + r.stderr)
    for unit in UNITS:
        assert f"{unit} is not active" in out
        assert f"sudo systemctl daemon-reload && sudo systemctl enable --now {unit}" in out
    assert r.returncode != 0


def test_bootstrap_host_is_quiet_about_active_watchers(tmp_path):
    (tmp_path / "daemon.json").write_text("{}")
    r = subprocess.run(["bash", str(ROOT / "scripts" / "bootstrap-host.sh"), "check"],
                       env=_fake_bin(tmp_path, active=True), capture_output=True, text=True, timeout=60)
    out = _section5(r.stdout + r.stderr)
    assert all(f"{u} is active" in out for u in UNITS) and "Install the" not in out


def test_doctor_checks_both_watchers():
    text = (ROOT / "scripts" / "doctor.sh").read_text()
    assert "for unit in scaffold-oom-watcher scaffold-host-oom-watcher; do" in text
