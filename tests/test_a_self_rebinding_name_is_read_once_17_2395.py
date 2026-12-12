"""§17.2395 — the key reader follows a name through its bindings once: `signals = [s for s in signals if …]`
(the filter-in-place idiom), `x = x`, and `a = b` / `b = a` recursed without end, and the RecursionError skipped every
engine gate of the attempt (and of every later CodeGen step, which re-reads the finished module)."""
from __future__ import annotations

from app.modules.engine_contracts import contract_gaps, return_note, returned_keys

CODE = '''
def active(signals):
    signals = [s for s in signals if s.get("active")]
    return signals

def same(x):
    x = x
    return x

def mutual(a):
    b = a
    a = b
    return a

def mixed():
    out = [{"id": 1, "ticker": "A"}]
    out = [o for o in out if o]
    return out

def built():
    rows = []
    rows.append({"id": 1, "ticker": "A"})
    return [r for r in rows]
'''


def test_a_self_referential_rebinding_reads_as_unknown_not_a_recursion_error():
    for fname in ("active", "same", "mutual", "mixed"):
        assert returned_keys(CODE, fname) == [], fname
        return_note(CODE, fname)                      # no RecursionError
    assert returned_keys(CODE, "built") == ["id", "ticker"]       # a readable chain is still read


def test_a_producer_that_filters_in_place_is_no_contract_gap_and_no_crash():
    mods = {"prod": CODE, "cons": "def use(items):\n    return [s['signal_id'] for s in items]\n"}
    wiring = ("from app.modules.prod import mixed, built\nfrom app.modules.cons import use\n"
              "def run():\n    a = mixed()\n    use(a)\n    b = built()\n    use(b)\n")
    gaps = contract_gaps(wiring, mods)
    assert [g["producer"] for g in gaps] == ["prod.built"], gaps
