"""§17.2846 — the CI image scan gates, and every accepted finding in .trivyignore expires.

The scan was report-only while the image carried 1 CRITICAL + ~45 HIGH (npm's bundled tree inside
nodejs-wheel-binaries, pip's vendored copies, a stale Debian base). Those are gone (npm tree removed, pip removed
from the runtime image, python base bumped); what remains accepted must be re-checked on a date.
"""
from __future__ import annotations

import datetime as dt
import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
IGNORE = ROOT / ".trivyignore"
pytestmark = pytest.mark.skipif(not IGNORE.exists(), reason=".trivyignore not mounted in this lane")
MAX_DAYS = 120


def entries(text: str) -> list[tuple[str, dt.date | None]]:
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"(\S+)(?:\s+exp:(\d{4}-\d{2}-\d{2}))?", line)
        assert m, f"unparseable .trivyignore line: {line!r}"
        out.append((m.group(1), dt.date.fromisoformat(m.group(2)) if m.group(2) else None))
    return out


def test_every_entry_expires_within_the_window():
    today = dt.date.today()
    found = entries(IGNORE.read_text())
    bad = [f"{vid} (exp {exp})" for vid, exp in found if exp is None or (exp - today).days > MAX_DAYS]
    assert not bad, f"each .trivyignore entry needs exp:YYYY-MM-DD at most {MAX_DAYS} days out: {bad}"


def test_the_parser_bites():
    assert entries("CVE-1 exp:2027-01-01\n# c\nCVE-2\n") == [("CVE-1", dt.date(2027, 1, 1)), ("CVE-2", None)]


def test_the_ci_scan_gates_with_this_file():
    wf = ROOT / ".github" / "workflows" / "test.yml"
    if not wf.exists():
        pytest.skip("host-only: .github not mounted")
    steps = yaml.safe_load(wf.read_text())["jobs"]["unit-tests"]["steps"]
    scan = next(s for s in steps if s.get("name") == "Trivy image scan")
    assert scan["with"]["trivyignores"] == ".trivyignore" and scan["with"]["ignore-unfixed"] is True
    gate = next(s for s in steps if str(s.get("name", "")).startswith("Trivy gate"))
    assert "raise SystemExit" in gate["run"] and "continue-on-error" not in gate


def test_the_images_drop_npm_and_the_runtime_drops_pip():
    df = (ROOT / "Dockerfile").read_text()
    assert "nodejs_wheel/lib/node_modules/npm" in df
    runtime = df[df.index("AS runtime"):df.index("AS dev")]
    assert "pip uninstall -y pip" in runtime and "/usr/local/bin/python3 -m pip uninstall -y pip" in runtime
