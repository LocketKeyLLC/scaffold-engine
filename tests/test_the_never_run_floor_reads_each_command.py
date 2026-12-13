"""§17.2330 (review 2026-12-12, assistB-9) — the catastrophic floor (refused even WITH an approval, and the only
gate under `--write-allow ANY`) matched regexes over the flat line, so a `;`, quotes, separated flags, `bash -c`, a
trailing slash or a pipe walked past it. It now judges every command of the line on its argv, at both ends."""
import importlib.util
import inspect
import pathlib

import pytest

from app.modules import assist_supervised as sw

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("local_runner_mcp_cat", ROOT / "scripts" / "local_runner_mcp.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

BYPASSES = ["rm -rf /;", "bash -c 'rm -rf /'", "rm -rf /etc;ls", "rm -rf /etc/", "sudo rm -r -f /var/*",
            'rm -rf "/"', "echo y|mkfs.ext4 /dev/sdb", "rm -rf /*", "timeout 60 sudo -n wipefs -a /dev/sdb",
            "sh -c 'dd if=/dev/zero of=/dev/sda bs=1M'", "ls && iptables --flush", "true; poweroff",
            "env X=1 rm --recursive --force /home", "rm -rf /usr/./"]
FINE = ["rm -rf /opt/control-panel/node_modules", "rm -f /etc/motd", "pct reboot 111", "mkdir -p /etc/x",
        "dd if=/dev/zero of=/tmp/img bs=1M count=1", "iptables -S", "chown -R app:app /opt/app"]


@pytest.mark.parametrize("cmd", BYPASSES)
def test_each_bypass_is_on_the_floor_at_both_ends(cmd):
    assert sw.catastrophic(cmd), cmd
    assert R.catastrophic(cmd) == sw.catastrophic(cmd)


@pytest.mark.parametrize("cmd", FINE)
def test_ordinary_writes_are_not_on_the_floor(cmd):
    assert sw.catastrophic(cmd) == "" and R.catastrophic(cmd) == "", cmd


def test_the_floor_is_one_text_at_both_ends():
    for name in ("catastrophic", "_catastrophic_argv"):
        assert inspect.getsource(getattr(R, name)) == inspect.getsource(getattr(sw, name)), name
    for name in ("_CATASTROPHIC_DIRS", "_DISK_DESTROYERS", "_CATASTROPHIC_PEEL"):
        assert getattr(R, name) == getattr(sw, name), name
