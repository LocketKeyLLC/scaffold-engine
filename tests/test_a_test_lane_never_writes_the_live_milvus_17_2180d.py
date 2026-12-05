"""§17.2180d — a test lane never writes the live Milvus.

2026-12-04 23:06:42Z: a test module imported scripts/create_toon_v2.py, whose module body (on main) dropped and
recreated `toon_v2` -- with the live .env, on the live Milvus (5,245 rows, restored from binlogs minus 99). The
§17.2082 write guard was installed by an autouse fixture, i.e. AFTER collection, when module imports run.

Each guard is shown to bite:
  1. conftest refuses to start when MILVUS_URI resolves to the live engine's Milvus (opt-in for integration lanes);
  2. the corpus write guard is in place from conftest IMPORT, so a write in a module body is refused at collection;
  3. under the guard, reads pass and drop/create/insert/upsert/delete/bulk import are refused (client, ORM, utility);
  4. the Makefile's unit lanes run on a dead MILVUS_URI and only the integration lanes opt in.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

import pytest

from tests import _live_write_guard as g

ROOT = pathlib.Path(__file__).parents[1]


# ── 1. the live-Milvus refusal ───────────────────────────────────────────────

@pytest.mark.parametrize("uri,resolves,answers,refused", [
    ("http://milvus-standalone:19530", True, False, True),      # the engine's service, resolvable: live
    ("milvus-standalone:19530", True, False, True),
    ("http://milvus-standalone:19530", False, False, False),    # a cloud runner: the name resolves nowhere
    ("http://127.0.0.1:19530", True, True, True),               # the live Milvus published on the host
    ("http://localhost:19530", True, False, False),             # a container's own loopback: nothing there
    ("http://127.0.0.1:9", True, True, False),                  # the lanes' dead address
    ("http://throwaway-milvus:19530", True, True, False),
])
def test_the_live_milvus_is_recognised(monkeypatch, uri, resolves, answers, refused):
    monkeypatch.delenv("SCAFFOLD_ALLOW_LIVE_MILVUS", raising=False)
    monkeypatch.setenv("MILVUS_URI", uri)
    why = g.explain_live_milvus(probe=lambda h, p: answers, resolves=resolves)
    assert bool(why) is refused, (uri, why)
    if refused:
        assert "REFUSING TO RUN" in why and "SCAFFOLD_ALLOW_LIVE_MILVUS=1" in why


def test_an_unset_milvus_uri_is_the_default_service_name(monkeypatch):
    monkeypatch.delenv("SCAFFOLD_ALLOW_LIVE_MILVUS", raising=False)
    monkeypatch.delenv("MILVUS_URI", raising=False)
    assert g.explain_live_milvus(resolves=True)
    from app.config import Settings
    assert Settings.model_fields["milvus_uri"].default == g.DEFAULT_MILVUS_URI


def test_the_integration_opt_in_allows_reading_it(monkeypatch):
    monkeypatch.setenv("MILVUS_URI", "http://milvus-standalone:19530")
    monkeypatch.setenv("SCAFFOLD_ALLOW_LIVE_MILVUS", "1")
    assert g.explain_live_milvus(resolves=True) is None


def _lane_env(**kw) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "SCAFFOLD_ALLOW_LIVE_MILVUS"}
    env.update(kw)
    return env


def test_conftest_refuses_a_lane_on_the_live_milvus(tmp_path):
    """The real conftest, in a real pytest: it exits 3 before any test runs (nothing is collected)."""
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
                        "--collect-only", "tests/test_a_test_lane_never_writes_the_live_milvus_17_2180d.py"],
                       cwd=ROOT, capture_output=True, text=True, timeout=120,
                       env=_lane_env(MILVUS_URI="http://milvus-standalone:19530"),
                       ) if g.targets_live_milvus("http://milvus-standalone:19530") else None
    if r is None:
        pytest.skip("milvus-standalone does not resolve here: nothing live to refuse")
    assert r.returncode != 0, (r.stdout[-500:], r.stderr[-500:])     # pytest.exit at conftest import: 3 or 4
    assert "collected" not in r.stdout                                   # nothing was collected, let alone run
    assert "REFUSING TO RUN" in r.stdout + r.stderr and "§17.2180d" in r.stdout + r.stderr


# ── 2. the write guard is there before collection ────────────────────────────

def test_a_write_in_a_module_body_is_refused_when_conftest_is_merely_imported():
    """No fixture runs here: only `import tests.conftest`, then what create_toon_v2.py's module body did."""
    code = ("import tests.conftest\n"
            "from pymilvus import MilvusClient\n"
            "from tests._live_write_guard import LiveCorpusWriteBlocked\n"
            "for call in (lambda: MilvusClient.drop_collection(None, 'toon_v2'),\n"
            "             lambda: MilvusClient.create_collection(None, collection_name='toon_v2')):\n"
            "    try:\n"
            "        call()\n"
            "    except LiveCorpusWriteBlocked as e:\n"
            "        print('BLOCKED', 'toon_v2' in str(e))\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120,
                       env=_lane_env(MILVUS_URI="http://127.0.0.1:9"))
    assert r.stdout.split("\n").count("BLOCKED True") == 2, (r.stdout[-400:], r.stderr[-800:])


