"""§17.3040–3046 — the published eval scorecard (scripts/scorecard.py → docs/scorecard.json + docs/SCORECARD.md).

The fixtures below are built in the shapes the real producers write (nightly_evals.sh's summary.json and step logs,
score_retrieval.py's report, model_ab.py's per-trial JSONL, pytest's junit.xml) and carry private-looking text —
query wording, a made-up LAN host and address, a home path — that must never reach the published files.
Static (stdlib + jsonschema); runs in ``make ci-tier-0``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("scorecard", ROOT / "scripts" / "scorecard.py")
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)

DOCS = ROOT / "docs"
PRIVATE = ["made-up-nas.lan", "10.20.30.40", "/home/someone", "Plexxy passthrough secretquery"]
NO_IDENTITY: list[str] = []


# ── the published files ────────────────────────────────────────────────────

def test_the_published_scorecard_validates_is_its_own_rendering_and_leaks_nothing():
    assert sc.check(DOCS) == []


def test_every_number_in_the_markdown_is_in_the_json():
    """The no-hand-edit guarantee, stated directly: each decimal in SCORECARD.md is a value in scorecard.json."""
    import re
    card = json.loads((DOCS / "scorecard.json").read_text())
    md = (DOCS / "SCORECARD.md").read_text()
    nums = set()

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, (int, float)) and not isinstance(o, bool):
            nums.add(f"{o:.3f}")
    walk(card)
    for s in card["suites"]:
        for m in s["metrics"]:
            if m.get("previous") and m["value"] is not None:
                nums.add(f"{round(m['value'] - m['previous']['value'], 3):.3f}".lstrip("-"))
    decimals = set(re.findall(r"(?<![\d.])\d\.\d{3}(?![\d])", md))
    assert decimals, "the scorecard shows no metric at all"
    assert decimals <= nums, f"numbers in SCORECARD.md that are not in scorecard.json: {sorted(decimals - nums)}"


def _copy_docs(tmp_path: Path) -> Path:
    d = tmp_path / "docs"
    d.mkdir(parents=True)
    for f in ("scorecard.json", "SCORECARD.md"):
        shutil.copy(DOCS / f, d / f)
    return d


def test_the_check_bites_on_a_hand_edit_a_schema_break_and_a_leak(tmp_path):
    d = _copy_docs(tmp_path)
    card = json.loads((d / "scorecard.json").read_text())
    measured = next(m for s in card["suites"] for m in s["metrics"] if m["status"] == "measured")
    shown = f"| {measured['label']} | {measured['value']:.3f} |"
    md = (d / "SCORECARD.md").read_text()
    assert shown in md
    (d / "SCORECARD.md").write_text(md.replace(shown, f"| {measured['label']} | 0.999 |", 1))
    assert any("edited by hand" in p for p in sc.check(d, identity=NO_IDENTITY))

    d = _copy_docs(tmp_path / "b")
    card["suites"][0]["metrics"][0]["value"] = "0.9"
    (d / "scorecard.json").write_text(sc.dump_json(card))
    assert any(p.startswith("schema:") for p in sc.check(d, identity=NO_IDENTITY))

    d = _copy_docs(tmp_path / "c")
    card = json.loads((DOCS / "scorecard.json").read_text())
    card["run"]["hardware"] = "box at 10.20.30.40"
    (d / "scorecard.json").write_text(sc.dump_json(card))
    (d / "SCORECARD.md").write_text(sc.render_markdown(card))
    problems = sc.check(d, identity=NO_IDENTITY)
    assert any("IPv4 literal: 10.20.30.40" in p for p in problems), problems


# ── the leak scan ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, kind", [
    ("host 10.20.30.40 answered", "IPv4"),
    ("at 192.0.2.10:8000", "IPv4"),
    ("fe80::1:2a and more", "IPv6"),
    ("made-up-nas.lan holds it", "private-zone hostname"),
    ("see printer.local", "private-zone hostname"),
    ("ran on box.home.arpa", "private-zone hostname"),
    ("from https://made-up.test/x", "URL"),
    ("log in /home/someone/x", "home path"),
    ("mail ops@made-up.test", "email"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----", "private key"),
    ("sk-AAAAAAAAAAAAAAAAAAAAAAAA", "API key"),
    ("ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAA", "GitHub token"),
    ("AKIAABCDEFGHIJKLMNOP", "AWS"),
    ("password=hunter22", "credential"),
    ("api_key: abcd1234", "credential"),
])
def test_the_leak_scan_finds_each_kind(text, kind):
    found = sc.leak_findings(text, NO_IDENTITY)
    assert any(kind in f for f in found), (text, found)


def test_the_leak_scan_passes_what_the_scorecard_legitimately_says():
    ok = ["glm-5.3-flash:cloud", "deepseek-v4.1-flash:cloud", "cross-encoder/ms-marco-MiniLM-L-12-v2",
          "2026-12-16T09:40:29Z", "8ee5cd9681ee65d19797714e324cbaaa27eeeaa1", "0.852", "corpus-2.0",
          "Intel(R) Core(TM) i5-8350U CPU @ 1.70GHz; 8 logical cores; 15 GiB RAM", "make retrieval-golden",
          "scripts/model_ab.py --task routing", "[scorecard.json](./scorecard.json)", "0.851 – 1.000"]
    for text in ok:
        assert sc.leak_findings(text, NO_IDENTITY) == [], text


def test_the_local_machine_name_counts_as_a_leak():
    assert sc.leak_findings("measured on zebra-laptop today", ["zebra-laptop"]) == ["local identity: zebra-laptop"]
    assert sc.leak_findings("measured on zebra-laptops2 today", ["zebra-laptop"]) == []


# ── intervals ──────────────────────────────────────────────────────────────

def test_wilson_and_bootstrap():
    w = sc.wilson(12, 12)
    assert (w["low"], w["high"], w["method"]) == (0.758, 1.0, "wilson")
    assert sc.wilson(255, 262)["low"] == pytest.approx(0.946, abs=0.001)
    assert sc.wilson(3, 4) is None, "no interval below the minimum n"
    vals = [0.1 * (i % 10) for i in range(22)]
    a, b = sc.bootstrap_mean(vals), sc.bootstrap_mean(vals)
    assert a == b and a["method"] == "bootstrap" and a["low"] < sum(vals) / 22 < a["high"]
    assert sc.bootstrap_mean(vals[:5]) is None


# ── generation from a run in the producers' shapes ─────────────────────────

_RETRIEVAL_LOG = """============================================================
Queries:              {n}
Coverage @5:          {c5:.1%}
Coverage @10:         100.0%
Mean MRR (title):     {mrr:.3f}
Context precision:    0.800  (RAGAS, §17.794)
Context recall:       1.000  (RAGAS, §17.794)
Faithfulness:         n/a  (pass --faithfulness to score)
Citation faithfulness:n/a  (pass --citation-faithfulness to score)
Exact-id coverage:    0.0%  (archival — see §17.229)
Ranking (threshold 0):      hit@5 {c5:.1%}  hit@10 100.0%  MRR {mrr:.3f}  nDCG@5 0.800  nDCG@10 0.850  rows 9.6  (§17.2228)
Prompt (threshold + floor): hit@5 {c5:.1%}  hit@10 100.0%  MRR {mrr:.3f}  nDCG@5 0.800  nDCG@10 0.850  rows 3.9  (§17.2228)
============================================================

