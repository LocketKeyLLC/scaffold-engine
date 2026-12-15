"""§17.2972 — the engine writes the digital measurement harness; the model's code only builds and drives the design.

Before (§17.2696 interim): the model wrote the whole testbench, including the ``$display("KPI <id>=...")`` lines the
sizing loop grades, so a printed constant (``KPI wrap_count=16``) converged; the guard dropped literal KPI lines, but
any computed-to-order value still passed. Now the model supplies

  * ``dut``       — the design;
  * ``stimulus``  — ``module stim(input logic clk, input logic rst_n)`` that instantiates the DUT and drives its
                    inputs (design-specific, so it stays the model's); it prints nothing and never ends the run;
  * ``measurements`` — for each spec constraint, WHAT to measure, chosen from the engine's vocabulary
                    (`KINDS`) over a signal expression in ``stim``'s scope (``u_dut.count == 0``);
  * ``clock_period_ns`` / ``run_cycles`` — the operating point the engine's clock and run length apply.

The engine generates ``module tb``: the clock, the reset (active-low ``rst_n``, released between edges), the stim
instance and the measurement logic, and it alone prints the KPIs -- on lines carrying a fresh per-run nonce, which are
the only lines read (`read_kpis`). The model's code is refused if it prints, ends the run, binds into or names the
harness (`refuse_model_code`), and each expression must parse in a small allow-listed grammar (`parse_expr`): it is
pasted into the harness only as ``u_stim.``-prefixed identifiers, numbers and operators, inside its own parentheses.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Any, Optional

HARNESS_TOP = "tb"
STIM_MODULE = "stim"
STIM_INSTANCE = "u_stim"

#: what the engine can measure; each reads one expression (``start``/``stop`` for an interval)
KINDS: dict[str, str] = {
    "cycles_until": "cycles from reset release until `expr` is first true (the cycle it turns true counts)",
    "cycles_between": "cycles from `start` first true to `stop` first true at or after it",
    "max": "largest value `expr` takes over the run",
    "min": "smallest value `expr` takes over the run",
    "count": "number of cycles `expr` is true",
    "final": "value of `expr` at the last cycle",
    "period_ns": "ns between the last two rising edges of the 1-bit `expr`",
    "frequency_hz": "1e9 / the ns between the last two rising edges of the 1-bit `expr`",
}

MAX_RUN_CYCLES = 1_000_000
DEFAULT_RUN_CYCLES = 1000

_TOKEN = re.compile(r"\s*(?:(?P<num>\d+'[sS]?[bBdDhH][0-9a-fA-F_]+|\d+)|(?P<id>[A-Za-z_][A-Za-z0-9_]*"
                    r"(?:\.[A-Za-z_][A-Za-z0-9_]*)*)|(?P<sel>\[\s*\d+\s*(?::\s*\d+\s*)?\])|"
                    r"(?P<op>===|!==|==|!=|<=|>=|&&|\|\||<<|>>|[<>!~&|^+\-*%()]))")

_KPI_LINE = re.compile(r"^KPIH (?P<nonce>[0-9a-f]{16}) (?P<name>[a-z_][a-z0-9_]*)=(?P<value>[-+]?(?:\d+\.?\d*|\.\d+)"
                       r"(?:[eE][-+]?\d+)?)\s*$")
_HARNESS_MARK = re.compile(r"// §17\.2972 engine measurement harness (?P<nonce>[0-9a-f]{16})")

#: the model's code may not print (only the harness's lines are KPIs), end the run, bind into or name the harness
_FORBIDDEN = [
    (re.compile(r"\$(?:display|write|strobe|monitor|fdisplay|fwrite|fstrobe|fmonitor)[bho]?\b"),
     "prints (only the engine's harness prints measurements)"),
    (re.compile(r"\$(?:finish|stop|exit)\b"), "ends the run (the harness ends it after run_cycles)"),
    (re.compile(r"\$root\b"), "reaches the harness through $root"),
    (re.compile(r"\bbind\b"), "binds code into another module"),
    (re.compile(r"\b" + HARNESS_TOP + r"\s*\."), "references the harness by name"),
    (re.compile(r"\bmodule\s+" + HARNESS_TOP + r"\b"), "defines the harness module `tb` itself"),
    (re.compile(r"`\s*include\b"), "includes a file"),
]


def _strip_comments(sv: str) -> str:
    return re.sub(r"/\*.*?\*/", " ", re.sub(r"//[^\n]*", " ", sv or ""), flags=re.S)


def refuse_printing(source: str) -> Optional[str]:
    """Why model-written design code may not run under the engine's harness (it prints, ends the run, binds into
    or names the harness), or None. Also applied to the formal stage's DUT rewrite before it is re-simulated."""
    text = _strip_comments(source)
    for pattern, why in _FORBIDDEN:
        m = pattern.search(text)
        if m:
            return f"the design code {why}: `{m.group(0).strip()}`"
    return None


