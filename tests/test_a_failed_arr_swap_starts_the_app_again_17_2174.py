"""§17.2174b — the arr update's swap stops the app; a failure after the stop must not leave it stopped.

Under `set -e` a failed `tar -xzf` ended the shell between `systemctl stop` and `systemctl start`. The swap script is
run in `sh` with stand-ins for systemctl/tar/mkdir/cp/chown/rm on PATH.
"""
from __future__ import annotations

import os
import shlex
import stat
import subprocess

import pytest

from app.modules import arr_update as au
from app.modules.service_truth import ServiceTruth

SONARR = ServiceTruth(guest="104", unit="sonarr.service", name="sonarr", state="active", user="sonarr", group="sonarr",
                      argv="/opt/Sonarr/Sonarr -nobrowser -data=/var/lib/sonarr", data_dir="/var/lib/sonarr")
T5 = {"node_key": "T5", "title": "Update Sonarr to 4.0.20.3014", "tool": "Shell"}


def _run_swap(tmp_path, tar_rc: int) -> tuple[subprocess.CompletedProcess, list[str]]:
    cmds, _v, _n = au.block(T5, [SONARR])
    argv = shlex.split(cmds[1])
    assert argv[:5] == ["pct", "exec", "104", "--", "sh"] and argv[5] == "-c"
    swap = argv[6]
    log = tmp_path / "calls"
    for name, body in (("systemctl", f'echo "systemctl $*" >> {log}'), ("tar", f"exit {tar_rc}"),
                       ("mkdir", "exit 0"), ("cp", "exit 0"), ("chown", "exit 0"), ("rm", "exit 0")):
        f = tmp_path / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin"}
    out = subprocess.run(["sh", "-c", swap], capture_output=True, text=True, env=env, timeout=20)
    calls = log.read_text().splitlines() if log.exists() else []
    return out, calls


def test_a_failed_extract_starts_the_app_again(tmp_path):
    out, calls = _run_swap(tmp_path, tar_rc=2)
    assert out.returncode != 0
    assert calls[0] == "systemctl stop sonarr.service" and calls[-1] == "systemctl start sonarr.service", calls
    assert "FAILED: the update stopped part-way" in out.stdout


@pytest.mark.parametrize("rc", [0])
def test_a_good_swap_reports_swapped_and_no_failure(tmp_path, rc):
    out, calls = _run_swap(tmp_path, tar_rc=rc)
    assert out.returncode == 0 and "SWAPPED /opt/Sonarr" in out.stdout and "FAILED" not in out.stdout
    assert calls[0] == "systemctl stop sonarr.service" and calls[-1] == "systemctl start sonarr.service"
