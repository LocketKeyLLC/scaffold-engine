"""§17.2839 — CI's supply chain is pinned: every action by commit SHA, every fetched binary by sha256, every
workflow's token read-only unless a job asks for more.

trivy-action's tags were force-pushed to malware (§17.584, CVE-2026-33634); after that only it and
free-disk-space were SHA-pinned, and the oasdiff / hadolint / oss-cad-suite downloads were never checked.
Dependabot's github-actions ecosystem keeps SHA pins (with their `# vX.Y.Z` comment) current.
"""
from __future__ import annotations

import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"
pytestmark = pytest.mark.skipif(not WF.is_dir() or not (ROOT / "docker").is_dir(),
                                reason="host-only: .github / docker not mounted")

USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)(.*)$", re.M)


def _workflows() -> list[pathlib.Path]:
    found = sorted(WF.glob("*.yml")) + sorted(WF.glob("*.yaml"))
    assert len(found) >= 5, found
    return found


def test_every_action_is_pinned_to_a_commit_sha_with_its_version():
    bad = []
    for wf in _workflows():
        for ref, rest in USES.findall(wf.read_text()):
            if ref.startswith("./") or ref.startswith("docker://"):
                continue
            if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref) or not re.search(r"#\s*v\d", rest):
                bad.append(f"{wf.name}: {ref}{rest}")
    assert not bad, "pin each action to a full commit SHA with a '# vX.Y.Z' comment:\n" + "\n".join(bad)


def test_the_sha_check_bites_on_a_tag():
    sample = "      - uses: actions/checkout@v7\n      - uses: a/b@" + "0" * 40 + "  # v1.2.3\n"
    refs = USES.findall(sample)
    assert [bool(re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", r)) for r, _ in refs] == [False, True]


def test_every_workflow_token_is_read_only_by_default():
    for wf in _workflows():
        doc = yaml.safe_load(wf.read_text())
        assert doc.get("permissions") == {"contents": "read"}, f"{wf.name}: top-level permissions"
        for key, job in doc["jobs"].items():
            perms = job.get("permissions") or {}
            if perms.get("packages") == "write":
                # §17.3061 — the release workflow pushes the released image; it runs on a v* tag push and nothing else
                assert wf.name in ("build-ci-image.yml", "release.yml"), f"{wf.name}:{key} may not push packages"
                if wf.name == "release.yml":
                    assert doc.get("on", doc.get(True)) == {"push": {"tags": ["v*"]}}, "release.yml must be tag-only"


def test_every_downloaded_binary_is_checksummed():
    """A curl/wget that saves or unpacks a release asset is followed by a sha256sum -c of it."""
    bad = []
    files = _workflows() + sorted(ROOT.glob("Dockerfile")) + sorted((ROOT / "docker").glob("*/Dockerfile"))
    for f in files:
        text = f.read_text()
        for m in re.finditer(r"\b(?:curl|wget)\b[^\n]*(?:\\\n[^\n]*)*", text):
            cmd = m.group(0)
            if "releases/download" not in cmd and "-o /" not in cmd and "| tar" not in cmd:
                continue
            window = text[m.end(): m.end() + 600]
            if "| tar" in cmd or "sha256sum -c" not in window:
                bad.append(f"{f.relative_to(ROOT)}: {cmd.splitlines()[0].strip()}")
    assert not bad, "verify each download with a committed sha256 (sha256sum -c) before using it:\n" + "\n".join(bad)


def test_symbiyosys_fails_on_an_http_error():
    text = (ROOT / "docker" / "symbiyosys" / "Dockerfile").read_text()
    assert "curl -fsSL" in text and "curl -sSL" not in text
