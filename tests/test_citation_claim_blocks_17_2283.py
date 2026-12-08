"""§17.2283 — a markdown answer's line structure bounds its claims: a heading
never glues onto the next sentence, and a list bullet never rides in a claim."""
from app.modules.citation_faithfulness import parse_citations

# Shaped like the live research summary (c4432f87, 2026-12-08), masked.
_ANSWER = """# Tuning the cache on a host

## Why the size matters
The cache lives in RAM [1]. It competes with guests [2].

## Defaults
The default ceiling is half of RAM [1][3].

## Choosing a value
- Reserve memory for the host first [2].
- Useful values: 8 GiB = 8589934592 [3].
1. Set it at runtime [1].
> Quoted guidance applies too [2].
Wrapped prose that runs
onto a second line [3]."""


def _claims():
    return [(i["claim"], i["source_id"]) for i in parse_citations(_ANSWER, 3)]


def test_headings_never_glue_onto_a_claim():
    claims = _claims()
    assert ("The cache lives in RAM", 1) in claims
    assert ("The default ceiling is half of RAM", 1) in claims
    assert ("The default ceiling is half of RAM", 3) in claims
    assert not [c for c, _ in claims if "#" in c or "matters" in c or "Defaults" in c]


def test_block_markers_are_dropped_and_each_item_is_its_own_claim():
    claims = _claims()
    assert ("Reserve memory for the host first", 2) in claims
    assert ("Useful values: 8 GiB = 8589934592", 3) in claims
    assert ("Set it at runtime", 1) in claims
    assert ("Quoted guidance applies too", 2) in claims
    assert not [c for c, _ in claims if c[:1] in "-*>#" or c[:2] == "1."]


def test_hard_wrapped_prose_stays_one_claim():
    assert ("Wrapped prose that runs onto a second line", 3) in _claims()


def test_every_cited_sentence_is_counted_once():
    assert len(_claims()) == 9


def test_plain_prose_unchanged():
    out = parse_citations("A is X [1]. B is Y. [2] C is Z [1, 2].", 2)
    assert [(i["claim"], i["source_id"]) for i in out] == [
        ("A is X", 1), ("B is Y", 2), ("C is Z", 1), ("C is Z", 2)]
