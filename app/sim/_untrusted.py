"""§17.2686 — model-written netlists and HDL are untrusted input (OWASP LLM05): refuse, before they reach a simulation
sidecar, the constructs that run a program or touch files outside the run.

Defence in depth. The primary control is the network: the three sidecars sit on the INTERNAL ``simnet`` network
shared only with the orchestrator (docker-compose.yml), so code that does run there reaches nothing else. These
checks catch the plain cases before a run is spent:

- ngspice: the ``shell`` control command runs a program; ``source``/``load``/``codemodel``/``cd`` read or load files
  outside the netlist (a ``.control`` block line, or an interactive line in a ``.control`` section).
- SystemVerilog (Verilator, SymbiYosys): ``$system`` runs a program; a DPI import calls arbitrary C; a file task
  (``$fopen``/``$readmem*``/...) given an absolute or ``..`` path reads or writes outside the run's directory.
"""
from __future__ import annotations

import re
from typing import Optional

#: ngspice control commands that run a program or read/load a file
_NGSPICE_FORBIDDEN = ("shell", "source", "load", "codemodel", "cd")
_NGSPICE_LINE = re.compile(r"^\s*(?:\.\s*)?(" + "|".join(_NGSPICE_FORBIDDEN) + r")\b", re.I | re.M)

_SV_SYSTEM = re.compile(r"\$system\b")
_SV_DPI = re.compile(r"\bimport\s+\"DPI(?:-C)?\"", re.I)
_SV_FILE_TASK = re.compile(r"\$(?:fopen|readmemh|readmemb|writememh|writememb|dumpfile)\s*\(\s*\"([^\"]*)\"")


def refuse_netlist(netlist: str) -> Optional[str]:
    """Why this ngspice netlist is refused, or None."""
    m = _NGSPICE_LINE.search(netlist or "")
    if m:
        return f"the netlist uses the ngspice `{m.group(1).lower()}` command, which runs a program or loads a file"
    return None


def refuse_hdl(source: str) -> Optional[str]:
    """Why this SystemVerilog source is refused, or None."""
    text = source or ""
    if _SV_SYSTEM.search(text):
        return "the source calls $system, which runs a program"
    if _SV_DPI.search(text):
        return "the source imports a DPI function, which calls arbitrary C"
    for m in _SV_FILE_TASK.finditer(text):
        path = m.group(1)
        if path.startswith(("/", "~")) or ".." in path.split("/"):
            return f"the source opens {path!r}, outside the run's own directory"
    return None
