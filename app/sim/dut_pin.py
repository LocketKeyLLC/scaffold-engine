"""§17.2971 — the DUT a formal check ran on is pinned, and only that DUT is delivered with the formal verdict.

The formal stage (`formal_verify`) asks the model for a formal-clean rewrite of the Verilator-sized DUT and proves
properties of THAT text. §17.2694 showed the rewrite in the report and flagged it, but the delivered source stayed the
simulated one: a PASS about one text was handed out with another. Now:

  * the formal row's ``dut_source`` is the pinned DUT; its sha256 (`dut_sha256`) is shown with the verdict;
  * when the pinned DUT is not the simulated one, `pinned_source` puts it in the sizing's own testbench in place of
    the module(s) it defines, and the formal stage re-simulates that source (a Verilator run whose
    ``netlist_sha256`` is the pinned source's) and re-checks the spec's constraints; a failing re-simulation is no
    PASS;
  * the report delivers the pinned source only when that re-simulation is on record (`delivery`), and otherwise
    refuses to attach the verdict to the design.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable

from app.sim.measure_harness import STIM_MODULE

IDENTICAL = "identical"
RESIMULATED = "resimulated"
NOT_RESIMULATED = "not_resimulated"

_MODULE_DEF = re.compile(r"\bmodule\s+(\w+)\b.*?\bendmodule\b", re.S)


def sha256_text(text_in: str) -> str:
    return hashlib.sha256((text_in or "").encode("utf-8")).hexdigest()


def _strip_comments(sv: str) -> str:
    return re.sub(r"/\*.*?\*/", " ", re.sub(r"//[^\n]*", " ", sv or ""), flags=re.S)


def _squash(sv: str) -> str:
    return " ".join(_strip_comments(sv).split())


def same_dut(formal_dut: str, simulated_source: str) -> bool:
    """§17.2694 — whether the formal DUT text is, modulo whitespace and comments, inside the simulated source."""
    dut = _squash(formal_dut)
    return bool(dut) and dut in _squash(simulated_source)


def pinned_source(simulated_source: str, formal_dut: str, top_module: str) -> str | None:
    """The simulated source with each module the formal DUT defines replaced by the formal one (a module the
    simulated source lacks is added): the text re-simulated and delivered. None -- nothing can be pinned -- when the
    DUT defines no module, replaces none of the simulated ones (a renamed DUT the testbench never instantiates) or
    redefines the testbench top or the stimulus."""
    dut_modules = {m.group(1): m.group(0) for m in _MODULE_DEF.finditer(_strip_comments(formal_dut))}
    # §17.2972 -- nor the stimulus that drives the DUT under the engine's harness: a DUT rewrite is the DUT only
    if not dut_modules or top_module in dut_modules or STIM_MODULE in dut_modules:
        return None
    spans = [m for m in _MODULE_DEF.finditer(simulated_source or "") if m.group(1) in dut_modules]
    if not spans:
        return None
    out = simulated_source
    for m in reversed(spans):
        out = out[:m.start()] + dut_modules[m.group(1)] + out[m.end():]
    replaced = {m.group(1) for m in spans}
    added = [body for name, body in dut_modules.items() if name not in replaced]
    return out.rstrip() + ("\n\n" + "\n\n".join(added) if added else "") + "\n"


def delivery(formal_dut: str, simulated_source: str, top_module: str,
             runs: Iterable[dict[str, Any]]) -> tuple[str, str | None, Any]:
    """``(state, delivered source, re-simulation run id)`` for a formal check: IDENTICAL (the simulated source is
    the pinned DUT's), RESIMULATED (a clean Verilator run of exactly `pinned_source` is among ``runs`` -- the formal
    row's sim runs), or NOT_RESIMULATED (no delivered source: the verdict covers a text nobody simulated)."""
    if same_dut(formal_dut, simulated_source):
        return IDENTICAL, simulated_source, None
    pinned = pinned_source(simulated_source, formal_dut, top_module)
    if pinned is None:
        return NOT_RESIMULATED, None, None
    want = sha256_text(pinned)
    for run in runs:
        if (str(run.get("tool")) == "verilator" and run.get("netlist_sha256") == want
                and int(run.get("exit_code") or 0) == 0 and not run.get("timed_out")):
            return RESIMULATED, pinned, run.get("id")
    return NOT_RESIMULATED, None, None
