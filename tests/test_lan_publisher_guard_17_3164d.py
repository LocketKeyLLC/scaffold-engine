"""§17.3164d — the teardown tripwire catches a real publisher left running by a test (and reaps it).

A copy of `sleep` named avahi-publish OUTSIDE the test's tmp dir stands in for /usr/bin/avahi-publish, so the check
itself never announces anything on the network.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest

from tests import _lan_publisher_guard


def _spawn(exe, marker):
    p = subprocess.Popen([str(exe), "300"], env={**os.environ, "LAN_TEST_MARK": marker},  # noqa: S603 — a copy of sleep
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.2)
    return p


def test_a_real_publisher_left_running_fails_and_is_killed(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("system") / "avahi-publish"
    shutil.copy(shutil.which("sleep"), outside)
    stub = tmp_path / "bin" / "avahi-publish"
    stub.parent.mkdir()
    shutil.copy(shutil.which("sleep"), stub)
    real, fake, other = _spawn(outside, str(tmp_path)), _spawn(stub, str(tmp_path)), _spawn(outside, "/elsewhere")
    try:
        with pytest.raises(AssertionError, match="real publisher"):
            _lan_publisher_guard.reap(tmp_path)
        assert real.wait(timeout=5) is not None and fake.wait(timeout=5) is not None   # both reaped
        assert other.poll() is None                                                    # not this test's: untouched
    finally:
        for p in (real, fake, other):
            p.kill()


def test_only_stubs_left_running_pass(tmp_path):
    stub = tmp_path / "avahi-publish"
    shutil.copy(shutil.which("sleep"), stub)
    p = _spawn(stub, str(tmp_path))
    try:
        _lan_publisher_guard.reap(tmp_path)
        assert p.wait(timeout=5) is not None
    finally:
        p.kill()
