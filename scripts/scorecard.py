#!/usr/bin/env python3
"""§17.3040 — the published eval scorecard: docs/scorecard.json (schema-versioned) + docs/SCORECARD.md.

The nightly evals (scripts/nightly_evals.sh) leave one directory per run under ~/.cache/scaffold-nightly/<stamp>/:
summary.json (step exit codes), one log per step, integration-lane/junit.xml and — since §17.3042 — results/ (the
retrieval report and the goldens' per-trial JSONL copied out of the places the steps overwrite every night) and
meta.json (the engine commit and a hardware note, captured when the run starts). This script reads ONE such run and
writes the scorecard: per suite what it measures, the dataset (name, version, size, sha256), each metric with a 95%
interval where n allows (Wilson for a proportion, a seeded percentile bootstrap for a mean), the engine commit, the
model per role, the date, a hardware note and the previous run's value for a trend. A suite the run did not measure
is a "not measured" row with the reason — never an older number.

The repository is PUBLIC. Only aggregates and dataset descriptors are written: no query text, no titles, no test
names, no paths, no hostnames. Every string that reaches the output is a fixed template or a value that passed a
narrow allow-list (``_token``), and ``leak_findings`` scans the rendered files before anything is written (fail
closed). ``render_markdown`` is a pure function of the JSON, so ``check`` can prove the Markdown was not hand-edited.

Usage:
  scripts/scorecard.py generate [--nightly-dir DIR | --nightly-root DIR] [--out-dir docs]
                                [--retrieval-report F] [--retrieval-report-v2 F] [--ab-jsonl F ...]
                                [--engine-commit SHA]
  scripts/scorecard.py capture-meta --out DIR/meta.json [--commit SHA] [--dirty]
  scripts/scorecard.py check [--dir docs]
Stdlib only, except ``check`` (jsonschema). Reads files; never calls a service.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import random
import re
import sys
import xml.etree.ElementTree as ET  # noqa: N817 — junit.xml written by our own pytest run
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_VERSION = 1
SCHEMA_PATH = ROOT / "docs" / "scorecard.schema.json"
CONFIDENCE = 0.95
_Z = 1.959963984540054  # two-sided 95%
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 3040
MIN_N_FOR_INTERVAL = 10
DEFAULT_MAX_AGE_DAYS = 7
_STAMP = re.compile(r"^\d{8}T\d{6}Z$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
#: model ids, dataset versions, CPU names: letters, digits and a few separators — nothing that can carry a path,
#: a URL, an address or a sentence.
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:/@()+;,-]{0,159}$")


def _token(v) -> str | None:
    """``v`` if it is a short, plain identifier that cannot carry a path/URL/address; else None (fail closed)."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    if not _TOKEN.match(v) or "//" in v or v.startswith("/") or leak_findings(v):
        return None
    return v


# ---------------------------------------------------------------------------
# Public-safety scan — one chokepoint for the generator, the check and the tests
# ---------------------------------------------------------------------------

