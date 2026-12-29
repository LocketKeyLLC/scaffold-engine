"""§17.4060 — a two-digit value right after a score word ("rated", "scored", "score", "scores") or a JSON key is not a
release version.

Live (job 62bcf026 T13, 2026-12-28): "every candidate except the one qwen3:4b rated 1.00 carries an exact 0.00 score"
put "`1.00` (version)" in the step's footer. Over the stored model-written steps the two-digit arm matched nine times:
sshpass 1.10, libc 2.35 and Ubuntu 22.04 (versions, still flagged) and `"elapsed_s":8.79` and that 1.00 (not). The
sentences below are the live ones.
"""
from __future__ import annotations

from app.modules.assist_evidence import extract_specifics

T13 = ("The cause is in the scores: on each of these three questions every candidate except the one qwen3:4b rated 1.00 "
       "carries an exact 0.00 score — Q2's A, B and C are 0.00, Q3's A and B are 0.00, Q4's A and B are 0.00.")
HEALTH = '{"postgres":{"status":"up","checked_at":"2026-10-08T11:18:04.222419+00:00","elapsed_s":8.79},"searxng":{}}'
VERSIONS = [
    "Unpacking sshpass (1.10-0.1) ... Setting up sshpass (1.10-0.1) ...",
    "Processing triggers for libc-bin (2.35-0ubuntu3.15) ...",
    'case "$OUT" in *"Ubuntu 22.04"*) echo "OK: $OUT"',
]


def _versions(text: str) -> list[str]:
    return [s["value"] for s in extract_specifics(text) if s["kind"] == "version"]


def test_the_live_score_and_the_json_timing_are_not_versions():
    assert "1.00" not in _versions(T13)
    assert "8.79" not in _versions(HEALTH)


def test_the_versions_in_the_same_corpus_still_are():
    assert "1.10" in _versions(VERSIONS[0])
    assert "2.35" in _versions(VERSIONS[1])
    assert "22.04" in _versions(VERSIONS[2])


def test_each_score_word_and_a_version_after_other_words():
    for w in ("rated", "scored", "score", "scores"):
        assert "1.00" not in _versions(f"the candidate {w} 1.00 in the run")
    assert "3.12" in _versions("install Python 3.12 on the laptop")