def refuse_model_code(source: str) -> Optional[str]:
    """Why the model's DUT + stimulus is refused, or None."""
    why = refuse_printing(source)
    if why is not None:
        return why
    text = _strip_comments(source)
    if not re.search(r"\bmodule\s+" + STIM_MODULE + r"\s*(?:#\s*\([^)]*\)\s*)?\(", text):
        return f"no `module {STIM_MODULE}(input logic clk, input logic rst_n)` drives the design"
    return None


def parse_expr(expr: Any) -> str:
    """The expression in the harness's scope (every identifier prefixed ``u_stim.``), or ValueError naming what is
    not allowed. Identifiers, numbers, bit selects and operators only; parentheses balanced."""
    if not isinstance(expr, str) or not expr.strip() or len(expr) > 400:
        raise ValueError("an expression is a non-empty string of at most 400 characters")
    out: list[str] = []
    depth, pos = 0, 0
    while pos < len(expr):
        if not expr[pos:].strip():
            break
        m = _TOKEN.match(expr, pos)
        if m is None or m.end() == pos:
            raise ValueError(f"{expr[pos:].strip()[:20]!r} is not allowed in a measured expression")
        pos = m.end()
        if m.group("id"):
            out.append(f"{STIM_INSTANCE}.{m.group('id')}")
        elif m.group("num"):
            out.append(m.group("num"))
        elif m.group("sel"):
            out.append(m.group("sel").replace(" ", ""))
        else:
            op = m.group("op")
            depth += {"(": 1, ")": -1}.get(op, 0)
            if depth < 0:
                raise ValueError("unbalanced parentheses")
            out.append(op)
    if depth != 0:
        raise ValueError("unbalanced parentheses")
    if not out:
        raise ValueError("an empty expression")
    return " ".join(out)


@dataclass(frozen=True)
class Measurement:
    id: str
    kind: str
    exprs: tuple[str, ...]        # harness-scope expressions: (expr,) or (start, stop)


def parse_measurements(spec_json: dict[str, Any], raw: Any) -> tuple[list[Measurement], list[str]]:
    """The model's measurement choices checked against the spec and the vocabulary: ``(measurements, refusals)``.
    An id that is no spec constraint, an unknown kind or an expression outside the grammar is refused (a refusal
    is a gap fed back); a constraint without a measurement stays unmeasured (the constraint check says so)."""
    ids = {str(c.get("id")) for c in spec_json.get("constraints") or [] if c.get("id") is not None}
    out: list[Measurement] = []
    refusals: list[str] = []
    seen: set[str] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            refusals.append("a measurement is an object {id, kind, expr} (or {id, kind, start, stop})")
            continue
        mid, kind = str(item.get("id") or ""), str(item.get("kind") or "")
        if mid not in ids:
            refusals.append(f"measurement {mid!r} names no spec constraint")
            continue
        if mid in seen:
            refusals.append(f"measurement {mid!r} is declared twice")
            continue
        if kind not in KINDS:
            refusals.append(f"measurement {mid!r}: kind {kind!r} is not one of {', '.join(KINDS)}")
            continue
        try:
            exprs = ((parse_expr(item.get("start")), parse_expr(item.get("stop"))) if kind == "cycles_between"
                     else (parse_expr(item.get("expr")),))
        except ValueError as exc:
            refusals.append(f"measurement {mid!r}: {exc}")
            continue
        seen.add(mid)
        out.append(Measurement(mid, kind, exprs))
    if not isinstance(raw, list):
        refusals.append("`measurements` is a list: the engine measures only what it lists")
    return out, refusals


def operating_point(params: Any) -> tuple[float, int, list[str]]:
    """``(clock period ns, run cycles, refusals)`` from the model's ``clock_period_ns``/``run_cycles``."""
    params = params if isinstance(params, dict) else {}
    refusals: list[str] = []
    try:
        period = float(params.get("clock_period_ns", 10))
        if not 0.001 <= period <= 1e6:
            raise ValueError
    except (TypeError, ValueError):
        refusals.append("clock_period_ns is a number of ns between 0.001 and 1e6")
        period = 10.0
    try:
        cycles = int(params.get("run_cycles", DEFAULT_RUN_CYCLES))
        if not 1 <= cycles <= MAX_RUN_CYCLES:
            raise ValueError
    except (TypeError, ValueError):
        refusals.append(f"run_cycles is a whole number from 1 to {MAX_RUN_CYCLES}")
        cycles = DEFAULT_RUN_CYCLES
    return period, cycles, refusals


def new_nonce() -> str:
    return secrets.token_hex(8)