Full report: /host-tmp/retrieval_report_ci_tier_2.json
"""

_GOLDENS_LOG = """\x1b[1m▶ goldens: routing on made-model:cloud\x1b[0m
------------------------------------------------------------------------------------
made-model:cloud               {k}/{n}    0        0.81      0.0          0.0

Per-trial JSONL → /code/.profiles/ab_routing.jsonl
\x1b[1m▶ goldens: verifier on other-model:cloud\x1b[0m
------------------------------------------------------------------------------------
other-model:cloud                     13/13    0        1.24      0.0          0.0

Per-trial JSONL → /code/.profiles/ab_verifier.jsonl
"""


def _junit(passed: int, failed: int, skipped: int) -> str:
    cases = "".join(f'<testcase classname="tests.integration.test_x" name="test_{i}" time="0.1"/>'
                    for i in range(passed))
    cases += "".join(f'<testcase classname="tests.integration.test_y" name="test_f{i}"><failure message="10.20.30.40 '
                     f'made-up-nas.lan"/></testcase>' for i in range(failed))
    cases += "".join(f'<testcase classname="tests.integration.test_z" name="test_s{i}"><skipped/></testcase>'
                     for i in range(skipped))
    return (f'<?xml version="1.0" encoding="utf-8"?><testsuites name="pytest tests"><testsuite name="pytest" '
            f'errors="0" failures="{failed}" skipped="{skipped}" tests="{passed + failed + skipped}" '
            f'hostname="made-up-nas.lan">{cases}</testsuite></testsuites>')


def _report(n: int, hits: int) -> dict:
    rows = [{"query": f"{PRIVATE[3]} {i} on made-up-nas.lan", "expected_titles": ["/home/someone/notes"],
             "retrieved_titles": ["10.20.30.40 box"], "retrieved_ids": ["x"], "title_hit_at_5": i < hits,
             "title_hit_at_10": True, "title_mrr": 1.0 if i < hits else 0.2, "exact_id_hit": False,
             "context_precision": 0.5 + (i % 5) / 10, "context_recall": 1.0, "n_relevant": 1,
             "faithfulness": None, "citation_faithfulness": None,
             "ranking": {"hit_at_5": 1.0, "hit_at_10": 1.0, "mrr": 1.0, "ndcg_at_5": 0.9, "ndcg_at_10": 0.9,
                         "n_rows": 10}, "prompt": {}} for i in range(n)]
    return {"schema": "title_substring_v1", "total_queries": n, "coverage_at_5": hits / n, "coverage_at_10": 1.0,
            "mean_title_mrr": sum(r["title_mrr"] for r in rows) / n, "exact_id_coverage": 0.0,
            "mean_context_precision": sum(r["context_precision"] for r in rows) / n, "mean_context_recall": 1.0,
            "mean_faithfulness": None, "faithfulness_scored": 0, "mean_citation_faithfulness": None,
            "citation_faithfulness_scored": 0,
            "ranking_lane": {"hit_at_5": 1.0, "hit_at_10": 1.0, "mrr": 1.0, "ndcg_at_5": 0.9, "ndcg_at_10": 0.9,
                             "n_rows": 10},
            "prompt_lane": {}, "models": {"embedder": "made-embed", "reranker": "made/reranker-L6"},
            "per_query": rows}


def _run(root: Path, stamp: str, at: str, *, mrr=0.8, hits=20, n=22, routing_k=12, results=True,
         failed_lane=2, steps=None) -> Path:
    d = root / stamp
    (d / "integration-lane").mkdir(parents=True)
    st = steps or {"integration-lane": {"rc": 2 if failed_lane else 0, "secs": 398},
                   "goldens": {"rc": 0, "secs": 31}, "retrieval-golden": {"rc": 0, "secs": 39}}
    (d / "summary.json").write_text(json.dumps({
        "at": at, "ok": all(v["rc"] == 0 for v in st.values()),
        "failed": [k for k, v in st.items() if v["rc"]], "steps": st, "log_dir": f"/home/someone/.cache/x/{stamp}"}))
    (d / "retrieval-golden.log").write_text(_RETRIEVAL_LOG.format(n=n, c5=hits / n, mrr=mrr))
    (d / "goldens.log").write_text(_GOLDENS_LOG.format(k=routing_k, n=12))
    (d / "integration-lane" / "junit.xml").write_text(_junit(250, failed_lane, 7))
    if results:
        (d / "results").mkdir()
        (d / "results" / "retrieval_report.json").write_text(json.dumps(_report(n, hits)))
        rows = [{"task": "routing", "model": "made-model:cloud", "golden": f"g{i}", "ok": True, "passed": i < routing_k,
                 "metric": "intent_match", "metric_value": "status", "resolved_model": "made-model:cloud",
                 "repeat": 0} for i in range(12)]
        (d / "results" / "ab_routing.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (d / "meta.json").write_text(json.dumps({
            "commit": "a" * 40, "dirty": False, "hardware": "Made CPU 3000; 8 logical cores; 16 GiB RAM",
            "datasets": {"tests/fixtures/routing_goldens.json": {"version": None, "size": 12, "sha256": "b" * 64}}}))
    return d


NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)


def test_a_run_becomes_a_scorecard_of_aggregates_with_intervals_trend_and_honest_gaps(tmp_path):
    _run(tmp_path, "20261215T093000Z", "2026-12-15T09:40:00Z", hits=22, routing_k=11, results=False, failed_lane=0)
    cur = _run(tmp_path, "20261216T093000Z", "2026-12-16T09:40:00Z", hits=20, routing_k=12)
    card = sc.build(cur, now=NOW)
    jtext, mtext = sc.dump_json(card), sc.render_markdown(card)
    for p in PRIVATE + ["made-up-nas", "someone"]:
        assert p not in jtext and p not in mtext, f"{p!r} leaked into the scorecard"
    assert sc.leak_findings(jtext + mtext, NO_IDENTITY) == []

    import jsonschema
    jsonschema.Draft202012Validator(json.loads((DOCS / "scorecard.schema.json").read_text())).validate(card)

    s = {x["id"]: x for x in card["suites"]}
    assert card["run"]["engine_commit"] == "a" * 40 and card["run"]["engine_commit_source"] == "recorded by the run"
    assert card["run"]["hardware"].startswith("Made CPU")
    r = {m["id"]: m for m in s["retrieval-golden"]["metrics"]}
    assert r["hit_at_5"]["value"] == round(20 / 22, 3) and r["hit_at_5"]["ci"]["method"] == "wilson"
    assert r["mrr"]["ci"]["method"] == "bootstrap"
    assert r["hit_at_5"]["previous"]["value"] == 1.0 and r["hit_at_5"]["previous"]["run"] == "20261215T093000Z"
    assert r["faithfulness"]["status"] == "not_measured" and "--faithfulness" in r["faithfulness"]["reason"]
    assert s["retrieval-golden"]["models"]["embedder"] == {"id": "made-embed", "source": "recorded by the run"}
    g = s["goldens-routing"]["metrics"][0]
    assert (g["value"], g["n"], g["previous"]["value"]) == (1.0, 12, round(11 / 12, 3))
    assert s["goldens-routing"]["models"]["general"]["id"] == "made-model:cloud"
    assert s["goldens-routing"]["dataset"]["sha256"] == "b" * 64, "the run's own dataset hash wins"
    assert s["goldens-verifier"]["metrics"][0]["value"] == 1.0, "a suite with no results/ file falls back to its log"
    lane = s["integration-lane"]
    assert lane["counts"] == {"passed": 250, "failed": 2, "errors": 0, "skipped": 7}
    assert lane["metrics"][0]["value"] == round(250 / 252, 3) and lane["metrics"][0]["previous"]["value"] == 1.0
    assert s["goldens-codegen"]["status"] == "not_measured" and s["goldens-codegen"]["reason"].startswith(
        "not scheduled")
    assert s["e2e-question-bank"]["dataset"] is None
    assert "| Routing goldens | accuracy | 1.000 | 0.758 – 1.000 | 12 | 0.917 (+0.083) 2026-12-15 |" in mtext


def test_a_stale_run_or_a_failed_step_is_not_measured_never_an_old_number(tmp_path):
    cur = _run(tmp_path, "20261201T093000Z", "2026-12-01T09:40:00Z")
    card = sc.build(cur, now=NOW)
    measured = [x["id"] for x in card["suites"] if x["status"] == "measured"]
    assert measured == []
    assert all("older than 7 days" in x["reason"] for x in card["suites"] if x["id"] == "retrieval-golden")

    steps = {"integration-lane": {"rc": 0, "secs": 1}, "goldens": {"rc": 124, "secs": 3600},
             "retrieval-golden": {"rc": 0, "secs": 39}}
    cur = _run(tmp_path / "b", "20261216T093000Z", "2026-12-16T09:40:00Z", results=False, steps=steps)
    (cur / "goldens.log").write_text("Terminated\n")
    s = {x["id"]: x for x in sc.build(cur, now=NOW)["suites"]}
    assert s["goldens-routing"]["status"] == "not_measured"
    assert s["goldens-routing"]["reason"] == "the goldens step exited 124 and left no result"
    assert s["retrieval-golden"]["status"] == "measured"
    assert s["retrieval-golden"]["metrics"][2]["ci"] is None and "not kept" in s["retrieval-golden"]["metrics"][2][
        "ci_note"]


def test_an_explicit_result_file_counts_only_if_the_run_wrote_it(tmp_path):
    cur = _run(tmp_path, "20261216T093000Z", "2026-12-16T09:40:00Z", results=False)
    rep = tmp_path / "retrieval_report_ci_tier_2.json"
    rep.write_text(json.dumps(_report(22, 11)))
    inside = datetime(2026, 12, 16, 9, 39, tzinfo=timezone.utc).timestamp()
    os.utime(rep, (inside, inside))
    r = sc.build(cur, retrieval_report=rep, now=NOW)["suites"][0]["metrics"][0]
    assert r["value"] == 0.5 and r["ci"]["method"] == "wilson"
    later = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(rep, (later, later))
    warned = []
    r = sc.build(cur, retrieval_report=rep, now=NOW, warn=warned.append)["suites"][0]["metrics"][0]
    assert r["value"] == round(20 / 22, 3), "a report from another run is ignored; the run's own log is used"
    assert warned and "not written during run" in warned[0]


def test_generate_refuses_to_write_a_leak(tmp_path, monkeypatch):
    cur = _run(tmp_path / "n", "20261216T093000Z", "2026-12-16T09:40:00Z")
    bad = [dict(sc.SUITES[0], measures="Retrieval against 10.20.30.40")] + sc.SUITES[1:]
    monkeypatch.setattr(sc, "SUITES", bad)
    out = tmp_path / "out"
    rc = sc.main(["generate", "--nightly-dir", str(cur), "--out-dir", str(out), "--max-age-days", "100000"])
    assert rc == 3 and not out.exists()


def test_generate_and_check_round_trip(tmp_path):
    cur = _run(tmp_path / "n", "20261216T093000Z", "2026-12-16T09:40:00Z")
    out = tmp_path / "out"
    assert sc.main(["generate", "--nightly-dir", str(cur), "--out-dir", str(out), "--max-age-days", "100000"]) == 0
    assert sc.main(["check", "--dir", str(out)]) == 0


# Host-only, like tests/test_ci_mount_parity.py: README.md is not mounted into the test container (adding it to the
# three mount lists for one assertion is the wrong trade); `make ci-tier-0` runs this file on the host, locally and in
# CI's smoke job, where the README exists.
@pytest.mark.skipif(not (ROOT / "README.md").exists(), reason="host-only: README.md is not in the test container")
def test_the_readme_links_the_scorecard_with_how_to_reproduce():
    readme = (ROOT / "README.md").read_text()
    assert "docs/SCORECARD.md" in readme
    for cmd in ("make goldens", "make retrieval-golden", "make scorecard"):
        assert cmd in readme
