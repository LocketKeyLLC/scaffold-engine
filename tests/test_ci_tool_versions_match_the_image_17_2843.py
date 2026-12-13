"""§17.2843 — CI runs the interpreter and tool versions the images run.

Comments claimed parity that was not there: ci.yml's PYTHON_VERSION 3.14.7 ("match the runtime image") while
every Dockerfile ran python:3.14.10; CI's ast-grep-cli 0.45.3 / import-linter 2.15 while the dev image (which runs
test_ast_grep_rules) had 0.51.3 / 2.17; the smoke tier installed pytest 9.1.1 — the version the §17.585 CVE pin
moved off. The requirements files and the Dockerfile FROM line are the source; this gate (ci-tier-0) fails when an
inline version in a workflow disagrees with them.
"""
from __future__ import annotations

import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"
pytestmark = pytest.mark.skipif(not WF.is_dir() or not (ROOT / "Dockerfile").exists(),
                                reason="host-only: .github / Dockerfile not mounted")

_PIN = re.compile(r"(?<![\w.-])([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9][^\s\"';]*)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for f in ("requirements.txt", "requirements-dev.txt", "requirements-ci.txt", "requirements-torch.txt"):
        for line in (ROOT / f).read_text().splitlines():
            m = _PIN.match(line.split("#", 1)[0].strip())
            if m:
                pins[_norm(m.group(1))] = m.group(2)
    return pins


def _image_python() -> str:
    versions = set()
    for df in [ROOT / "Dockerfile", *sorted((ROOT / "docker").glob("*/Dockerfile"))]:
        versions |= set(re.findall(r"^FROM python:(\d+\.\d+\.\d+)-", df.read_text(), re.M))
    assert len(versions) == 1, f"the images disagree on python: {versions}"
    return versions.pop()


def _workflow_python_versions() -> list[tuple[str, str]]:
    out = []
    for wf in sorted(WF.glob("*.yml")):
        text = wf.read_text()
        out += [(wf.name, v) for v in re.findall(r"PYTHON_VERSION:\s*[\"']?(\d+\.\d+\.\d+)", text)]
        out += [(wf.name, v) for v in re.findall(r"python-version:\s*[\"'](\d+\.\d+\.\d+)[\"']", text)]
    return out


def _workflow_inline_pins() -> list[tuple[str, str, str]]:
    out = []
    for wf in sorted(WF.glob("*.yml")):
        for line in wf.read_text().splitlines():
            code = line.split("#", 1)[0]
            if "pip install" in code:
                out += [(wf.name, _norm(n), v) for n, v in _PIN.findall(code)]
    return out


def test_every_workflow_python_is_the_images_python():
    image = _image_python()
    found = _workflow_python_versions()
    assert found, "no workflow python version found — the parser went blind"
    bad = [f"{wf}: {v}" for wf, v in found if v != image]
    assert not bad, f"the images run python {image}; workflows pin: {bad}"


def test_every_inline_tool_pin_matches_its_requirements_pin():
    pins = _requirement_pins()
    found = _workflow_inline_pins()
    assert len(found) >= 3, found
    bad = [f"{wf}: {n}=={v} (requirements: {pins.get(n, 'unpinned')})" for wf, n, v in found if pins.get(n) != v]
    assert not bad, "inline workflow pins drifted from requirements*.txt:\n" + "\n".join(bad)


def test_the_drift_check_bites():
    assert _PIN.findall("pip install ast-grep-cli==0.45.3 import-linter==2.15 --upgrade") == [
        ("ast-grep-cli", "0.45.3"), ("import-linter", "2.15")]
    assert _norm("ast_grep.CLI") == "ast-grep-cli"
