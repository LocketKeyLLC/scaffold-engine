"""§17.3540 — scripts/ollama_parity.py: the before/after reading for a host Ollama upgrade.

``compare`` is pure (two readings in, failures and notes out), so each gate is proved here on readings shaped like the
live ones: many vectors, one of them changed, and the gate must name exactly that one.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import math
import pathlib
import random

import pytest

_spec = importlib.util.spec_from_file_location("ollama_parity", pathlib.Path("scripts/ollama_parity.py"))
op = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(op)


def _unit(rng: random.Random, n: int = 512) -> list[float]:
    v = [rng.gauss(0, 1) for _ in range(n)]
    s = math.sqrt(sum(x * x for x in v))
    return [x / s for x in v]


def _reading(seed: int = 7, n_queries: int = 6, n_rows: int = 8) -> dict:
    rng = random.Random(seed)
    return {
        "format": op.FORMAT,
        "daemon": {"version": "0.17.5", "embedder": "nomic-embed-text", "embedder_digest": "sha256:aaa",
                   "embed_context_tokens": 2048},
        "raw_dim": 768,
        "corpus_rows": 11170,
        "queries": [{"query": f"q{i}", "domain": "eng", "vector": _unit(rng),
                     "top10": [f"e{i}-{k}" for k in range(10)]} for i in range(n_queries)]
        + [{"query": "spec q", "domain": "spec", "vector": _unit(rng), "top10": ["only-one"]}],
        "rows": [{"entry_id": f"r{i}", "text": f"t{i}", "text_sha": "x", "vector": _unit(rng), "stored_cosine": 1.0}
                 for i in range(n_rows)],
        "tool_smoke": {"a:cloud": {"tries": 3, "native": 3, "errors": [], "latency_ms": []},
                       "b:cloud": {"tries": 3, "native": 2, "errors": [], "latency_ms": []}},
    }


def _cmp(before, after):
    return op.compare(before, after, min_cosine=0.9999, min_overlap=0.9)


def test_identical_readings_are_parity_and_a_one_row_partition_overlaps_fully():
    before = _reading()
    fails, notes = _cmp(before, copy.deepcopy(before))
    assert fails == []
    assert any("overlap: mean 1.000, min 1.0" in n for n in notes), notes


def test_one_drifted_query_vector_among_many_is_named():
    before = _reading()
    after = copy.deepcopy(before)
    v = after["queries"][3]["vector"]
    rng = random.Random(1)
    after["queries"][3]["vector"] = [x + rng.gauss(0, 0.01) for x in v]   # cosine ≈ 0.97
    fails, _ = _cmp(before, after)
    assert len(fails) == 1 and "queries: 'q3' cosine" in fails[0], fails


def test_a_vector_within_float_noise_passes():
    before = _reading()
    after = copy.deepcopy(before)
    after["rows"][5]["vector"] = [x * (1 + 1e-7) for x in after["rows"][5]["vector"]]
    assert _cmp(before, after)[0] == []


def test_one_drifted_row_and_its_stored_vector_regression_are_both_named():
    before = _reading()
    after = copy.deepcopy(before)
    after["rows"][6]["vector"] = _unit(random.Random(99))
    after["rows"][6]["stored_cosine"] = 0.12
    fails, _ = _cmp(before, after)
    assert any("rows: 'r6' cosine" in f for f in fails), fails
    assert any("r6 reproduced its stored corpus vector before" in f for f in fails), fails
    assert not any("r5" in f or "r7" in f for f in fails)


def test_a_row_already_off_its_stored_vector_is_a_note_not_a_failure():
    before = _reading()
    before["rows"][2]["stored_cosine"] = 0.9
    after = copy.deepcopy(before)
    fails, notes = _cmp(before, after)
    assert fails == []
    assert any("already off their stored vector in the baseline: 1/8" in n for n in notes)


@pytest.mark.parametrize("key,value,needle", [
    ("embedder_digest", "sha256:bbb", "embedder digest changed"),
    ("embed_context_tokens", 8192, "embedder context changed"),
    ("embedder", "other-embed", "embedder changed"),
])
def test_a_daemon_side_change_fails(key, value, needle):
    before = _reading()
    after = copy.deepcopy(before)
    after["daemon"][key] = value
    fails, _ = _cmp(before, after)
    assert any(needle in f for f in fails), fails


def test_a_version_change_alone_is_not_a_failure():
    before = _reading()
    after = copy.deepcopy(before)
    after["daemon"]["version"] = "0.40.25"
    fails, notes = _cmp(before, after)
    assert fails == [] and "daemon 0.17.5 -> 0.40.25" in notes


def test_raw_dimension_change_fails():
    before = _reading()
    after = copy.deepcopy(before)
    after["raw_dim"] = 1024
    assert any("raw vector size changed" in f for f in _cmp(before, after)[0])


def test_a_model_that_lost_native_tool_calls_fails_and_fewer_successes_do_not():
    before = _reading()
    after = copy.deepcopy(before)
    after["tool_smoke"]["a:cloud"]["native"] = 0
    after["tool_smoke"]["a:cloud"]["errors"] = ["HTTP 500: boom"]
    after["tool_smoke"]["b:cloud"]["native"] = 1
    fails, _ = _cmp(before, after)
    assert len(fails) == 1 and "a:cloud returned native tool calls before and none now" in fails[0], fails


def test_search_overlap_drop_fails_only_while_the_corpus_is_unchanged():
    before = _reading()
    after = copy.deepcopy(before)
    for q in after["queries"][:4]:
        q["top10"] = [f"other-{k}" for k in range(10)]
    assert any("golden top-10 overlap" in f for f in _cmp(before, after)[0])
    after["corpus_rows"] = 11171
    fails, notes = _cmp(before, after)
    assert fails == [] and any("search overlap not compared" in n for n in notes)


def test_a_different_input_set_fails_instead_of_comparing_wrong_pairs():
    before = _reading()
    after = copy.deepcopy(before)
    after["rows"] = after["rows"][:-1]
    assert any("rows: 8 in the baseline, 7 now" in f for f in _cmp(before, after)[0])


def test_golden_queries_carry_their_domain_and_cover_both_files():
    pairs = op.golden_queries(pathlib.Path("."))
    files = [json.loads(pathlib.Path(f).read_text())["pairs"] for f in op.GOLDEN_FILES]
    assert len(pairs) == len({(p["query"].strip(), p["domain"]) for f in files for p in f})
    assert {d for _, d in pairs} >= {"eng", "spec"}


def test_cosine_of_mismatched_sizes_is_zero_not_an_error():
    assert op.cosine([1.0, 0.0], [1.0, 0.0, 0.0]) == 0.0
    assert op.cosine([0.0, 0.0], [1.0, 0.0]) == 0.0
