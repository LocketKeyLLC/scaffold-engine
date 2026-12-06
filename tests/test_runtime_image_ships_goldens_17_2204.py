"""§17.2204 — the runtime image carries every golden set role→model learning reads.

The first live learning cycle (2026-12-05 22:08) failed 8 of 8 roles with "No such file …
tests/fixtures/*_goldens.json": the runtime stage of the Dockerfile copies no tests/, and
scripts/model_ab.py reads its goldens from there. A static check (ci-tier-0, host pytest, no
container — the test lane does not mount the Dockerfile): every golden file model_ab names is
on disk and matched by a COPY in the runtime stage.
"""
from __future__ import annotations

import fnmatch
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Host-only like §17.1998's image test: the container lane (CI unit tests) does not mount the Dockerfile; this runs
# for real in `make ci-tier-0`, which lists it.
pytestmark = pytest.mark.skipif(not (ROOT / "Dockerfile").exists(),
                                reason="host-only static gate — runs in `make ci-tier-0`, not the container lane")


def _runtime_copies() -> list[str]:
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    start = df.index(" AS runtime")
    stage = df[start:df.index("\nFROM ", start)]
    return [ln.split()[-2] for ln in stage.splitlines() if ln.startswith("COPY ") and "--from" not in ln]


def _goldens_model_ab_reads() -> set[str]:
    src = (ROOT / "scripts" / "model_ab.py").read_text(encoding="utf-8")
    assert '_FIXTURES = Path(__file__).resolve().parent.parent / "tests/fixtures"' in src, \
        "model_ab's golden location changed — update this test"
    names = set(re.findall(r'_FIXTURES\s*/\s*"([^"]+\.json)"', src))
    assert len(names) >= 4, names
    return {f"tests/fixtures/{n}" for n in names}


def _shipped(path: str, copies: list[str]) -> bool:
    for src in copies:
        if src.endswith("/") and path.startswith(src):
            return True
        if fnmatch.fnmatch(path, src):
            return True
    return False


def test_every_golden_set_is_in_the_runtime_image():
    copies = _runtime_copies()
    for path in sorted(_goldens_model_ab_reads()):
        assert (ROOT / path).exists(), path
        assert _shipped(path, copies), f"{path} is not copied into the runtime image"


def test_the_check_sees_a_missing_copy():
    """The matcher itself: without the goldens COPY, the codegen set is not shipped."""
    copies = [c for c in _runtime_copies() if "_goldens.json" not in c]
    assert not _shipped("tests/fixtures/codegen_goldens.json", copies)
    assert _shipped("tests/labs/x.py", copies)
