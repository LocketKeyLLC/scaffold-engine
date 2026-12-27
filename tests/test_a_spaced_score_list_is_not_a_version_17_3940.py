"""§17.3940 — an item of a slash list is not a release whether the list is spaced or not.

Live (algorithm benchmark job 62bcf026, T13 rerun 2026-12-27 22:18): the test record wrote its per-question scores as
"0.00 / 0.00 / 0.00 / 1.00" (the version before wrote "0.00/0.00/0.00/1.00"), and its report noted "`1.00` (version)"
again: §17.3920's list rule read only the unspaced form. Over the 1,040 stored step outputs this drops that one flag and
adds none.
"""
from __future__ import annotations

from app.modules import assist_evidence as ev

LIVE = "- Q2 — key A; 0.00 / 0.00 / 0.00 / 1.00; baseline D; binary D."      # T13's line, word for word


def _versions(text: str) -> set[str]:
    return {f["value"] for f in ev.extract_specifics(text) if f["kind"] == "version"}


def test_the_live_spaced_score_list_states_no_version():
    assert _versions(LIVE) == set()


def test_every_spacing_of_a_list_is_a_list():
    for line in ("0.00/1.00", "0.00 /1.00", "0.00/ 1.00", "0.00 / 1.00", "1.00 / 0.00"):
        assert _versions(line) == set(), line


def test_releases_read_as_before():
    assert _versions("Ubuntu 22.04 LTS with kernel 6.12") == {"22.04", "6.12"}
    assert _versions("upgrade from 3.12 to 3.13") == {"3.12", "3.13"}
