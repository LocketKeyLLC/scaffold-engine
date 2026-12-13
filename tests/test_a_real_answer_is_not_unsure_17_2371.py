"""§17.2371 — "none", "nothing", "n/a" are answers, and "up to you" is a delegation; neither comes back as a decision
step (review 2026-12-12, runs2-12)."""
from __future__ import annotations

from app.modules import unanswered as ua

AMB = ["Which VPN provider should the download client use?", "Which theme should the panel use?",
       "What GPU is in the server?", "Which port should the panel listen on?", "Any extra indexers?"]


def _brief(answers: list[str]) -> dict:
    return {"ambiguities": AMB,
            "user_feedback": "\n".join(f"Q: {q}\nA: {a}" for q, a in zip(AMB, answers, strict=True))}


def test_real_answers_and_delegations_are_settled_and_unsure_stays_open():
    b = _brief(["none", "up to you", "not sure", "n/a", "nothing"])
    assert ua.unresolved(b) == [AMB[2]]
    pairs = {p["question"]: p for p in ua.answers(b)}
    assert pairs[AMB[1]]["delegated"] and "Assumed:" in pairs[AMB[1]]["answer"]
    assert pairs[AMB[0]]["answer"] == "none" and not pairs[AMB[0]].get("delegated")


def test_each_phrase():
    for a in ("none", "nothing", "n/a", "N/A.", "None!"):
        assert not ua.is_non_answer(a) and not ua.is_delegated(a), a
    for a in ("up to you", "You decide.", "your call", "no preference", "whatever", "anything", "dealer's choice"):
        assert not ua.is_non_answer(a) and ua.is_delegated(a), a
    for a in ("unsure", "I don't know", "idk", "tbd", "?", ""):
        assert ua.is_non_answer(a), a
