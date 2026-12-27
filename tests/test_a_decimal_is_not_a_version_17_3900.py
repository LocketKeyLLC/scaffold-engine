"""§17.3900 — in prose a bare `0.NN` is a decimal, not a release; it is a version only where it is pinned.

Live (algorithm benchmark job 62bcf026, T15 "Validate deliverables coherence", 2026-12-27): the step's report ended
"ℹ️ From the plan, not yet confirmed on your system — `0.05` (version), `0.10` (version), `0.25` (version)" — the
benchmark's score cut-offs, which the design document and the harness state. The two-digit-minor arm of `_VERSION_RE`
read any `N.NN` as a release. Measured over the 908 stored non-code step outputs: 541 `0.NN` matches; the releases among
them were all pinned (`uvicorn[standard]==0.54`, `CacheControl>=0.13`, `jiter<0.15`, `(version 0.33)`,
`{"version":"0.40"`, `uvicorn-0.54`), the rest scores, thresholds, download progress, CSS alpha, sizes in GB. With the
pin rule, 83 version flags across those outputs go away, none added, and every dropped one is a decimal.
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import app.modules.execution_agent  # noqa: F401 — binds the real app.database first (see test_execution_evidence)
from app.modules import assist_evidence as ev
from app.modules import execution_evidence as xe

T15 = (Path(__file__).parent / "fixtures" / "t15_report_with_cutoffs_2026_12_27.txt").read_text()
# What the live upstream said: the design document's protocol and the harness's constants.
UPSTREAM = ("§8 Cut-offs: the benchmark runs at τ ∈ {0, 0.05, 0.10, 0.25}, seed 0.\n"
            "CUTOFFS = [0.0, 0.05, 0.10, 0.25]\nSEED = 0\n")


def _versions(text: str) -> set[str]:
    return {f["value"] for f in ev.extract_specifics(text) if f["kind"] == "version"}


@pytest.fixture(autouse=True)
def _valves(monkeypatch):
    monkeypatch.setattr(ev.settings, "assist_answer_verification_enabled", True)
    monkeypatch.setattr(ev.settings, "assist_answer_verification_regenerate", True)
    monkeypatch.setattr(xe.settings, "execution_answer_verification_enabled", True)


def test_the_live_report_states_no_version():
    assert {"0.05", "0.10", "0.25"} <= set(re.findall(r"\b0\.\d\d\b", T15))      # the cut-offs are in it
    assert _versions(T15) == set()


def test_decimals_in_prose_are_not_versions():
    for line in ("Binary collapse, cut-off 0.25: accuracy 65%",
                 "- Q9: key A; 0.95/0.01/0.01/0.03; baseline A",
                 "| Knaben (Prowlarr) | HDTV-1080p | 0.13 GB |",
                 "EDGE2020 downloading 0.33 485503",
                 "--success-bg: rgba(16, 185, 129, 0.15);",
                 "rejects when daily_return <= -0.03"):
        assert _versions(line) == set(), line


def test_a_pinned_zero_major_release_is_still_a_version():
    cases = {"Collecting uvicorn[standard]==0.54.0->x": set(),               # a triple is read by the triple arm
             "Requirement already satisfied: tld>=0.13 in /usr/lib": {"0.13"},
             "Requirement already satisfied: jiter<0.15,>=0.4": {"0.15"},
             "Downloading uvloop-0.15 wheel": {"0.15"},
             "the server reports (version 0.33)": {"0.33"},
             'DEVICES: void {"version":"0.40"}': {"0.40"},
             "upgrade to v0.12 first": {"0.12"},
             "pip install pdfplumber==0.11": {"0.11"}}
    for line, want in cases.items():
        got = _versions(line)
        assert want <= got and not (got - want - {"0.54.0"}), (line, got)


def test_other_releases_read_as_before():
    assert _versions("Ubuntu 22.04 with kernel 6.12 and Python 3.14") == {"22.04", "6.12", "3.14"}
    assert _versions("Node 18.17.1 and ollama 0.12.3") == {"18.17.1", "0.12.3"}
    assert _versions("the plan costs $49.99 per month, 95.50 percent") == set()   # §17.1175 still holds


@pytest.mark.asyncio
async def test_the_live_step_report_carries_no_version_notice(monkeypatch):
    monkeypatch.setattr(ev, "citation_report", AsyncMock(return_value=None))
    out, rep = await xe.verify_node_output(
        T15, need=None, sources=[], brief={"title": "Binary collapse benchmark",
                                           "description": "Compare binary collapse with a probability baseline."},
        input_text="", task_text="Validate the deliverables' coherence.", upstream_text=UPSTREAM,
        upstream_flagged=set(), tool="LLM", node_key="T15", regenerate=AsyncMock(return_value=""))
    assert out == T15
    assert rep["plan_only"] == [] and rep["unsupported"] == []
    assert "(version)" not in rep["footer"]
