"""§17.3060 — the image carries the commit it was built from, end to end.

Host-only (runs in `make ci-tier-0`): it reads the Dockerfile and docker-compose.yml and runs
scripts/engine_version.sh against a scratch repository. The app half (Settings → /health, /auth/whoami) is
tests/test_engine_identity_17_3060.py; the deploy/smoke half is in tests/test_deploy_and_smoke_17_3000.py."""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "engine_version.sh"
BASH = shutil.which("bash") or "/bin/bash"
GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(not (ROOT / "Dockerfile").exists(),
                                reason="host-only static gate — runs in `make ci-tier-0`")


def _stage(text: str, name: str) -> str:
    start = re.search(rf"^FROM \S+ AS {name}$", text, re.M)
    assert start, name
    nxt = re.search(r"^FROM ", text[start.end():], re.M)
    return text[start.start(): start.end() + nxt.start()] if nxt else text[start.start():]


def test_the_runtime_stage_bakes_the_version_last_so_the_cache_is_kept():
    stage = _stage((ROOT / "Dockerfile").read_text(), "runtime")
    lines = [ln for ln in stage.splitlines() if ln and not ln.startswith("#")]
    arg_at = next(i for i, ln in enumerate(lines) if ln.startswith("ARG ENGINE_COMMIT"))
    assert any(ln.startswith("ARG ENGINE_VERSION") for ln in lines[arg_at:])
    # every layer that carries weight (RUN / COPY) comes BEFORE the args: a new commit rebuilds only metadata
    assert not [ln for ln in lines[arg_at:] if ln.split()[0] in ("RUN", "COPY", "ADD")]
    tail = "\n".join(lines[arg_at:])
    assert re.search(r'ENGINE_COMMIT="\$\{ENGINE_COMMIT\}"', tail) and re.search(r'ENGINE_VERSION="\$\{ENGINE_VERSION\}"', tail)
    for label, var in (("revision", "ENGINE_COMMIT"), ("version", "ENGINE_VERSION")):
        assert f'org.opencontainers.image.{label}="${{{var}}}"' in tail, label
    assert 'org.opencontainers.image.source="https://github.com/LocketKeyLLC/scaffold-engine"' in tail


def test_compose_passes_the_version_as_build_args_and_never_as_runtime_env():
    svc = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["scaffold-orchestrator"]
    args = svc["build"]["args"]
    assert args["ENGINE_COMMIT"] == "${ENGINE_COMMIT:-}" and args["ENGINE_VERSION"] == "${ENGINE_VERSION:-}"
    # an `environment:` entry would blank the image's value whenever `up` runs without the shell var
    env = svc.get("environment") or {}
    names = set(env) if isinstance(env, dict) else {e.split("=", 1)[0] for e in env}
    assert not names & {"ENGINE_COMMIT", "ENGINE_VERSION"}


def test_make_build_passes_the_version_to_the_orchestrator_build():
    mk = (ROOT / "Makefile").read_text()
    assert re.search(r"^ENGINE_VERSION_ENV = ENGINE_COMMIT=\"\$\$\(bash scripts/engine_version\.sh commit\)\"", mk, re.M)
    build = mk[mk.index("\nbuild:"):]
    build = build[: build.index("\n\n")]
    assert "$(ENGINE_VERSION_ENV) $(COMPOSE) up -d --build $(CONTAINER)" in build


#: a hook (pre-push runs this file) exports GIT_DIR & co.; the scratch repository must not inherit them
_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _run(*args: str, repo: pathlib.Path, **extra: str) -> subprocess.CompletedProcess:
    env = {**_ENV, "ENGINE_VERSION_REPO": str(repo), **extra}
    return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True, env=env,  # noqa: S603
                          timeout=30)


def _git(repo: pathlib.Path, *args: str) -> str:
    assert GIT
    return subprocess.run([GIT, "-C", str(repo), *args], capture_output=True, text=True, check=True,  # noqa: S603
                          env={**_ENV, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.invalid"}).stdout.strip()


@pytest.mark.skipif(GIT is None, reason="needs git")
def test_engine_version_reads_the_commit_and_marks_a_dirty_tree(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "tag", "v1.2.3")
    sha = _git(repo, "rev-parse", "HEAD")

    assert _run("commit", repo=repo).stdout.strip() == sha
    assert _run("version", repo=repo).stdout.strip() == "v1.2.3"
    # an untracked file does not make the tree dirty (the `describe --dirty` rule)
    (repo / "new.txt").write_text("x\n")
    assert _run("commit", repo=repo).stdout.strip() == sha
    # a changed tracked file does
    (repo / "a.txt").write_text("two\n")
    assert _run("commit", repo=repo).stdout.strip() == f"{sha}-dirty"
    assert _run("version", repo=repo).stdout.strip() == "v1.2.3-dirty"
    both = _run(repo=repo).stdout.splitlines()
    assert both == [f"ENGINE_COMMIT={sha}-dirty", "ENGINE_VERSION=v1.2.3-dirty"]
    # a GIT_DIR inherited from a hook does not redirect the script to that repository
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert _run("commit", repo=elsewhere, GIT_DIR=str(repo / ".git")).stdout == ""


def test_engine_version_outside_a_repository_prints_nothing_and_succeeds(tmp_path):
    for what in ("commit", "version"):
        r = _run(what, repo=tmp_path)
        assert r.returncode == 0 and r.stdout == "", (what, r.stdout, r.stderr)
    assert _run("bogus", repo=tmp_path).returncode == 2
