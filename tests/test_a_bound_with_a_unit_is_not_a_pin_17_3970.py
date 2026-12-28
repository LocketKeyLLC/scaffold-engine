"""§17.3970 — `<0.01 s` is a measurement and `p<0.05` a bound, not a pinned release.

Live (algorithm benchmark job 62bcf026, T15 rerun 2026-12-28): the coherence check wrote "(65%, 13 of 20, 0 mismatches,
0 budget violations, ~25 MB, <0.01 s)" and its report noted "`0.01` (version)": §17.3900's pin arm read a bare `<`
before `0.NN` as a requirement pin (`jiter<0.15`) with no name attached and the unit after it unread. Over the 1,040
stored step outputs this drops that one flag and adds none.
"""
from __future__ import annotations

from app.modules import assist_evidence as ev

LIVE = "T14 §4's expected values (65%, 13 of 20, 0 mismatches, 0 budget violations, ~25 MB, <0.01 s) match T13 §3.2"


def _versions(text: str) -> set[str]:
    return {f["value"] for f in ev.extract_specifics(text) if f["kind"] == "version"}


def test_the_live_line_states_no_version():
    assert _versions(LIVE) == set()


def test_bounds_and_measurements_are_not_pins():
    for line in ("reasoning took <0.01 s", "p<0.05", "a cut-off >0.10 GB", "peak <0.50 MiB"):
        assert _versions(line) == set(), line


def test_pins_read_as_before():
    cases = {"Requirement already satisfied: jiter<0.15,>=0.4": {"0.15"}, "tld>=0.13": {"0.13"},
             "pip install pdfplumber==0.11": {"0.11"}, "the server reports (version 0.33)": {"0.33"},
             "upgrade to v0.12 first": {"0.12"}, 'DEVICES: void {"version":"0.40"}': {"0.40"}}
    for line, want in cases.items():
        assert _versions(line) == want, (line, _versions(line))
