"""§17.2248 — split one pytest run into N disjoint shards: ``pytest -p tests.ci_shard --shard K/N``.

The CI unit lane (test.yml) ran the whole suite serially: 27 of its 30 minutes on 2026-12-06 (main 223bf170).
GitHub-hosted jobs run in parallel for free on a public repo, so the lane is a matrix of shards.

Each shard COLLECTS the same items (same command line, same checkout), then keeps only its own files. Assigning
whole files keeps module/class fixtures, and any order a file relies on, inside one process. The assignment is
greedy longest-first by the number of selected tests per file, so it is deterministic and the union of the shards
is exactly the unsharded selection — every selected item lands in exactly one shard.
"""
from __future__ import annotations

import pytest


def parse_shard(spec: str) -> tuple[int, int]:
    """``"K/N"`` → ``(K, N)`` with 1 <= K <= N."""
    try:
        k_s, n_s = spec.split("/", 1)
        k, n = int(k_s), int(n_s)
    except ValueError:
        raise pytest.UsageError(f"--shard wants K/N (e.g. 2/4), got {spec!r}") from None
    if not 1 <= k <= n:
        raise pytest.UsageError(f"--shard {spec}: K must be between 1 and N")
    return k, n


def assign_files(weights: dict[str, int], n: int) -> dict[str, int]:
    """file → shard index (1-based). Heaviest file first onto the lightest shard; ties broken by path and by the
    lowest shard index, so every shard computes the same map."""
    loads = [0] * n
    out: dict[str, int] = {}
    for path, w in sorted(weights.items(), key=lambda kv: (-kv[1], kv[0])):
        i = min(range(n), key=lambda j: (loads[j], j))
        out[path] = i + 1
        loads[i] += w
    return out


def _file_of(item) -> str:
    return item.nodeid.split("::", 1)[0]


def pytest_addoption(parser):
    parser.addoption("--shard", default=None, metavar="K/N",
                     help="§17.2248 — run only shard K of N (whole files, balanced by test count)")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    spec = config.getoption("--shard")
    if not spec:
        return
    k, n = parse_shard(spec)
    weights: dict[str, int] = {}
    for item in items:
        weights[_file_of(item)] = weights.get(_file_of(item), 0) + 1
    shard_of = assign_files(weights, n)
    keep = [it for it in items if shard_of[_file_of(it)] == k]
    drop = [it for it in items if shard_of[_file_of(it)] != k]
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep
