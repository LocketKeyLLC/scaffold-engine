"""§17.2844 — the build context never carries the .env backups, the database dumps or local state.

.dockerignore excluded `.env` but not `.env.bak.*`, `.backups/` (pg dumps, 802 MB), `.claude/` (1.4 GB) or
`.cache/`. Every COPY is explicit today, so nothing leaked — but a future `COPY . .` or the legacy builder would
have shipped them. This gate evaluates the patterns the way Docker does (last match wins, `!` re-includes) over
real-shaped paths, and refuses a whole-context COPY in any Dockerfile.
"""
from __future__ import annotations

import fnmatch
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (ROOT / ".dockerignore").exists() or not (ROOT / "Dockerfile").exists(),
                                reason="host-only: .dockerignore / Dockerfile not mounted")


def _patterns() -> list[str]:
    return [ln.strip() for ln in (ROOT / ".dockerignore").read_text().splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


def _match(pattern: str, path: str) -> bool:
    pattern = pattern.rstrip("/")
    parts = path.split("/")
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]       # a dir pattern excludes its subtree
    if pattern.startswith("**/"):
        tail = pattern[3:]
        return any(fnmatch.fnmatch(p.split("/")[-1], tail) or fnmatch.fnmatch(p, tail) for p in prefixes)
    return any(fnmatch.fnmatch(p, pattern) for p in prefixes)


def excluded(path: str, patterns: list[str] | None = None) -> bool:
    """Docker semantics: the LAST matching pattern decides; a `!` pattern re-includes."""
    verdict = False
    for pat in patterns if patterns is not None else _patterns():
        neg = pat.startswith("!")
        if _match(pat[1:] if neg else pat, path):
            verdict = not neg
    return verdict


@pytest.mark.parametrize("path", [
    ".env", ".env.bak.20261016-203815", ".env.local", ".backups/predeploy/scaffold_engine-20261212.dump",
    ".claude/worktrees/agent-x/app/main.py", ".cache/huggingface/x", ".profiles/audit.md", "internal/notes.md",
    "mutants/app/x.py", "db.dump", "prod.sql.gz", "app/__pycache__/main.cpython-314.pyc", ".git/HEAD",
])
def test_secrets_dumps_and_local_state_are_excluded(path):
    assert excluded(path), path


@pytest.mark.parametrize("path", [
    ".env.example", "app/main.py", "requirements.lock", "docker/rehearsal/package-lock.json", "tests/labs/x.py",
])
def test_what_the_images_copy_stays_in(path):
    assert not excluded(path), path


def test_the_negation_order_bites():
    assert excluded(".env.example", [".env*"])
    assert not excluded(".env.example", [".env*", "!.env.example"])
    assert excluded(".env.example", ["!.env.example", ".env*"])


def test_no_dockerfile_copies_the_whole_context():
    for df in [ROOT / "Dockerfile", *sorted((ROOT / "docker").glob("*/Dockerfile"))]:
        bad = re.findall(r"^(?:COPY|ADD)(?:\s+--\S+)*\s+\.\s+\S+\s*$", df.read_text(), re.M)
        assert not bad, f"{df.relative_to(ROOT)}: whole-context COPY {bad}"
