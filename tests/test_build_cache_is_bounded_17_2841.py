"""§17.2841 — the Docker build cache is pruned with the images and doctor warns before it fills /.

`make build` → prune-images removed dangling images only; the build cache sat at 910 entries / 15.6 GB on
2026-12-12 and once filled the root filesystem Postgres, Milvus and the backups share. prune-images now also
prunes cache unused for 72 h, and doctor.sh warns above 20 GB (naming the daemon's builder GC, the durable fix).
"""
from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCTOR = ROOT / "scripts" / "doctor.sh"


def _size_to_gb(size: str) -> int:
    fn = re.search(r"^_size_to_gb\(\) \{\n.*?^\}\n", DOCTOR.read_text(), re.M | re.S)
    assert fn, "_size_to_gb not found in doctor.sh"
    out = subprocess.run(["bash", "-c", fn.group(0) + '\n_size_to_gb "$1"', "_", size],
                         capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


@pytest.mark.parametrize("size,gb", [
    ("15.59GB", 15), ("20GB", 20), ("1.2TB", 1200), ("910.2MB", 0), ("0B", 0), ("512kB", 0), ("", 0),
])
def test_docker_sizes_read_as_whole_gb(size, gb):
    assert _size_to_gb(size) == gb


def test_doctor_warns_above_the_threshold_and_names_the_daemon_gc():
    text = DOCTOR.read_text()
    assert re.search(r'\[\[ "\$cache_gb" -ge "\$BUILD_CACHE_WARN_GB" \]\]', text)
    assert "BUILD_CACHE_WARN_GB=${BUILD_CACHE_WARN_GB:-20}" in text
    assert 'builder' in text and 'defaultKeepStorage' in text


def test_prune_images_also_prunes_the_build_cache():
    mk = (ROOT / "Makefile").read_text()
    body = re.search(r"^prune-images:.*?(?=^\S)", mk, re.M | re.S)
    assert body, "prune-images target not found"
    assert 'docker builder prune -f --filter "until=$(BUILDER_PRUNE_UNTIL)"' in body.group(0)
    assert re.search(r"^BUILDER_PRUNE_UNTIL \?= 72h$", mk, re.M)
    assert re.search(r"^build:.*\n(?:\t.*\n)*\t@\$\(MAKE\) --no-print-directory prune-images", mk, re.M)
