"""§17.2836 — every pinned image in the repo has an updater.

.github/dependabot.yml claimed its "docker" block kept the docker-compose.yml digests current. The docker
ecosystem reads Dockerfiles only: no dependabot commit ever touched docker-compose.yml, and the postgres/redis
digests sat on their 2026-04-28 values. docker/rehearsal (FROM node:20, EOL) was in no list at all. This gate
derives the directories from the tree, so a new sidecar or compose file cannot be forgotten.

Runs in ci-tier-0 (host) and in the unit lanes (.github and docker/ are mounted there since §17.2835).
"""
from __future__ import annotations

import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEPENDABOT = ROOT / ".github" / "dependabot.yml"
pytestmark = pytest.mark.skipif(not DEPENDABOT.exists() or not (ROOT / "docker").is_dir(),
                                reason="host-only: .github / docker not mounted")


def _dirs(ecosystem: str) -> set[str]:
    cfg = yaml.safe_load(DEPENDABOT.read_text())
    out: set[str] = set()
    for u in cfg["updates"]:
        if u["package-ecosystem"] == ecosystem:
            out.update([u["directory"]] if "directory" in u else u.get("directories", []))
    return {d.rstrip("/") or "/" for d in out}


def _rel(path: pathlib.Path) -> str:
    rel = path.parent.relative_to(ROOT).as_posix()
    return "/" if rel == "." else "/" + rel


def _dockerfile_dirs() -> set[str]:
    found = {_rel(p) for p in ROOT.glob("Dockerfile")}
    found |= {_rel(p) for p in (ROOT / "docker").glob("*/Dockerfile")}
    return found


def _compose_dirs() -> set[str]:
    return {_rel(p) for p in ROOT.glob("docker-compose*.yml")}


def _npm_dirs() -> set[str]:
    return {_rel(p) for p in (ROOT / "docker").glob("*/package.json")}


def test_the_tree_has_what_this_gate_reads():
    """A glob that matched nothing would make every check below vacuous."""
    assert {"/", "/docker/coderunner", "/docker/rehearsal"} <= _dockerfile_dirs()
    assert _compose_dirs() == {"/"}


def test_every_dockerfile_directory_is_in_the_docker_ecosystem():
    missing = sorted(_dockerfile_dirs() - _dirs("docker"))
    assert not missing, f"Dockerfiles with no base-image updater: {missing} — add them to dependabot.yml"


def test_the_compose_digests_have_their_own_updater():
    missing = sorted(_compose_dirs() - _dirs("docker-compose"))
    assert not missing, (f"compose files with no digest updater: {missing} — the 'docker' ecosystem does NOT "
                         "read docker-compose*.yml; add a 'docker-compose' block")


def test_every_npm_manifest_has_an_updater():
    missing = sorted(_npm_dirs() - _dirs("npm"))
    assert not missing, f"package.json with no npm updater: {missing}"


def test_the_header_no_longer_claims_the_docker_block_reads_compose():
    text = DEPENDABOT.read_text()
    assert "Dockerfile + docker-compose.yml digest pins" not in text