def test_conftest_installs_the_guard_at_import_not_only_in_a_fixture():
    src = (ROOT / "tests/conftest.py").read_text()
    top = src[:src.index("import app  #")]
    assert "_db_guard.install_corpus_guard()" in top and "_db_guard.explain_live_milvus()" in top


# ── 3. reads pass, writes are refused ────────────────────────────────────────

WRITES = ["drop_collection", "create_collection", "insert", "upsert", "delete", "truncate_collection",
          "rename_collection", "create_index"]
READS = ["query", "search", "get", "describe_collection", "has_collection", "list_collections",
         "get_collection_stats", "load_collection", "hybrid_search"]


def test_the_client_writes_are_wrapped_and_its_reads_are_not():
    g.install_corpus_guard()
    from pymilvus import MilvusClient
    wrapped = {n for n in dir(MilvusClient) if getattr(getattr(MilvusClient, n, None), "__corpus_guard__", False)}
    assert set(WRITES) <= wrapped, set(WRITES) - wrapped
    assert not (set(READS) & wrapped), set(READS) & wrapped


def test_the_orm_and_utility_writes_and_the_bulk_import_are_refused():
    g.install_corpus_guard()
    import pymilvus
    from pymilvus import utility
    for name in ("drop_collection", "do_bulk_insert", "rename_collection"):
        with pytest.raises(g.LiveCorpusWriteBlocked):
            getattr(utility, name)("toon_v2")
    assert not getattr(utility.has_collection, "__corpus_guard__", False)
    for name in ("drop", "insert", "upsert", "delete"):
        assert getattr(getattr(pymilvus.Collection, name), "__corpus_guard__", False), name
    for name in ("query", "search"):
        assert not getattr(getattr(pymilvus.Collection, name), "__corpus_guard__", False), name
    g.take_corpus_write_attempts()            # the attempts above were this test's own


# ── 4. the Makefile lanes ────────────────────────────────────────────────────

def test_the_unit_lanes_run_on_a_dead_milvus_and_only_integration_opts_in():
    mk = (ROOT / "Makefile").read_text()
    dead = re.search(r"^DEAD_MILVUS_URI := (\S+)$", mk, re.M).group(1)
    assert not g.targets_live_milvus(dead, probe=lambda h, p: True, resolves=True)
    assert "_TEST_RUN = $(_TEST_RUN_PRE) -e MILVUS_URI=$(DEAD_MILVUS_URI) -e REDIS_URL=$(DEAD_REDIS_URL) scaffold-engine:dev" in mk
    assert "-e MILVUS_URI=$(DEAD_MILVUS_URI) -w /code" in mk                         # THROWAWAY_DEV
    for target in ("test", "test-pipelines", "test-cli", "test-sdk", "agent"):
        recipe = re.search(rf"^{re.escape(target)}:.*\n((?:\t.*\n)+)", mk, re.M).group(1)
        assert "$(_TEST_RUN) " in recipe and "SCAFFOLD_ALLOW_LIVE_MILVUS" not in recipe, target
    opted = [ln for ln in mk.splitlines() if "SCAFFOLD_ALLOW_LIVE_MILVUS=1" in ln and not ln.startswith("#")]
    assert opted and all("integration" in ln or "ITEST_LOG_DIR" in ln for ln in opted), opted
    assert not [ln for ln in mk.splitlines() if "$(_TEST_RUN_PRE)" in ln and "pytest" in ln
                and "SCAFFOLD_ALLOW_LIVE_MILVUS=1" not in ln and "MILVUS_URI=" not in ln]


def test_create_toon_v2_does_nothing_on_import():
    import ast
    tree = ast.parse((ROOT / "scripts/create_toon_v2.py").read_text())
    calls = [n for stmt in tree.body if not isinstance(stmt, (ast.FunctionDef, ast.If, ast.ImportFrom, ast.Import))
             for n in ast.walk(stmt) if isinstance(n, ast.Call)]
    assert calls == []
