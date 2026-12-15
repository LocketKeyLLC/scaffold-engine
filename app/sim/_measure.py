"""Shared measurement coercion for the simulator sidecar wrappers (§17.412).

The ngspice/verilator/symbiyosys sidecars return measurement values as JSON.
Converting them with a bare ``float(v)`` has two failure modes:

  1. A non-numeric value (``"N/A"``, ``None``) raises ``ValueError``/``TypeError``
     uncaught, crashing the sizing iteration with an opaque trace.
  2. A non-finite value (``"nan"``, ``"inf"``) converts *successfully* and flows
     into the constraint checker, where ``nan`` comparisons are always ``False``
     — a failing constraint can silently read as 'met'.

``coerce_finite_measurements`` drops any key whose value is non-numeric or
non-finite, logging it, so only clean finite floats reach the constraint logic.
"""
from __future__ import annotations

import logging
import math
import re
from typing import Any

logger = logging.getLogger("scaffold.sim")


def coerce_finite_measurements(raw: dict[str, Any] | None) -> dict[str, float]:
    """Coerce sidecar measurements to finite floats, dropping bad/non-finite keys."""
    out: dict[str, float] = {}
    for k, v in (raw or {}).items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            logger.warning("sim_measurement_unparseable: key=%s value=%r", k, v)
            continue
        if not math.isfinite(f):
            logger.warning("sim_measurement_non_finite: key=%s value=%r", k, v)
            continue
        out[k] = f
    return out


#: §17.2696 — a KPI line whose value is written into the format string (`$display("KPI wrap_count=16")`) prints a
#: constant: no simulation produced it
_KPI_LITERAL = re.compile(r'\$display\s*\(\s*"KPI\s+(\w+)\s*=\s*([^"%]*)"\s*\)')
#: an ngspice `let name = 1000` (a number, optionally with a scale suffix) is a constant, not a measurement
_LET_LITERAL = re.compile(r"^\s*let\s+(\w+)\s*=\s*[-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?[a-z]*\s*$",
                          re.I | re.M)


def literal_kpis(sv_source: str) -> set[str]:
    """§17.2696 — the KPI names a SystemVerilog testbench prints as constants."""
    return {m.group(1) for m in _KPI_LITERAL.finditer(sv_source or "")}


def literal_lets(netlist: str) -> set[str]:
    """§17.2696 — the ngspice vectors a netlist sets to a constant with `let`."""
    return {m.group(1).lower() for m in _LET_LITERAL.finditer(netlist or "")}


def drop_unmeasured(measurements: dict[str, float], constants: set[str]) -> tuple[dict[str, float], list[str]]:
    """§17.2696 — the measurements without the ones the model's own code printed as constants, and a gap for each:
    a sizing loop graded by measurement code the model writes converged on `KPI wrap_count=16`. Still the guard for
    analog netlists (the model writes the `.meas`/`let` lines) and for digital sources from before §17.2972; a digital
    sizing now runs under the engine's own measurement harness (`measure_harness`), where nothing the model's code
    prints is read."""
    faked = sorted(k for k in measurements if k in constants or k.lower() in constants)
    kept = {k: v for k, v in measurements.items() if k not in faked}
    return kept, [f"measurement {k!r} is printed as a constant, not measured by the simulation -- compute it from "
                  "the simulated signals" for k in faked]
