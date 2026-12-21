"""§17.2174 — the host's LAN read takes the device after `dev`, not field 5 of the default route.

`default nhid 12 via 192.168.50.1 dev vmbr0 proto static` (a nexthop-object route) put `192.168.50.1` in $5, and
`ip addr show dev 192.168.50.1` read nothing. The fragment is run in bash against a stand-in `ip`.
"""
from __future__ import annotations

import os
import stat
import subprocess

import pytest

from app.modules import machine_values as mv

FAKE_IP = """#!/bin/sh
case "$*" in
  "-4 route show default") printf '%s\\n' "$ROUTE" ;;
  "-4 -o addr show dev vmbr0 scope global") echo "5: vmbr0    inet 192.168.50.156/24 brd 192.168.50.255 scope global vmbr0" ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
"""


@pytest.mark.parametrize("route", [
    "default via 192.168.50.1 dev vmbr0 proto kernel onlink",
    "default nhid 12 via 192.168.50.1 dev vmbr0 proto static metric 100",
    "default dev vmbr0 scope link",
])
def test_the_device_is_the_token_after_dev(tmp_path, route):
    ip = tmp_path / "ip"
    ip.write_text(FAKE_IP)
    ip.chmod(ip.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ.get('PATH', '/usr/bin:/bin')}", "ROUTE": route}
    out = subprocess.run(["bash", "-c", f"echo {mv.HOST_LAN_READ}"], capture_output=True, text=True, env=env,
                         timeout=10)
    assert out.stdout.strip() == "192.168.50.156/24", (out.stdout, out.stderr)