_LEAK_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("IPv4 literal", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]?\d)")),
    ("IPv6 literal", re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{1,4}(?![\w:])")),
    ("private-zone hostname", re.compile(
        r"(?i)\b[a-z0-9][a-z0-9-]*\.(?:lan|local|localdomain|home|internal|intranet|corp|home\.arpa)\b")),
    ("URL", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://")),
    ("home path", re.compile(r"(?:^|[\s\"'(=])(?:/home/|/Users/|/root/|~/)")),
    ("email address", re.compile(r"[\w.+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("API key (sk-)", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("AWS key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.")),
    ("credential assignment", re.compile(
        r"(?i)\b(?:password|passwd|secret|token|api[_-]?key)\b\s*[=:]\s*[\"']?[^\s\"',}]{4,}")),
)


def _local_identity() -> list[str]:
    """This machine's own name and the running user — never in a public file, wherever they came from."""
    out = []
    try:
        out.append(os.uname().nodename)
    except (AttributeError, OSError):
        pass
    for k in ("USER", "LOGNAME"):
        if os.environ.get(k):
            out.append(os.environ[k])
    return [s for s in dict.fromkeys(out) if s and len(s) >= 3 and s.lower() not in {"root", "runner", "user"}]


def leak_findings(text: str, extra: list[str] | None = None) -> list[str]:
    """Every private-looking thing in ``text``: ``["<kind>: <match>", ...]``. Empty means public-safe."""
    found = [f"{kind}: {m.group(0).strip()}" for kind, rx in _LEAK_PATTERNS for m in rx.finditer(text)]
    for word in (extra if extra is not None else _local_identity()):
        if re.search(rf"(?i)(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", text):
            found.append(f"local identity: {word}")
    return found


# ---------------------------------------------------------------------------
# Intervals
# ---------------------------------------------------------------------------

def wilson(k: int, n: int) -> dict | None:
    """95% Wilson score interval for k successes of n (None when n is too small to say anything useful)."""
    if n < MIN_N_FOR_INTERVAL or not 0 <= k <= n:
        return None
    p = k / n
    den = 1 + _Z * _Z / n
    centre = (p + _Z * _Z / (2 * n)) / den
    half = _Z * math.sqrt(p * (1 - p) / n + _Z * _Z / (4 * n * n)) / den
    return {"low": round(max(0.0, centre - half), 3), "high": round(min(1.0, centre + half), 3),
            "method": "wilson", "level": CONFIDENCE}


def bootstrap_mean(values: list[float]) -> dict | None:
    """95% percentile bootstrap of the mean; seeded, so the same input always gives the same interval."""
    n = len(values)
    if n < MIN_N_FOR_INTERVAL:
        return None
    rng = random.Random(BOOTSTRAP_SEED)  # noqa: S311 — a reproducible resample, not a secret
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(BOOTSTRAP_RESAMPLES))
    lo = means[int(BOOTSTRAP_RESAMPLES * (1 - CONFIDENCE) / 2)]
    hi = means[int(BOOTSTRAP_RESAMPLES * (1 + CONFIDENCE) / 2) - 1]
    return {"low": round(lo, 3), "high": round(hi, 3), "method": "bootstrap", "level": CONFIDENCE}


# ---------------------------------------------------------------------------
# Suites
# ---------------------------------------------------------------------------

#: Every suite the scorecard knows. ``step`` is the nightly step that measures it; None = the nightly never runs it
#: and ``not_run`` says why. Adding a suite here is the only way it appears (an allow-list, not a scrape).
SUITES: list[dict] = [
    {"id": "retrieval-golden", "title": "Retrieval golden (corpus set)", "step": "retrieval-golden",
     "measures": "Whether hybrid retrieval puts the expected knowledge-base entry in the top results for a fixed "
                 "set of operator-style questions, and how high it ranks (title-substring match, RAGAS context "
                 "precision/recall).",
     "harness": "scripts/score_retrieval.py", "reproduce": "make retrieval-golden",
     "dataset": "tests/fixtures/golden_set_corpus.json", "size_key": "pairs"},
    {"id": "goldens-routing", "title": "Routing goldens", "step": "goldens",
     "measures": "Whether the top-level router model picks the known-correct command intent for an operator "
                 "message, through the engine's real tool-call path.",
     "harness": "scripts/model_ab.py --task routing", "reproduce": "make goldens",
     "dataset": "tests/fixtures/routing_goldens.json", "size_key": "goldens", "role": "general"},
    {"id": "goldens-verifier", "title": "Verifier goldens", "step": "goldens",
     "measures": "Whether the verifier model returns the known-correct pass/fail verdict for a (task, output) pair, "
                 "probing both too-lenient and too-strict failure.",
     "harness": "scripts/model_ab.py --task verifier", "reproduce": "make goldens",
     "dataset": "tests/fixtures/verifier_goldens.json", "size_key": "goldens", "role": "verifier"},
    {"id": "integration-lane", "title": "Integration lane", "step": "integration-lane",
     "measures": "The share of the integration tests (real engine, throwaway database, the configured models) "
                 "that pass; skipped tests are counted apart and left out of the rate.",
     "harness": "tests/integration", "reproduce": "make test-integration-lane", "dataset": None},
    # §17.3053 — the harder second-generation set is measured every night too (report-only: no floor turns the
    # nightly red), so the published retrieval number is not only the saturated corpus set.
    {"id": "retrieval-golden-v2", "title": "Retrieval golden v2", "step": "retrieval-golden-v2",
     "measures": "The same retrieval measures on the harder second-generation question set; reported every "
                 "night with no pass floor, so a known-imperfect set is published rather than gated.",
     "harness": "scripts/score_retrieval.py --golden tests/fixtures/golden_set.json",
     "reproduce": "make retrieval-golden-v2",
     "dataset": "tests/fixtures/golden_set.json", "size_key": "pairs"},
    {"id": "goldens-codegen", "title": "Codegen goldens", "step": None,
     "not_run": "the nightly runs TASKS=\"routing verifier\"; codegen needs the code sandbox and runs on demand",
     "measures": "Whether generated code satisfies structural assertions and passes the sandbox run.",
     "harness": "scripts/model_ab.py --task codegen", "reproduce": "make goldens TASKS=codegen",
     "dataset": "tests/fixtures/codegen_goldens.json", "size_key": "goldens"},
    {"id": "goldens-extraction", "title": "Extraction goldens", "step": None,
     "not_run": "not part of the nightly; run on demand when the extraction model changes",
     "measures": "Whether the extraction model returns the expected structured entries.",
     "harness": "scripts/model_ab.py --task extraction", "reproduce": "make goldens TASKS=extraction",
     "dataset": "tests/fixtures/extraction_goldens.json", "size_key": "goldens"},
    {"id": "goldens-triage", "title": "Triage goldens", "step": None,
     "not_run": "not part of the nightly; run on demand when the triage model changes",
     "measures": "Whether chat triage classifies a message the known-correct way.",
     "harness": "scripts/model_ab.py --task triage", "reproduce": "make goldens TASKS=triage",
     "dataset": "tests/fixtures/triage_goldens.json", "size_key": "goldens"},
    {"id": "research-synthesis", "title": "Research synthesis", "step": None,
     "not_run": "not part of the nightly (LLM-judged grounding; run on demand)",
     "measures": "Facet coverage and grounding (faithfulness) of the research summary over fixed collected entries.",
     "harness": "scripts/score_research.py", "reproduce": "python scripts/score_research.py",
     "dataset": "tests/fixtures/research_goldens.json", "size_key": "goldens"},
    {"id": "e2e-question-bank", "title": "E2E hard-question bank", "step": None,
     "not_run": "graded by hand against real jobs; the questions and answers are private operator data",
     "measures": "Answers to trap and program-specific questions asked inside live jobs.",
     "harness": "manual", "reproduce": "manual", "dataset": None},
]

_RETRIEVAL_METRICS = [
    # id, label, report key, per-query key (bootstrap) or hit key (wilson)
    ("hit_at_5", "hit@5", "coverage_at_5", ("hit", "title_hit_at_5")),
    ("hit_at_10", "hit@10", "coverage_at_10", ("hit", "title_hit_at_10")),
    ("mrr", "MRR (title)", "mean_title_mrr", ("mean", "title_mrr")),
    ("ndcg_at_10", "nDCG@10 (ranking lane)", ("ranking_lane", "ndcg_at_10"), ("mean", ("ranking", "ndcg_at_10"))),
    ("context_precision", "context precision", "mean_context_precision", ("mean", "context_precision")),
    ("context_recall", "context recall", "mean_context_recall", ("mean", "context_recall")),
    ("faithfulness", "faithfulness", "mean_faithfulness", ("mean", "faithfulness")),
    ("citation_faithfulness", "citation faithfulness", "mean_citation_faithfulness",
     ("mean", "citation_faithfulness")),
]
_RETRIEVAL_UNSCORED_REASON = {
    "faithfulness": "the nightly runs score_retrieval.py without --faithfulness",
    "citation_faithfulness": "the nightly runs score_retrieval.py without --citation-faithfulness",
}


def _get(d, key):
    if isinstance(key, tuple):
        for k in key:
            d = d.get(k) if isinstance(d, dict) else None
        return d
    return d.get(key) if isinstance(d, dict) else None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _metric(mid, label, value, n, ci, *, reason=None, ci_note=None) -> dict:
    measured = value is not None
    return {"id": mid, "label": label, "status": "measured" if measured else "not_measured",
            "value": round(value, 3) if measured else None, "n": n if measured else None,
            "ci": ci if measured else None,
            "ci_note": (ci_note if measured and ci is None else None),
            "reason": None if measured else (reason or "no result in this run"),
            "previous": None}


_NO_ITEMS = "per-item results were not kept for this run: no interval"


def _ci_note(n) -> str:
    return f"n < {MIN_N_FOR_INTERVAL}: no interval" if (n or 0) < MIN_N_FOR_INTERVAL else _NO_ITEMS


def retrieval_from_report(report: dict) -> list[dict]:
    """The retrieval suite's metrics from score_retrieval.py's JSON report (aggregates only)."""
    rows = report.get("per_query") if isinstance(report.get("per_query"), list) else []
    n = report.get("total_queries") if isinstance(report.get("total_queries"), int) else len(rows)
    out = []
    for mid, label, key, (kind, pkey) in _RETRIEVAL_METRICS:
        value = _num(_get(report, key))
        if kind == "hit":
            hits = [r.get(pkey) for r in rows if isinstance(r, dict) and isinstance(r.get(pkey), bool)]
            k, m = (sum(hits), len(hits)) if len(hits) == n and n else (round((value or 0) * n), n)
            ci = wilson(k, m) if value is not None else None
            out.append(_metric(mid, label, value, n, ci, ci_note=_ci_note(n)))
        else:
            vals = [_num(_get(r, pkey)) for r in rows if isinstance(r, dict)]
            vals = [v for v in vals if v is not None]
            ci = bootstrap_mean(vals) if value is not None else None
            note = _ci_note(len(vals)) if vals else _NO_ITEMS
            out.append(_metric(mid, label, value, len(vals) or n, ci,
                               reason=_RETRIEVAL_UNSCORED_REASON.get(mid), ci_note=note))
    return out


_LOG_PCT = r"([0-9]+(?:\.[0-9]+)?)%"


def retrieval_from_log(text: str) -> list[dict] | None:
    """The same metrics from the retrieval-golden step's log (no per-query rows → Wilson only)."""
    qm = re.search(r"^Queries:\s+(\d+)\s*$", text, re.M)
    if not qm:
        return None
    n = int(qm.group(1))
    vals: dict[str, float | None] = {}
    for mid, rx, pct in (("hit_at_5", r"^Coverage @5:\s+" + _LOG_PCT, True),
                         ("hit_at_10", r"^Coverage @10:\s+" + _LOG_PCT, True),
                         ("mrr", r"^Mean MRR \(title\):\s+([0-9.]+)", False),
                         ("ndcg_at_10", r"^Ranking \(threshold 0\):.*?nDCG@10 ([0-9.]+)", False),
                         ("context_precision", r"^Context precision:\s+([0-9.]+)", False),
                         ("context_recall", r"^Context recall:\s+([0-9.]+)", False),
                         ("faithfulness", r"^Faithfulness:\s+([0-9.]+)", False),
                         ("citation_faithfulness", r"^Citation faithfulness:\s*([0-9.]+)", False)):
        m = re.search(rx, text, re.M)
        vals[mid] = (float(m.group(1)) / (100 if pct else 1)) if m else None
    out = []
    for mid, label, _key, (kind, _p) in _RETRIEVAL_METRICS:
        v = vals[mid]
        ci = wilson(round(v * n), n) if (kind == "hit" and v is not None) else None
        out.append(_metric(mid, label, v, n, ci, reason=_RETRIEVAL_UNSCORED_REASON.get(mid),
                           ci_note=_ci_note(n) if kind == "hit" else _NO_ITEMS))
    return out


def accuracy_from_jsonl(lines: list[str], task: str) -> tuple[dict, str | None] | None:
    """(accuracy metric, resolved model) from model_ab.py's per-trial JSONL for ``task``."""
    rows = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("task") == task and isinstance(r.get("passed"), bool):
            rows.append(r)
    if not rows:
        return None
    k, n = sum(r["passed"] for r in rows), len(rows)
    models = {(_token(r.get("resolved_model")) or _token(r.get("model"))) for r in rows}
    model = models.pop() if len(models) == 1 else None
    return _metric("accuracy", "accuracy", k / n, n, wilson(k, n), ci_note=_ci_note(n)), model


def accuracy_from_goldens_log(text: str, task: str) -> tuple[dict, str | None] | None:
    m = re.search(rf"goldens: {re.escape(task)} on (\S+?)(?:\x1b\[[0-9;]*m)?\s*$\n(?:.*\n){{0,3}}?(\S+)\s+(\d+)/(\d+)\s",
                  text, re.M)
    if not m:
        return None
    k, n = int(m.group(3)), int(m.group(4))
    if n == 0:
        return None
    return _metric("accuracy", "accuracy", k / n, n, wilson(k, n), ci_note=_ci_note(n)), _token(m.group(1))


def integration_from_junit(path: Path) -> tuple[dict, dict, dict] | None:
    """(pass-rate metric, counts, dataset descriptor) from the lane's junit.xml. Test names are hashed, not kept."""
    try:
        root = ET.parse(path).getroot()  # noqa: S314 — our own pytest's junit file, read locally
    except (ET.ParseError, OSError):
        return None
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    tot = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    ids = []
    for s in suites:
        for k in tot:
            try:
                tot[k] += int(s.get(k, "0"))
            except ValueError:
                return None
        ids += [f"{c.get('classname', '')}::{c.get('name', '')}" for c in s.iter("testcase")]
    executed = tot["tests"] - tot["skipped"]
    if executed <= 0:
        return None
    passed = executed - tot["failures"] - tot["errors"]
    counts = {"passed": passed, "failed": tot["failures"], "errors": tot["errors"], "skipped": tot["skipped"]}
    dataset = {"name": "tests/integration", "version": None, "size": tot["tests"],
               "sha256": hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest(),
               "hash_of": "the sorted test ids the run collected"}
    return _metric("pass_rate", "pass rate", passed / executed, executed, wilson(passed, executed),
                   ci_note=_ci_note(executed)), counts, dataset


# ---------------------------------------------------------------------------
# Reading a run
# ---------------------------------------------------------------------------

def _read(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return None


def _load_json(path: Path):
    t = _read(path)
    if t is None:
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


def _run_window(run_dir: Path, summary: dict) -> tuple[datetime, datetime] | None:
    try:
        start = datetime.strptime(run_dir.name, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        end = datetime.strptime(summary["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None
    return start - timedelta(minutes=1), end + timedelta(minutes=5)


def _in_window(path: Path, window) -> bool:
    """An explicit result file counts for this run only if it was written while the run ran."""
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return False
    return window is not None and window[0] <= mtime <= window[1]


#: §17.3053 — the retrieval suites the nightly measures: (suite id = its nightly step, the name its report is kept
#: under in results/, its step log). scripts/nightly_evals.sh keeps each report under exactly this name.
RETRIEVAL_SUITES = (("retrieval-golden", "retrieval_report.json", "retrieval-golden.log"),
                    ("retrieval-golden-v2", "retrieval_report_v2.json", "retrieval-golden-v2.log"))


def _read_retrieval(run_dir: Path, kept: Path, explicit: Path | None, log: Path, window, warn) -> dict | None:
    """One retrieval suite's metrics and recorded models from a run; None when the run left no result for it."""
    rep = _load_json(kept)
    rep_models = None
    if rep is None and explicit is not None:
        if _in_window(explicit, window):
            rep = _load_json(explicit)
        else:
            warn(f"{explicit.name} was not written during run {run_dir.name}: ignored")
    if isinstance(rep, dict) and rep.get("total_queries"):
        metrics = retrieval_from_report(rep)
        rep_models = rep.get("models") if isinstance(rep.get("models"), dict) else None
    else:
        metrics = retrieval_from_log(_read(log) or "")
    if not metrics:
        return None
    models = {}
    for role in ("embedder", "reranker"):
        mid = _token((rep_models or {}).get(role))
        if mid:
            models[role] = {"id": mid, "source": "recorded by the run"}
    return {"metrics": metrics, "models": models}


def read_run(run_dir: Path, *, retrieval_report: Path | None = None, ab_jsonl: list[Path] | None = None,
             retrieval_report_v2: Path | None = None, warn=lambda _m: None) -> dict:
    """Everything one nightly run measured: {suite_id: {"metrics", "model", "counts", "dataset", "step"}}."""
    summary = _load_json(run_dir / "summary.json") or {}
    steps = summary.get("steps") if isinstance(summary.get("steps"), dict) else {}
    window = _run_window(run_dir, summary)
    results = run_dir / "results"
    out: dict[str, dict] = {}

    # retrieval, each set: results/<its report> > an explicit report written during the run > the step log
    explicit = {"retrieval-golden": retrieval_report, "retrieval-golden-v2": retrieval_report_v2}
    for sid, kept, log in RETRIEVAL_SUITES:
        got = _read_retrieval(run_dir, results / kept, explicit.get(sid), run_dir / log, window, warn)
        if got:
            out[sid] = got

    # goldens: results/ab_<task>.jsonl > explicit JSONL written during the run > the step log
    for task, sid in (("routing", "goldens-routing"), ("verifier", "goldens-verifier")):
        got = None
        cand = [results / f"ab_{task}.jsonl"] + [p for p in (ab_jsonl or []) if p.name == f"ab_{task}.jsonl"]
        for p in cand:
            if not p.is_file():
                continue
            if p.parent != results and not _in_window(p, window):
                warn(f"{p.name} was not written during run {run_dir.name}: ignored")
                continue
            got = accuracy_from_jsonl((_read(p) or "").splitlines(), task)
            if got:
                break
        if not got:
            got = accuracy_from_goldens_log(_read(run_dir / "goldens.log") or "", task)
        if got:
            metric, model = got
            role = next(s["role"] for s in SUITES if s["id"] == sid)
            out[sid] = {"metrics": [metric],
                        "models": {role: {"id": model, "source": "recorded by the run"}} if model else {}}

    junit = integration_from_junit(run_dir / "integration-lane" / "junit.xml")
    if junit:
        metric, counts, dataset = junit
        out["integration-lane"] = {"metrics": [metric], "counts": counts, "dataset": dataset, "models": {}}

    for s in SUITES:
        if s["step"] and s["id"] in out:
            st = steps.get(s["step"])
            if isinstance(st, dict):
                out[s["id"]]["step"] = {"rc": st.get("rc"), "secs": st.get("secs")}
    return {"summary": summary, "suites": out}


def find_runs(root: Path) -> list[Path]:
    """Nightly run dirs that finished (summary.json present), newest first."""
    try:
        dirs = [d for d in root.iterdir() if d.is_dir() and _STAMP.match(d.name) and (d / "summary.json").is_file()]
    except OSError:
        return []
    return sorted(dirs, key=lambda d: d.name, reverse=True)


# ---------------------------------------------------------------------------
# Descriptors that are not in the run
# ---------------------------------------------------------------------------

def dataset_descriptor(rel: str, size_key: str, repo: Path, recorded: dict | None) -> dict:
    """name/version/size/sha256 of a public fixture. The run's own record (meta.json) wins over the tree now."""
    if recorded and isinstance(recorded.get(rel), dict):
        r = recorded[rel]
        return {"name": rel, "version": _token(r.get("version")), "size": r.get("size"),
                "sha256": r.get("sha256") if re.fullmatch(r"[0-9a-f]{64}", str(r.get("sha256"))) else None,
                "hash_of": "the file as the run read it, recorded at run start"}
    d = describe_fixture(repo / rel)
    d["name"] = rel
    d["hash_of"] = "the file in the working tree at generation; the run recorded none"
    return d


def describe_fixture(path: Path) -> dict:
    try:
        raw = path.read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError):
        return {"name": path.name, "version": None, "size": None, "sha256": None}
    items = None
    if isinstance(data, dict):
        for k in ("pairs", "goldens"):
            if isinstance(data.get(k), list):
                items = len(data[k])
    elif isinstance(data, list):
        items = len(data)
    return {"name": path.name, "version": _token(data.get("version")) if isinstance(data, dict) else None,
            "size": items, "sha256": hashlib.sha256(raw).hexdigest()}


def config_defaults(repo: Path) -> dict[str, str]:
    """``model_*`` string defaults from app/config.py's Settings class (AST; nothing is imported)."""
    try:
        tree = ast.parse((repo / "app" / "config.py").read_text())
    except (OSError, SyntaxError):
        return {}
    out = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                and node.target.id.startswith("model_") and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            out.setdefault(node.target.id, node.value.value)
    return out


def hardware_note() -> str | None:
    """CPU model, logical cores and RAM of THIS machine (the eval host). No names, no addresses."""
    cpu = None
    cpuinfo = _read(Path("/proc/cpuinfo")) or ""
    m = re.search(r"^model name\s*:\s*(.+)$", cpuinfo, re.M)
    if m:
        cpu = _token(re.sub(r"\s+", " ", m.group(1)))
    cores = os.cpu_count()
    mem = re.search(r"^MemTotal:\s+(\d+) kB", _read(Path("/proc/meminfo")) or "", re.M)
    parts = [p for p in (cpu, f"{cores} logical cores" if cores else None,
                         f"{round(int(mem.group(1)) / 1048576)} GiB RAM" if mem else None) if p]
    gpus = []
    for info in sorted(Path("/proc/driver/nvidia/gpus").glob("*/information")):
        g = re.search(r"^Model:\s*(.+)$", _read(info) or "", re.M)
        if g and _token(g.group(1)):
            gpus.append(_token(g.group(1)))
    parts.append(", ".join(gpus) if gpus else "no local GPU")
    return "; ".join(parts) if parts else None


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------

def _previous(runs_before: list[Path], sid: str, mid: str, prior_card: dict | None, measured_at: str,
              cache: dict) -> dict | None:
    """The newest earlier value of (suite, metric): an older nightly run first, else the last published card."""
    for d in runs_before:
        if d not in cache:
            cache[d] = read_run(d)["suites"]
        got = cache[d].get(sid)
        for m in (got or {}).get("metrics", []):
            if m["id"] == mid and m["value"] is not None:
                at = (_load_json(d / "summary.json") or {}).get("at")
                return {"value": m["value"], "measured_at": at if isinstance(at, str) else None, "run": d.name}
    for s in (prior_card or {}).get("suites", []):
        if s.get("id") != sid:
            continue
        for m in s.get("metrics") or []:
            if (m.get("id") == mid and _num(m.get("value")) is not None
                    and (prior_card.get("run") or {}).get("measured_at", "") < measured_at):
                return {"value": m["value"], "measured_at": prior_card["run"]["measured_at"],
                        "run": prior_card["run"].get("nightly_run")}
    return None


def build(run_dir: Path, *, repo: Path = ROOT, engine_commit: str | None = None,
          retrieval_report: Path | None = None, ab_jsonl: list[Path] | None = None,
          retrieval_report_v2: Path | None = None, prior_card: dict | None = None, now: datetime | None = None,
          max_age_days: int = DEFAULT_MAX_AGE_DAYS, warn=lambda _m: None) -> dict:
    """The scorecard dict for nightly run ``run_dir`` (pure apart from reading files)."""
    run = read_run(run_dir, retrieval_report=retrieval_report, retrieval_report_v2=retrieval_report_v2,
                   ab_jsonl=ab_jsonl, warn=warn)
    summary = run["summary"]
    meta = _load_json(run_dir / "meta.json") or {}
    measured_at = summary.get("at") if isinstance(summary.get("at"), str) else None
    now = now or datetime.now(timezone.utc)
    stale_reason = None
    try:
        at = datetime.strptime(measured_at or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if now - at > timedelta(days=max_age_days):
            stale_reason = f"the newest nightly run ({measured_at[:10]}) is older than {max_age_days} days"
    except ValueError:
        stale_reason = "the nightly run has no completion time"

    commit, commit_source = None, None
    if isinstance(meta.get("commit"), str) and _SHA.match(meta["commit"]):
        commit, commit_source = meta["commit"], "recorded by the run" + (" (uncommitted changes)"
                                                                         if meta.get("dirty") else "")
    elif engine_commit and _SHA.match(engine_commit):
        commit, commit_source = engine_commit, "supplied at generation; the run recorded none"
    hw = _token(meta.get("hardware")) if meta.get("hardware") else None
    hw_source = "recorded by the run"
    if not hw:
        hw, hw_source = hardware_note(), "the generating machine; the run recorded none"

    defaults = config_defaults(repo)
    runs_before = [d for d in find_runs(run_dir.parent) if d.name < run_dir.name]
    steps = summary.get("steps") if isinstance(summary.get("steps"), dict) else {}
    suites = []
    prev_cache: dict = {}
    for spec in SUITES:
        got = run["suites"].get(spec["id"])
        entry = {"id": spec["id"], "title": spec["title"], "measures": spec["measures"],
                 "harness": spec["harness"], "reproduce": spec["reproduce"],
                 "status": "measured", "reason": None, "dataset": None, "models": {}, "step": None,
                 "counts": None, "metrics": []}
        if spec.get("dataset"):
            entry["dataset"] = dataset_descriptor(spec["dataset"], spec["size_key"], repo, meta.get("datasets"))
        if spec["step"] is None:
            entry["status"], entry["reason"] = "not_measured", f"not scheduled: {spec['not_run']}"
        elif stale_reason:
            entry["status"], entry["reason"] = "not_measured", stale_reason
        elif not got:
            st = steps.get(spec["step"])
            entry["status"] = "not_measured"
            entry["reason"] = (f"the {spec['step']} step was not in this run" if not isinstance(st, dict)
                               else f"the {spec['step']} step exited {st.get('rc')} and left no result")
            if isinstance(st, dict):
                entry["step"] = {"rc": st.get("rc"), "secs": st.get("secs")}
        else:
            entry["step"] = got.get("step")
            entry["counts"] = got.get("counts")
            if got.get("dataset"):
                entry["dataset"] = got["dataset"]
            entry["models"] = dict(got.get("models") or {})
            if any(spec["id"] == sid for sid, _kept, _log in RETRIEVAL_SUITES):
                for role, key in (("embedder", "model_embedder_pipeline"), ("reranker", "model_reranker")):
                    if role not in entry["models"] and _token(defaults.get(key)):
                        entry["models"][role] = {"id": _token(defaults[key]),
                                                 "source": "engine default at generation; the run recorded none"}
            for m in got["metrics"]:
                if m["value"] is not None:
                    m["previous"] = _previous(runs_before, spec["id"], m["id"], prior_card, measured_at or "",
                                              prev_cache)
            entry["metrics"] = got["metrics"]
        suites.append(entry)

    return {"schema_version": SCHEMA_VERSION,
            "run": {"nightly_run": run_dir.name if _STAMP.match(run_dir.name) else None,
                    "measured_at": measured_at, "nightly_ok": summary.get("ok") if isinstance(
                        summary.get("ok"), bool) else None,
                    "failed_steps": [s for s in summary.get("failed", []) if _token(s)] if isinstance(
                        summary.get("failed"), list) else [],
                    "engine_commit": commit, "engine_commit_source": commit_source,
                    "hardware": hw, "hardware_source": hw_source if hw else None},
            "method": {"confidence": CONFIDENCE, "min_n_for_interval": MIN_N_FOR_INTERVAL,
                       "proportion_interval": "wilson",
                       "mean_interval": f"seeded percentile bootstrap ({BOOTSTRAP_RESAMPLES} resamples, "
                                        f"seed {BOOTSTRAP_SEED})"},
            "suites": suites}


# ---------------------------------------------------------------------------
# Render (pure: JSON → Markdown)
# ---------------------------------------------------------------------------

def _f(v) -> str:
    return "—" if v is None else f"{v:.3f}"


def _trend(m: dict) -> str:
    p = m.get("previous")
    if not p or p.get("value") is None or m.get("value") is None:
        return "—"
    d = round(m["value"] - p["value"], 3)
    when = (p.get("measured_at") or "")[:10]
    return f"{p['value']:.3f} ({'+' if d > 0 else ''}{d:.3f}) {when}".strip()


def render_markdown(card: dict) -> str:
    run = card["run"]
    outcome = ("all steps passed" if run["nightly_ok"] is True
               else "failed: " + ", ".join(run["failed_steps"]) if run["nightly_ok"] is False else "—")
    L = ["# Eval scorecard", "",
         "<!-- Generated by scripts/scorecard.py from docs/scorecard.json. Do not edit by hand: "
         "`make scorecard-check` fails on any difference. -->", "",
         "Every number below comes from [scorecard.json](./scorecard.json) (schema "
         f"v{card['schema_version']}, [scorecard.schema.json](./scorecard.schema.json)). Aggregates only: the "
         "datasets are the public fixtures named per suite; no query text, retrieved titles or job content is "
         "published.", "",
         "| | |", "|---|---|",
         f"| Measured | {run['measured_at'] or '—'} (nightly run {run['nightly_run'] or '—'}) |",
         f"| Engine commit | {('`' + run['engine_commit'] + '`') if run['engine_commit'] else 'not recorded'}"
         f"{(' — ' + run['engine_commit_source']) if run['engine_commit_source'] else ''} |",
         f"| Eval host | {run['hardware'] or 'not recorded'}"
         f"{(' — ' + run['hardware_source']) if run['hardware_source'] else ''} |",
         f"| Nightly outcome | {outcome} |",
         f"| Intervals | {int(card['method']['confidence'] * 100)}% — Wilson for proportions, "
         f"{card['method']['mean_interval']} for means; none below n = {card['method']['min_n_for_interval']} |",
         "", "Model ids ending in `:cloud` run on Ollama Cloud, so the eval host's hardware does not bound their "
         "speed or quality.", "", "## Results", "",
         "| Suite | Metric | Value | 95% interval | n | Previous (change) |", "|---|---|---|---|---|---|"]
    for s in card["suites"]:
        if s["status"] != "measured":
            continue
        for m in s["metrics"]:
            if m["status"] == "measured":
                ci = f"{m['ci']['low']:.3f} – {m['ci']['high']:.3f}" if m["ci"] else (m["ci_note"] or "—")
                L.append(f"| {s['title']} | {m['label']} | {_f(m['value'])} | {ci} | {m['n']} | {_trend(m)} |")
            else:
                L.append(f"| {s['title']} | {m['label']} | not measured | — | — | {m['reason']} |")
    L += ["", "## Not measured", "", "| Suite | Why |", "|---|---|"]
    L += [f"| {s['title']} | {s['reason']} |" for s in card["suites"] if s["status"] != "measured"]
    L += ["", "## Suites", ""]
    for s in card["suites"]:
        L += [f"### {s['title']}", "", s["measures"], "",
              f"- Status: {'measured' if s['status'] == 'measured' else 'not measured — ' + s['reason']}",
              f"- Harness: `{s['harness']}`; reproduce: `{s['reproduce']}`"]
        d = s["dataset"]
        if d:
            L.append(f"- Dataset: `{d['name']}`, version {d['version'] or '—'}, "
                     f"{d['size'] if d['size'] is not None else '?'} items, sha256 `{(d['sha256'] or '—')[:16]}`"
                     f"{(' (' + d['hash_of'] + ')') if d.get('hash_of') else ''}")
        if s["models"]:
            L.append("- Models: " + "; ".join(f"{role} `{v['id']}` ({v['source']})"
                                              for role, v in sorted(s["models"].items())))
        if s["step"]:
            L.append(f"- Nightly step: exit {s['step']['rc']}, {s['step']['secs']} s")
        if s["counts"]:
            c = s["counts"]
            L.append(f"- Tests: {c['passed']} passed, {c['failed']} failed, {c['errors']} errors, "
                     f"{c['skipped']} skipped")
        L.append("")
    return "\n".join(L).rstrip() + "\n"


def dump_json(card: dict) -> str:
    return json.dumps(card, indent=2, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# Check
# ---------------------------------------------------------------------------

def check(out_dir: Path, schema_path: Path = SCHEMA_PATH, identity: list[str] | None = None) -> list[str]:
    """Problems with the published scorecard: schema, hand edits, leaks. Empty = good."""
    problems: list[str] = []
    jtext = _read(out_dir / "scorecard.json")
    mtext = _read(out_dir / "SCORECARD.md")
    if jtext is None or mtext is None:
        return [f"missing {out_dir / 'scorecard.json'} or {out_dir / 'SCORECARD.md'}"]
    try:
        card = json.loads(jtext)
    except ValueError as e:
        return [f"scorecard.json is not JSON: {e}"]
    import jsonschema  # noqa: PLC0415 — only the check needs it (CI and the dev image carry it)
    schema = json.loads(schema_path.read_text())
    for err in sorted(jsonschema.Draft202012Validator(schema).iter_errors(card), key=lambda e: list(e.path)):
        problems.append(f"schema: {'/'.join(map(str, err.path)) or '<root>'}: {err.message}")
    if problems:
        return problems
    if dump_json(card) != jtext:
        problems.append("scorecard.json is not in canonical form (regenerate with make scorecard)")
    if render_markdown(card) != mtext:
        problems.append("SCORECARD.md differs from render(scorecard.json): it was edited by hand or is stale "
                        "(regenerate with make scorecard)")
    for name, text in (("scorecard.json", jtext), ("SCORECARD.md", mtext)):
        problems += [f"{name}: {f}" for f in leak_findings(text, identity)]
    return problems


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cmd_generate(a) -> int:
    root = Path(a.nightly_root or os.environ.get("NIGHTLY_LOG_ROOT") or Path.home() / ".cache" / "scaffold-nightly")
    if a.nightly_dir:
        run_dir = Path(a.nightly_dir)
    else:
        runs = find_runs(root)
        if not runs:
            print(f"scorecard: no finished nightly run under {root}", file=sys.stderr)
            return 2
        run_dir = runs[0]
    if not (run_dir / "summary.json").is_file():
        print(f"scorecard: {run_dir} has no summary.json (not a finished nightly run)", file=sys.stderr)
        return 2
    out = Path(a.out_dir)
    prior = _load_json(out / "scorecard.json")
    card = build(run_dir, engine_commit=a.engine_commit,
                 retrieval_report=Path(a.retrieval_report) if a.retrieval_report else None,
                 retrieval_report_v2=Path(a.retrieval_report_v2) if a.retrieval_report_v2 else None,
                 ab_jsonl=[Path(p) for p in a.ab_jsonl or []], prior_card=prior if isinstance(prior, dict) else None,
                 max_age_days=a.max_age_days, warn=lambda m: print(f"scorecard: {m}", file=sys.stderr))
    jtext, mtext = dump_json(card), render_markdown(card)
    leaks = leak_findings(jtext) + leak_findings(mtext)
    if leaks:
        print("scorecard: REFUSING to write — the output would publish private data:\n  " + "\n  ".join(leaks),
              file=sys.stderr)
        return 3
    out.mkdir(parents=True, exist_ok=True)
    (out / "scorecard.json").write_text(jtext)
    (out / "SCORECARD.md").write_text(mtext)
    measured = sum(1 for s in card["suites"] if s["status"] == "measured")
    print(f"scorecard: run {run_dir.name} → {out}/SCORECARD.md ({measured}/{len(card['suites'])} suites measured)")
    return 0


def _cmd_capture_meta(a) -> int:
    datasets = {}
    for s in SUITES:
        if s.get("dataset"):
            d = describe_fixture(ROOT / s["dataset"])
            datasets[s["dataset"]] = {"version": d["version"], "size": d["size"], "sha256": d["sha256"]}
    meta = {"commit": a.commit if a.commit and _SHA.match(a.commit) else None, "dirty": bool(a.dirty),
            "hardware": hardware_note(), "datasets": datasets}
    Path(a.out).write_text(json.dumps(meta, indent=2) + "\n")
    return 0


def _cmd_check(a) -> int:
    problems = check(Path(a.dir))
    if problems:
        print("scorecard check FAILED:\n  " + "\n  ".join(problems), file=sys.stderr)
        return 1
    print("scorecard check passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="write SCORECARD.md + scorecard.json from a nightly run")
    g.add_argument("--nightly-root", help="dir of nightly runs (default $NIGHTLY_LOG_ROOT or ~/.cache/scaffold-nightly)")
    g.add_argument("--nightly-dir", help="one run dir (default: the newest finished run)")
    g.add_argument("--out-dir", default=str(ROOT / "docs"))
    g.add_argument("--retrieval-report", help="score_retrieval.py JSON written during that run (if results/ lacks it)")
    g.add_argument("--retrieval-report-v2", help="the v2 set's score_retrieval.py JSON written during that run")
    g.add_argument("--ab-jsonl", action="append", help="model_ab.py ab_<task>.jsonl written during that run")
    g.add_argument("--engine-commit", help="the commit the run measured, when its meta.json does not say")
    g.add_argument("--max-age-days", type=int, default=DEFAULT_MAX_AGE_DAYS)
    c = sub.add_parser("capture-meta", help="(nightly) record commit, hardware and dataset hashes at run start")
    c.add_argument("--out", required=True)
    c.add_argument("--commit")
    c.add_argument("--dirty", action="store_true")
    k = sub.add_parser("check", help="schema + no-hand-edit + no-leak check of the published scorecard")
    k.add_argument("--dir", default=str(ROOT / "docs"))
    a = ap.parse_args(argv)
    return {"generate": _cmd_generate, "capture-meta": _cmd_capture_meta, "check": _cmd_check}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