def build_harness(measurements: list[Measurement], *, clock_period_ns: float, run_cycles: int, nonce: str) -> str:
    """``module tb``: clock, reset, the stimulus instance, the measurement logic and the KPI lines."""
    if not re.fullmatch(r"[0-9a-f]{16}", nonce):
        raise ValueError("nonce is 16 lowercase hex characters")
    half = f"{clock_period_ns / 2:.6f}"
    quarter = f"{clock_period_ns / 4:.6f}"
    decl: list[str] = []
    step: list[str] = []
    edges: list[str] = []
    report: list[str] = []
    for i, m in enumerate(measurements):
        v = f"h_m{i}"
        e = m.exprs[0]
        if m.kind == "cycles_until":
            decl.append(f"  longint {v} = -1;")
            step.append(f"      if ({v} < 0 && ({e})) {v} = h_cycle;")
            report.append(f'    if ({v} >= 0) $display("KPIH {nonce} {m.id}=%0d", {v});')
        elif m.kind == "cycles_between":
            decl.append(f"  longint {v} = -1;\n  longint {v}_s = -1;")
            step.append(f"      if ({v}_s < 0 && ({e})) {v}_s = h_cycle;")
            step.append(f"      if ({v}_s >= 0 && {v} < 0 && ({m.exprs[1]})) {v} = h_cycle - {v}_s;")
            report.append(f'    if ({v} >= 0) $display("KPIH {nonce} {m.id}=%0d", {v});')
        elif m.kind in ("max", "min", "final"):
            better = {"max": ">", "min": "<"}.get(m.kind)
            decl.append(f"  longint {v} = 0;\n  bit {v}_seen = 1'b0;")
            cond = f"!{v}_seen || longint'({e}) {better} {v}" if better else "1'b1"
            step.append(f"      if ({cond}) begin {v} = longint'({e}); {v}_seen = 1'b1; end")
            report.append(f'    if ({v}_seen) $display("KPIH {nonce} {m.id}=%0d", {v});')
        elif m.kind == "count":
            decl.append(f"  longint {v} = 0;")
            step.append(f"      if ({e}) {v} = {v} + 1;")
            report.append(f'    $display("KPIH {nonce} {m.id}=%0d", {v});')
        elif m.kind in ("period_ns", "frequency_hz"):
            decl.append(f"  logic {v}_w;\n  assign {v}_w = |({e});\n  realtime {v}_a = -1.0;\n"
                        f"  realtime {v}_b = -1.0;")
            edges.append(f"  always @(posedge {v}_w) if (rst_n) begin {v}_a = {v}_b; {v}_b = $realtime; end")
            value = f"({v}_b - {v}_a)" if m.kind == "period_ns" else f"(1.0e9 / ({v}_b - {v}_a))"
            report.append(f'    if ({v}_a >= 0.0 && {v}_b > {v}_a) $display("KPIH {nonce} {m.id}=%0.6f", {value});')
        else:   # parse_measurements admits only KINDS
            raise ValueError(f"unknown measurement kind {m.kind!r}")
    lines = [
        f"// §17.2972 engine measurement harness {nonce}: generated by the engine, not the model",
        f"module {HARNESS_TOP};",
        "  logic clk = 1'b0;",
        "  logic rst_n = 1'b0;",
        "  longint h_cycle = 0;",
        *decl,
        f"  always #({half}) clk = ~clk;",
        f"  {STIM_MODULE} {STIM_INSTANCE} (.clk(clk), .rst_n(rst_n));",
        "  always @(negedge clk) begin",
        "    if (rst_n) begin",
        "      h_cycle = h_cycle + 1;",
        *step,
        "    end",
        "  end",
        *edges,
        "  initial begin",
        "    repeat (2) @(negedge clk);",
        f"    #({quarter}) rst_n = 1'b1;",
        f"    repeat ({run_cycles}) @(negedge clk);",
        "    @(posedge clk);",
        *report,
        "    $finish;",
        "  end",
        "endmodule",
    ]
    return "\n".join(lines) + "\n"


def assemble(design_code: str, harness: str) -> str:
    """The run's whole source: one timescale for every module, the model's DUT + stimulus, the engine's harness."""
    return "`timescale 1ns/1ps\n" + design_code.rstrip() + "\n\n" + harness


def read_kpis(stdout: str, nonce: str) -> dict[str, float]:
    """The harness's own KPI lines (this run's nonce) -- every other line, a model-printed one included, is not
    a measurement."""
    out: dict[str, float] = {}
    for raw in (stdout or "").splitlines():
        m = _KPI_LINE.match(raw.strip())
        if m and m.group("nonce") == nonce:
            out[m.group("name")] = float(m.group("value"))
    return out


def harness_nonce(source: str) -> Optional[str]:
    """The nonce of the engine harness in a stored source, or None (a source from before §17.2972)."""
    m = _HARNESS_MARK.search(source or "")
    return m.group("nonce") if m else None


__all__ = [
    "KINDS",
    "Measurement",
    "assemble",
    "build_harness",
    "harness_nonce",
    "new_nonce",
    "operating_point",
    "parse_expr",
    "parse_measurements",
    "read_kpis",
    "refuse_model_code",
    "refuse_printing",
]
