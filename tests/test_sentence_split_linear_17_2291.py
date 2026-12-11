"""§17.2291 — the operator's-part sentence split runs in linear time and finds the same
sentences as before. The old pattern retried every start inside a run that could not end
as a sentence: 1–14 s per call on long stored steps, inside prompt assembly."""
import random
import re
import time

from app.modules.operator_steps import _SENTENCE_RE, operators_part

# the §17.1468 pattern, kept here as the reference for what a sentence is
_REFERENCE = re.compile(r"(?:[^.!?\n]|[.!?](?=[^\s.!?]))+(?:[.!?]+(?=\s|$)|$)")


def test_the_same_sentences_as_the_reference():
    cases = [
        "Reserve 10.20.30.44 in the app. Then reboot.",
        "Open the page\nthen click Save. Done.",
        "Wait... then retry! Ok?",
        "a.b c..d e.\n\nf",
        "No end at all",
        "trailing newline.\n",
        "",
    ]
    rnd = random.Random(7)
    cases += ["".join(rnd.choice("ab .!?\n\t,1") for _ in range(rnd.randint(0, 40))) for _ in range(20000)]
    for s in cases:
        assert _SENTENCE_RE.findall(s) == _REFERENCE.findall(s), repr(s)


def test_a_long_unended_run_is_split_in_linear_time():
    # plain words, and dots inside a run (addresses, paths) — a start after each such dot must not rescan the run;
    # the reference takes ~8 s on each
    for run in ("word " * 4000, "10.0.0.1 " * 2200):
        text = run + "\nOpen the router app and reserve the address."
        t0 = time.perf_counter()
        found = _SENTENCE_RE.findall(text)
        assert time.perf_counter() - t0 < 0.5, run[:10]
        assert found == ["Open the router app and reserve the address."]


def test_operators_part_still_finds_the_operators_sentence():
    node = {"tool": "Shell", "description": "x " * 3000 + "\nThe operator reserves 10.20.30.44 in the router app. Done when it answers."}
    assert operators_part(node) == "The operator reserves 10.20.30.44 in the router app."
