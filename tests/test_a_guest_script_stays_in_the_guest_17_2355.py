"""§17.2355 / §17.2356 — the in-guest templates (review 2026-12-12, engine3-1 / engine3-2).

§17.2355: the APT repair prelude purged every `dpkg -l` row whose second column was `i` -- `hi` (held: a pinned
driver), `it` (triggers pending) -- as root. It now selects only dpkg's explicit broken states and never a hold.
Tested at the bash level over a stubbed dpkg-query / apt-mark / dpkg, with the real constant.

§17.2356: the model's REMOTE_COMMANDS sat in a fixed `<<'REMOTE'` heredoc inside a HOST script; a model line
`REMOTE` closed it and the rest ran on the host. The delimiter is now chosen against the body, and every reader
closes on the same delimiter.
"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from app.modules import runbook_templates as rt
from app.modules.remote_cmd import REMOTE_HEREDOC_RE

DPKG_QUERY = """iU  half-unpacked
iF  half-configured
iHR reinst-needed
ii  fine
hi  nvidia-driver-535
it  man-db
rc  old-conf
pi  purge-me-later
hU  held-but-unpacked
iU  also-held
"""

pytestmark = pytest.mark.skipif(not shutil.which("bash") or not shutil.which("awk"), reason="needs bash and awk")


def _stub(d, name, body):
    p = d / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)


def test_only_broken_rows_are_purged_and_never_a_hold(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (tmp_path / "listing").write_text(DPKG_QUERY)
    _stub(bin_, "dpkg-query", f'cat "{tmp_path}/listing"\n')
    _stub(bin_, "apt-mark", 'echo also-held\n')
    _stub(bin_, "dpkg", f'echo "$@" >> "{tmp_path}/purged"\n')
    _stub(bin_, "apt-get", "exit 0\n")
    script = "\n".join(rt.APT_REPAIR_PRELUDE)
    out = subprocess.run(["bash", "-c", "set -uo pipefail\n" + script], capture_output=True, text=True,
                         env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}, timeout=30)
    assert out.returncode == 0, out.stderr
    purged = [ln.split()[-1] for ln in (tmp_path / "purged").read_text().splitlines() if ln.startswith("--purge")]
    assert purged == ["half-unpacked", "half-configured", "reinst-needed"]
    assert "purging half-unpacked" in out.stdout                     # each purge is named in the step output
    # the same constant in the Steam template (one copy, not two)
    assert rt.DPKG_PURGE_BROKEN in rt.STEAM_REMOTE and "awk '/^(i[^i ]" not in rt.STEAM_REMOTE


HOSTILE = "cat > /etc/app.conf <<'REMOTE'\nkey=1\nREMOTE\nsystemctl restart app\ntouch /tmp/HOST_RAN_THIS"


def _render(remote):
    node = {"node_key": "ADD100", "title": "Rebuild the control panel in LXC 111",
            "description": "Rework the control-panel backend in LXC 111."}
    from app.modules import machine_truth as mt
    truth = mt.GuestTruth(gid="111", kind="ct", status="running")
    env = {"profile": "root@pve", "system_state": {"111": {"kind": "ct", "attrs": {"hostname": "control-panel"}}}}
    return rt.render(rt.RUN_IN_CONTAINER, rt.values_for(rt.RUN_IN_CONTAINER, node, truth, env,
                                                        {"REMOTE_COMMANDS": remote, "VERIFY_INSIDE": "true"}))


def _host_script(rb):
    from app.modules import supervised_runs as sr
    return next(f["content"] for f in sr.file_writes(rb) if f["path"].startswith("/tmp/in_ct_"))


def test_a_model_line_that_names_the_delimiter_stays_in_the_guest(tmp_path):
    host = _host_script(_render(HOSTILE))
    m = REMOTE_HEREDOC_RE.search(host)
    assert m and m.group("delim") != "REMOTE"
    assert "touch /tmp/HOST_RAN_THIS" in m.group("body") and "\nREMOTE\n" in m.group("body")
    # bash agrees: write the host script's heredoc out and see where the guest script ends
    (tmp_path / "h.sh").write_text(host)
    assert subprocess.run(["bash", "-n", str(tmp_path / "h.sh")], capture_output=True).returncode == 0
    head = host[: m.end()].replace("/tmp/in_ct_111_remote.sh", str(tmp_path / "remote.sh"))
    head = head[head.index("cat > "):]
    out = subprocess.run(["bash", "-c", head], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    guest = (tmp_path / "remote.sh").read_text()
    assert guest.rstrip().endswith("touch /tmp/HOST_RAN_THIS")
    assert not os.path.exists("/tmp/HOST_RAN_THIS")


def test_a_body_without_the_line_keeps_the_shape_every_reader_knows():
    host = _host_script(_render("apt-get update\napt-get install -y nodejs"))
    assert "<<'REMOTE'\n" in host and "\nREMOTE\n" in host
    m = REMOTE_HEREDOC_RE.search(host)
    assert m and m.group("delim") == "REMOTE" and "apt-get install -y nodejs" in m.group("body")


def test_the_secret_file_write_quotes_its_path():
    writes, refs = rt.secret_file_parts("/etc/wireguard/wg0.conf AIRVPN_WG_CONF\n/opt/a b X_NOT_A_LINE")
    assert "pct exec \"$GID\" -- sh -c 'umask 077; mkdir -p /etc/wireguard; cat > /etc/wireguard/wg0.conf' " \
           "<<< \"$AIRVPN_WG_CONF\"" in writes
    assert refs == " # $AIRVPN_WG_CONF"
