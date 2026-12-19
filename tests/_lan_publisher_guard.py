"""§17.3164d — a test must never announce a name on the real home network.

2026-12-19: scaffold.local resolved to 10.44.0.42 (a made-up test address) on the operator's LAN — 21 real
/usr/bin/avahi-publish processes, orphaned by the installer and name-service tests, kept publishing it next to the
live one. Every rig that runs the LAN scripts calls :func:`reap` on teardown: it kills whatever the test left running
(found by the test's tmp path in the process environment) and fails if any of it was the REAL publisher.
"""
from __future__ import annotations

import os
import pathlib
import signal


def _left_running(marker: str) -> list[tuple[int, str]]:
    out = []
    for d in pathlib.Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == os.getpid():
            continue
        try:
            if marker.encode() not in (d / "environ").read_bytes():
                continue
            exe = os.readlink(d / "exe")
        except OSError:
            continue
        out.append((int(d.name), exe))
    return out


def reap(tmp_path) -> None:
    """Kill every process the test left behind; assert none was a real avahi-publish (outside the test's stubs)."""
    marker = str(tmp_path)
    left = _left_running(marker)
    for pid, _exe in left:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    real = [(pid, exe) for pid, exe in left if os.path.basename(exe) == "avahi-publish" and not exe.startswith(marker)]
    assert not real, f"the test ran the real publisher on the home network: {real}"
