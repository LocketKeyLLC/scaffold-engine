"""§17.2248 — the CI unit lane runs as N disjoint shards, once per commit.

1. tests/ci_shard.py: every selected test lands in exactly ONE shard (the union is the unsharded run), whole files
   stay together, and the split is balanced and deterministic.
2. test.yml / ci.yml: the shard count agrees everywhere it is written, the coverage gate is applied to the
   combined data of all shards, and no job runs twice for one commit (push + same-repo pull_request).
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

import pytest

from tests.ci_shard import assign_files, parse_shard

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"


# ── 1. the plugin ────────────────────────────────────────────────────────────

def test_assign_files_is_a_balanced_partition():
    weights = {f"tests/test_{i:02d}.py": w for i, w in enumerate([120, 3, 40, 40, 7, 1, 90, 15, 15, 60, 2, 33])}
    for n in (1, 2, 3, 4, 5):
        shard_of = assign_files(weights, n)
        assert set(shard_of) == set(weights)                          # every file has exactly one shard
        assert set(shard_of.values()) <= set(range(1, n + 1))
        loads = [sum(w for f, w in weights.items() if shard_of[f] == k) for k in range(1, n + 1)]
        assert sum(loads) == sum(weights.values())
        # greedy longest-first: no shard exceeds the ideal by more than the heaviest file
        assert max(loads) - sum(loads) / n <= max(weights.values())
    assert assign_files(weights, 4) == assign_files(dict(reversed(list(weights.items()))), 4)   # order-free


def test_assign_files_balances_better_than_round_robin():
    """The point of weighting: the heavy files must not pile onto one shard."""
    weights = {"a": 100, "b": 100, "c": 100, "d": 100, "e": 1, "f": 1, "g": 1, "h": 1}
    loads = [sum(w for f, w in weights.items() if assign_files(weights, 4)[f] == k) for k in range(1, 5)]
    assert loads == [101, 101, 101, 101]


@pytest.mark.parametrize("bad", ["0/4", "5/4", "x/4", "2", "2/0"])
def test_parse_shard_refuses_nonsense(bad):
    with pytest.raises(pytest.UsageError):
        parse_shard(bad)


def _collect(tmp: pathlib.Path, *extra: str) -> list[str]:
    env = {**os.environ, "PYTHONPATH": f"{ROOT}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
         "--rootdir", str(tmp), "-c", os.devnull, *extra, str(tmp)],
        capture_output=True, text=True, env=env, cwd=tmp, timeout=120,
    )
    assert out.returncode in (0, 5), out.stdout + out.stderr       # 5 = this shard selected nothing
    return [ln for ln in out.stdout.splitlines() if "::" in ln]


def test_the_shards_of_a_real_collection_are_disjoint_and_complete(tmp_path):
    """Through pytest itself: N shard runs of one command line collect exactly the unsharded items, once each,
    with -m deselection applied first (a deselected test is in no shard)."""
    for i, n_tests in enumerate([5, 1, 3, 8, 2, 2, 6]):
        body = "import pytest\n" + "".join(
            f"def test_{j}():\n    pass\n" if j % 4 else f"@pytest.mark.slow\ndef test_{j}():\n    pass\n"
            for j in range(n_tests))
        (tmp_path / f"test_mod{i}.py").write_text(body)
    sel = ("-m", "not slow", "-o", "markers=slow")
    whole = _collect(tmp_path, *sel)
    assert len(whole) == sum(n - (n + 3) // 4 for n in [5, 1, 3, 8, 2, 2, 6])
    shards = [_collect(tmp_path, *sel, "-p", "tests.ci_shard", "--shard", f"{k}/3") for k in (1, 2, 3)]
    flat = [t for s in shards for t in s]
    assert sorted(flat) == sorted(whole), "the shards together must be the unsharded run, each test once"
    for s in shards:
        assert s, "every shard got work"
    files = [{t.split("::")[0] for t in s} for s in shards]
    assert not (files[0] & files[1] or files[0] & files[2] or files[1] & files[2]), "a file was split"


# ── 2. the workflows ─────────────────────────────────────────────────────────

_needs_wf = pytest.mark.skipif(not (WF / "test.yml").exists() or not (WF / "ci.yml").exists(),
                               reason="workflows not available in this lane")


def _jobs(name: str) -> dict:
    import yaml
    return yaml.safe_load((WF / name).read_text())["jobs"]


@_needs_wf
def test_the_shard_count_agrees_everywhere():
    jobs = _jobs("test.yml")
    shards = jobs["unit-tests"]["strategy"]["matrix"]["shard"]
    n = len(shards)
    assert n >= 2 and shards == list(range(1, n + 1))
    assert jobs["unit-tests"]["strategy"].get("fail-fast") is False   # one red shard must not hide the others
    steps = jobs["unit-tests"]["steps"]
    run = next(st["run"] for st in steps if st.get("name") == "Run unit tests + coverage gate")
    assert f"--shard ${{{{ matrix.shard }}}}/{n}" in run and "-p tests.ci_shard" in run
    assert "--cov-fail-under" not in run, "a shard alone covers a fraction of app/ — the gate is on the combine"
    assert f"/{n} (no live services)" in jobs["unit-tests"]["name"]
    cov = jobs["unit-coverage"]
    assert cov["needs"] == "unit-tests"
    combine = next(st["run"] for st in cov["steps"] if "coverage combine" in str(st.get("run", "")))
    assert f'[ "$n" -eq {n} ]' in combine and "--fail-under=${{ env.COVERAGE_MIN }}" in combine


@_needs_wf
def test_the_one_off_lanes_run_in_exactly_one_shard():
    steps = _jobs("test.yml")["unit-tests"]["steps"]
    for name in ("Integration lane (tests/integration/*_db, Postgres only)",
                 "Pipelines lane (test_scaffold_router_*, --noconftest)", "CLI suite (cli/tests)",
                 "SDK suite (sdk/tests)", "Trivy image scan",
                 "Trivy gate — HIGH/CRITICAL, fixable, not in .trivyignore (§17.2846)"):
        st = next(s for s in steps if s.get("name") == name)
        assert "matrix.shard == 1" in str(st.get("if")), name


@_needs_wf
def test_no_job_runs_twice_for_one_commit():
    """§17.2838 — one run per commit by TRIGGER, not by a job-level skip: push runs main only, a branch runs as its
    pull_request (the merge ref). §17.2248's same-repo PR skip is gone — a skipped required check passes."""
    import yaml
    checked = 0
    for wf in ("test.yml", "ci.yml"):
        doc = yaml.safe_load((WF / wf).read_text())
        on = doc.get("on") or doc.get(True)
        assert (on.get("push") or {}).get("branches") == ["main"], wf
        for key, job in doc["jobs"].items():
            assert "head.repo.full_name" not in str(job.get("if", "")), f"{wf}:{key} skips the PR run"
            checked += 1
    assert checked >= 5


@_needs_wf
def test_the_coverage_combine_maps_the_container_paths():
    text = (ROOT / "pyproject.toml").read_text()
    m = re.search(r"^\[tool\.coverage\.paths\]\nsource = \[(.*)\]$", text, re.M)
    assert m and '"app/"' in m.group(1) and '"/code/app/"' in m.group(1)
