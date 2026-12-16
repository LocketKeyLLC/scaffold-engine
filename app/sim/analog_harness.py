"""§17.3080 — the engine writes the analog measurement harness; the model's netlist only builds and drives the circuit.

Before (§17.2696 interim): the model wrote the ngspice ``.control`` block, its ``meas``/``let``/``print`` lines and so
the very numbers the sizing loop grades; the guard dropped only ``let x = <constant>``. Now the model supplies

  * ``netlist``      — circuit cards only: elements, the sources that stimulate the circuit, ``.model``/``.subckt``/
                       ``.param`` and friends (`ALLOWED_DOT_CARDS`). No ``.control``, no ``.meas``, no analysis card,
                       no ``print``/``echo``/``write``, no ``shell``/``system``, no ``.include`` outside the run's
                       directory (`refuse_model_netlist`);
  * ``analyses``     — optional sweep settings: ``{"ac": {fstart, fstop, points_per_decade}, "tran": {step, stop}}``;
  * ``measurements`` — for each spec constraint, WHAT to measure, chosen from the engine's catalogue (`KINDS`) with
                       parameters; every node and source named is checked against the netlist's own cards.

The engine expands each choice into the analyses and the ``meas``/``let`` lines (`build_harness`), using vector
names that carry a fresh per-run nonce, and it alone prints the results, on ``k_<nonce>_<i> = <value>`` lines
(``set numdgt=12``). Only those lines are read (`read_kpis`): a line the circuit's output happens to carry, or one
printed for another nonce, is not a measurement.
"""
from __future__ import annotations

import math
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Optional

from app.sim._untrusted import refuse_netlist

HARNESS_MARK = "§17.3080 engine analog measurement harness"
_HARNESS_MARK = re.compile(re.escape(HARNESS_MARK) + r" (?P<nonce>[0-9a-f]{16})")

#: 20*log10(1/sqrt(2)): the half-power point a "-3 dB" corner really is
_HALF_POWER_DB = -3.0103

MAX_NETLIST_CHARS = 200_000
MAX_MEASUREMENTS = 64
MAX_TRAN_POINTS = 2_000_000


@dataclass(frozen=True)
class Param:
    """One parameter of a catalogue measurement. ``type``: node | source | vsource | freq | time | pct | count |
    choice."""
    type: str
    required: bool = True
    default: Any = None
    choices: tuple[str, ...] = ()
    doc: str = ""


def _p(type_: str, doc: str = "", *, default: Any = None, required: Optional[bool] = None,
       choices: tuple[str, ...] = ()) -> Param:
    return Param(type_, default is None if required is None else required, default, choices, doc)


_OUT = _p("node", "the output node")
_IN = _p("node", "the input node the gain is taken relative to (omit: relative to a 1 V AC source)", required=False)
_NODE = _p("node", "the node measured")
_TSTART = _p("time", "where the window starts, s (default 0)", default=0.0)
_TEND = _p("time", "where the window ends, s (default: the transient's stop time)", required=False)

#: kind -> (analysis, what it measures, parameters). The whole contract: nothing outside it is measured.
KINDS: dict[str, tuple[str, str, dict[str, Param]]] = {
    # --- operating point
    "dc_voltage": ("op", "DC operating-point voltage of `node` (minus `ref`), V",
                   {"node": _NODE, "ref": _p("node", "reference node (default ground)", default="0")}),
    "dc_current": ("op", "DC current through voltage source `source` (ngspice sign: + into its first node), A",
                   {"source": _p("vsource", "a voltage source of the netlist")}),
    "supply_power": ("op", "DC power delivered by voltage source `source`, W (positive when it supplies power)",
                     {"source": _p("vsource", "a voltage source of the netlist")}),
    # --- small signal (one AC sweep)
    "gain_db_at": ("ac", "gain |v(out)/v(in)| in dB at `freq`", {"out": _OUT, "in": _IN, "freq": _p("freq")}),
    "gain_at": ("ac", "gain |v(out)/v(in)| (linear) at `freq`", {"out": _OUT, "in": _IN, "freq": _p("freq")}),
    "phase_at": ("ac", "phase of v(out)/v(in) in degrees at `freq` (unwrapped from the sweep start)",
                 {"out": _OUT, "in": _IN, "freq": _p("freq")}),
    "bandwidth_3db": ("ac", "frequency, Hz, where the gain is 3.01 dB below its value at `ref_freq` "
                            "(`direction` fall: low-pass, ref at the sweep start; rise: high-pass, ref at the end)",
                      {"out": _OUT, "in": _IN,
                       "direction": _p("choice", "fall | rise", default="fall", choices=("fall", "rise")),
                       "ref_freq": _p("freq", "frequency the passband gain is read at", required=False)}),
    "unity_gain_freq": ("ac", "frequency, Hz, where |v(out)/v(in)| falls through 1 (0 dB)", {"out": _OUT, "in": _IN}),
    "phase_margin": ("ac", "180 + phase of the loop gain v(out)/v(in) at its unity-gain frequency, degrees",
                     {"out": _OUT, "in": _IN}),
    "impedance": ("ac", "|(v(pos)-v(neg)) / i(source)| at `freq`, ohm (put a 0 V source in the branch as ammeter)",
                  {"pos": _p("node", "the + node"), "neg": _p("node", "the - node (default ground)", default="0"),
                   "source": _p("vsource", "the voltage source carrying the branch current"),
                   "freq": _p("freq")}),
    "output_impedance": ("ac", "|v(node)| for a 1 A AC test current the engine injects at `node` with every "
                               "top-level source's AC set to 0, at `freq`, ohm",
                         {"node": _NODE, "freq": _p("freq")}),
    # --- transient (one tran run; the model's sources supply the step / sine)
    "rise_time": ("tran", "time between `low_pct` and `high_pct` of a rising transition from v(t_start) to the "
                          "final value, s",
                  {"node": _NODE, "low_pct": _p("pct", default=10.0), "high_pct": _p("pct", default=90.0),
                   "t_start": _TSTART}),
    "fall_time": ("tran", "time between `high_pct` and `low_pct` of a falling transition from v(t_start) to the "
                          "final value, s",
                  {"node": _NODE, "low_pct": _p("pct", default=10.0), "high_pct": _p("pct", default=90.0),
                   "t_start": _TSTART}),
    "overshoot_pct": ("tran", "peak beyond the final value as % of the step from v(t_start)",
                      {"node": _NODE, "t_start": _TSTART}),
    "settling_time": ("tran", "time from `t_start` until the response stays within `pct` % of the step around "
                              "the final value, s",
                      {"node": _NODE, "pct": _p("pct", default=2.0), "t_start": _TSTART}),
    "delay": ("tran", "time from `from_node` crossing `pct` % of its step to `to_node` crossing `pct` % of its, s",
              {"from_node": _NODE, "to_node": _NODE, "pct": _p("pct", default=50.0), "t_start": _TSTART}),
    "max_voltage": ("tran", "largest v(node) in the window, V", {"node": _NODE, "t_start": _TSTART, "t_end": _TEND}),
    "min_voltage": ("tran", "smallest v(node) in the window, V", {"node": _NODE, "t_start": _TSTART, "t_end": _TEND}),
    "peak_to_peak": ("tran", "max - min of v(node) in the window, V",
                     {"node": _NODE, "t_start": _TSTART, "t_end": _TEND}),
    "average_voltage": ("tran", "time average of v(node) in the window, V",
                        {"node": _NODE, "t_start": _TSTART, "t_end": _TEND}),
    "rms_voltage": ("tran", "RMS of v(node) in the window, V", {"node": _NODE, "t_start": _TSTART, "t_end": _TEND}),
    "frequency": ("tran", "oscillation frequency of v(node), Hz: `cycles` / the time between rising crossings of "
                          "the window's mid level",
                  {"node": _NODE, "cycles": _p("count", default=1), "t_start": _TSTART}),
    "thd_pct": ("tran", "total harmonic distortion of v(node) at fundamental `freq`, % (harmonics 2.."
                        "`harmonics`-1, over the last period of the run)",
                {"node": _NODE, "freq": _p("freq"), "harmonics": _p("count", default=10)}),
    # --- noise (one noise analysis per measurement)
    "noise_integrated": ("noise", "output noise of v(out) (minus `ref`) integrated from `fstart` to `fstop`, V rms",
                         {"out": _OUT, "ref": _p("node", "reference node (default ground)", default="0"),
                          "source": _p("source", "the input source the noise is referred to"),
                          "fstart": _p("freq"), "fstop": _p("freq")}),
}

#: analysis order inside the control block; output_impedance runs last because it zeroes the circuit's AC sources
_GROUP_ORDER = ("op", "ac", "tran", "noise", "zout")

# ------------------------------------------------------------------ the model's netlist

#: element letters a model netlist may use (no XSPICE `A`, no `N`/`O`/`P`/`U`/`Y` devices)
_ELEMENTS = set("rclkviefghbdqmjztswx")
#: dot-cards a model netlist may use; analyses, .control, .meas, .print/.save/.probe/.four/.end-mid-file are refused
ALLOWED_DOT_CARDS = frozenset({".model", ".subckt", ".ends", ".param", ".ic", ".nodeset", ".options", ".option",
                               ".opt", ".temp", ".global", ".func", ".include", ".inc", ".lib", ".endl", ".title",
                               ".end"})
#: ngspice interactive commands: refused as the first word of any line, whatever letter they start with
_CONTROL_WORDS = frozenset({
    "print", "echo", "write", "wrdata", "wrs2p", "shell", "system", "meas", "measure", "let", "set", "unset",
    "run", "source", "load", "cd", "codemodel", "alter", "altermod", "save", "plot", "quit", "exit", "op", "ac",
    "tran", "dc", "noise", "fourier", "fft", "display", "setplot", "linearize", "listing", "edit", "hardcopy",
    "asciiplot", "sysinfo", "reset", "alias", "define", "compose", "destroy", "remcirc", "if", "while", "repeat",
    "dowhile", "foreach", "goto", "label", "end", "bg", "rusage", "setcirc", "status", "stop", "trace", "iplot",
    "step", "resume", "show", "showmod", "spec", "pz", "tf", "sens", "disto", "sp", "pss", "inventory", "rehash",
    "version", "where", "strcmp", "cross", "deftype", "settype", "transpose", "unlet", "wrnodev", "gnuplot",
    "eprint", "eprvcd", "mc_source", "snload", "snsave", "psd", "check", "optran", "devhelp", "help",
})
_SHELL_WORD = re.compile(r"\b(?:shell|system)\b", re.I)
_NAME = re.compile(r"^[a-z0-9_]+(?:\.[a-z0-9_]+)*$")
_KEYWORDS = frozenset({"poly", "value", "vol", "cur", "table", "laplace", "dc", "ac", "pulse", "sin", "exp", "pwl",
                       "sffm", "am", "trnoise", "trrandom", "distof1", "distof2", "off", "on", "ic", "m", "temp",
                       "dtemp", "area"})


def _strip_inline(line: str) -> str:
    """A card without its inline comment (`;` anywhere, `$` after whitespace)."""
    line = line.split(";", 1)[0]
    return re.split(r"\s\$", line, maxsplit=1)[0]


def _cards(netlist: str) -> list[str]:
    """The netlist's cards: comments dropped, ``+`` continuations joined, inline comments stripped."""
    cards: list[str] = []
    for raw in (netlist or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("*"):
            continue
        s = _strip_inline(s).strip()
        if not s:
            continue
        if s.startswith("+") and cards:
            cards[-1] += " " + s[1:].strip()
        else:
            cards.append(s)
    return cards


@dataclass
class NetlistFacts:
    """What the measurement parameters may name: top-level nodes and the sources with their two nodes."""
    nodes: set[str] = field(default_factory=set)
    vsources: dict[str, tuple[str, str]] = field(default_factory=dict)
    isources: dict[str, tuple[str, str]] = field(default_factory=dict)
    instances: set[str] = field(default_factory=set)


def _element_nodes(tokens: list[str]) -> list[str]:
    """The node tokens of one element card (generous: an unknown position counts as a node)."""
    letter = tokens[0][0]
    rest = [t for t in tokens[1:] if "=" not in t and "(" not in t]
    if letter in "rclvidbw":
        return rest[:2]
    if letter in "fh":
        return rest[:2]
    if letter in "eg":
        return [t for t in rest[:4] if t not in _KEYWORDS][:4]
    if letter in "qjz":
        return rest[:3]
    if letter in "mts":
        return rest[:4]
    if letter == "x":
        return rest[:-1]        # the last bare token is the subcircuit name
    return []


def netlist_facts(netlist: str) -> NetlistFacts:
    facts = NetlistFacts()
    depth = 0
    for card in _cards(netlist):
        tokens = card.lower().replace("(", " ( ").replace(")", " ) ").split()
        tokens = [t for t in tokens if t not in ("(", ")")] if tokens and tokens[0][0] in "vi" else card.lower().split()
        head = tokens[0]
        if head == ".subckt":
            depth += 1
            continue
        if head == ".ends":
            depth = max(0, depth - 1)
            continue
        if depth or head.startswith("."):
            continue
        nodes = _element_nodes(tokens)
        facts.nodes.update(n for n in nodes if _NAME.match(n))
        if head[0] == "v" and len(nodes) == 2:
            facts.vsources[head] = (nodes[0], nodes[1])
        elif head[0] == "i" and len(nodes) == 2:
            facts.isources[head] = (nodes[0], nodes[1])
        elif head[0] == "x":
            facts.instances.add(head)
    facts.nodes.discard("gnd")
    facts.nodes.add("0")
    return facts


def _include_outside(path: str) -> bool:
    p = path.strip().strip("'\"")
    return not p or p.startswith(("/", "~", "\\")) or ".." in re.split(r"[/\\]", p) or ":" in p


def refuse_model_netlist(netlist: str) -> Optional[str]:
    """Why the model's netlist may not run under the engine's harness, or None. Allow-listed: element cards of the
    known letters and the `ALLOWED_DOT_CARDS`; any ngspice command word as a line's first word, the words
    ``shell``/``system`` anywhere, and an include outside the run's directory are refused."""
    if not isinstance(netlist, str) or not netlist.strip():
        return "the netlist is empty"
    if len(netlist) > MAX_NETLIST_CHARS:
        return f"the netlist is longer than {MAX_NETLIST_CHARS} characters"
    why = refuse_netlist(netlist)
    if why:
        return why
    cards = _cards(netlist)
    for n, card in enumerate(cards):
        if _SHELL_WORD.search(card):
            return f"the netlist names a shell escape: `{card[:60]}`"
        first = card.split()[0].lower()
        if first in _CONTROL_WORDS:
            return f"the netlist carries the ngspice command `{first}` (the engine owns analyses, measurements " \
                   "and printing)"
        if first.startswith("."):
            if first not in ALLOWED_DOT_CARDS:
                return f"the netlist uses `{first}` (the engine owns .control, analyses, .meas and printing; a " \
                       f"netlist may use {', '.join(sorted(ALLOWED_DOT_CARDS - {'.end'}))})"
            if first == ".end" and n != len(cards) - 1:
                return "the netlist has `.end` before its last card"
            if first in (".include", ".inc", ".lib"):
                arg = card.split(None, 1)[1] if len(card.split(None, 1)) > 1 else ""
                if first == ".lib" and not arg.strip():
                    continue
                if _include_outside(arg.split()[0] if arg.split() else ""):
                    return f"the netlist includes `{arg.strip()[:60]}`, outside the run's own directory"
            continue
        if first[0] not in _ELEMENTS or first == "end":
            return f"the netlist has the card `{card[:60]}`, which is not an element of a known kind"
    return None


def circuit_cards(netlist: str) -> str:
    """The model's netlist as pasted into the run: every line kept, a final ``.end`` dropped (the engine ends it)."""
    lines = (netlist or "").rstrip().splitlines()
    while lines and (not lines[-1].strip() or lines[-1].strip().lower() == ".end"):
        lines.pop()
    return "\n".join(lines)


# ------------------------------------------------------------------ the model's measurement choices

@dataclass(frozen=True)
class Measurement:
    id: str
    kind: str
    params: tuple[tuple[str, Any], ...]

    def get(self, name: str) -> Any:
        return dict(self.params).get(name)


@dataclass(frozen=True)
class Analyses:
    ac_fstart: float = 1.0
    ac_fstop: float = 1e9
    ac_ppd: int = 100
    tran_step: Optional[float] = None
    tran_stop: Optional[float] = None


def _number(v: Any, what: str, lo: float, hi: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ValueError(f"{what} is a number")
    try:
        f = float(v)
    except ValueError:
        raise ValueError(f"{what} is a number (plain, no SPICE suffix)") from None
    if not math.isfinite(f) or not lo <= f <= hi:
        raise ValueError(f"{what} is a number from {lo:g} to {hi:g}")
    return f


def parse_analyses(raw: Any) -> tuple[Analyses, list[str]]:
    """The sweep settings the model may set, bounded; ``(analyses, refusals)``."""
    raw = raw if isinstance(raw, dict) else {}
    refusals: list[str] = []
    for key in raw:
        if key not in ("ac", "tran"):
            refusals.append(f"analyses.{key} is not a setting (ac, tran)")
    kw: dict[str, Any] = {}
    ac = raw.get("ac") if isinstance(raw.get("ac"), dict) else {}
    tran = raw.get("tran") if isinstance(raw.get("tran"), dict) else {}
    for key, name, lo, hi in (("fstart", "ac_fstart", 1e-3, 1e12), ("fstop", "ac_fstop", 1e-3, 1e12),
                              ("points_per_decade", "ac_ppd", 1, 1000)):
        if key in ac:
            try:
                kw[name] = _number(ac[key], f"analyses.ac.{key}", lo, hi)
            except ValueError as exc:
                refusals.append(str(exc))
    if "ac_ppd" in kw:
        kw["ac_ppd"] = int(kw["ac_ppd"])
    for key in ("step", "stop"):
        if key in tran:
            try:
                kw[f"tran_{key}"] = _number(tran[key], f"analyses.tran.{key}", 1e-15, 1e3)
            except ValueError as exc:
                refusals.append(str(exc))
    a = Analyses(**kw)
    if a.ac_fstart >= a.ac_fstop:
        refusals.append("analyses.ac.fstart is below analyses.ac.fstop")
    if a.tran_stop is not None and a.tran_step is None:
        a = Analyses(a.ac_fstart, a.ac_fstop, a.ac_ppd, a.tran_stop / 1000.0, a.tran_stop)
    if a.tran_step is not None and a.tran_stop is not None:
        if a.tran_step >= a.tran_stop:
            refusals.append("analyses.tran.step is below analyses.tran.stop")
        elif a.tran_stop / a.tran_step > MAX_TRAN_POINTS:
            refusals.append(f"analyses.tran: stop/step is at most {MAX_TRAN_POINTS} points")
    return a, refusals


def _check_param(kind: str, name: str, p: Param, value: Any, facts: NetlistFacts) -> Any:
    what = f"{name}"
    if p.type == "node":
        v = str(value).strip().lower() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
        if v == "gnd":
            v = "0"
        if not _NAME.match(v):
            raise ValueError(f"{what} {value!r} is not a node name")
        if v not in facts.nodes and v.split(".", 1)[0] not in facts.instances:
            raise ValueError(f"{what} {value!r} is not a node of the netlist")
        return v
    if p.type in ("source", "vsource"):
        v = str(value).strip().lower() if isinstance(value, str) else ""
        pool = facts.vsources if p.type == "vsource" else {**facts.vsources, **facts.isources}
        if v not in pool:
            names = ", ".join(sorted(pool)) or "none"
            raise ValueError(f"{what} {value!r} is not a top-level {'voltage ' if p.type == 'vsource' else ''}"
                             f"source of the netlist ({names})")
        return v
    if p.type == "freq":
        return _number(value, what, 1e-3, 1e12)
    if p.type == "time":
        return _number(value, what, 0.0, 1e3)
    if p.type == "pct":
        return _number(value, what, 1e-6, 100.0 - 1e-6)
    if p.type == "count":
        return int(_number(value, what, 1, 50))
    if p.type == "choice":
        v = str(value).strip().lower()
        if v not in p.choices:
            raise ValueError(f"{what} is one of {', '.join(p.choices)}")
        return v
    raise ValueError(f"{kind}: unknown parameter type {p.type}")   # pragma: no cover - KINDS is static


def parse_measurements(spec_json: dict[str, Any], raw: Any, netlist: str,
                       analyses: Analyses) -> tuple[list[Measurement], list[str]]:
    """The model's measurement choices checked against the spec, the catalogue and the netlist:
    ``(measurements, refusals)``. A refusal is a gap fed back; a constraint without a measurement stays unmeasured."""
    ids = {str(c.get("id")) for c in spec_json.get("constraints") or [] if c.get("id") is not None}
    facts = netlist_facts(netlist)
    out: list[Measurement] = []
    refusals: list[str] = []
    seen: set[str] = set()
    if not isinstance(raw, list):
        return [], ["`measurements` is a list: the engine measures only what it lists"]
    for item in raw[:MAX_MEASUREMENTS]:
        if not isinstance(item, dict):
            refusals.append("a measurement is an object {id, kind, <parameters>}")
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
        analysis, _, spec = KINDS[kind]
        extra = sorted(set(item) - set(spec) - {"id", "kind"})
        if extra:
            refusals.append(f"measurement {mid!r}: {kind} takes no {', '.join(extra)} "
                            f"(it takes {', '.join(spec) or 'nothing'})")
            continue
        params: dict[str, Any] = {}
        try:
            for name, p in spec.items():
                if item.get(name) is None:
                    if p.required:
                        raise ValueError(f"{name} is required")
                    if p.default is not None:
                        params[name] = p.default
                    continue
                params[name] = _check_param(kind, name, p, item[name], facts)
            _check_kind(kind, params, analyses)
        except ValueError as exc:
            refusals.append(f"measurement {mid!r} ({kind}): {exc}")
            continue
        seen.add(mid)
        out.append(Measurement(mid, kind, tuple(sorted(params.items()))))
    if len(raw) > MAX_MEASUREMENTS:
        refusals.append(f"at most {MAX_MEASUREMENTS} measurements")
    return out, refusals


def _check_kind(kind: str, params: dict[str, Any], analyses: Analyses) -> None:
    analysis = KINDS[kind][0]
    if analysis == "tran":
        if analyses.tran_stop is None:
            raise ValueError("a transient measurement needs analyses.tran.stop (and step)")
        for t in ("t_start", "t_end"):
            if t in params and params[t] >= analyses.tran_stop:
                raise ValueError(f"{t} is before analyses.tran.stop")
        if "t_end" in params and params["t_end"] <= params.get("t_start", 0.0):
            raise ValueError("t_end is after t_start")
        if kind == "thd_pct" and analyses.tran_stop < 1.0 / params["freq"]:
            raise ValueError("the transient run is shorter than one period of freq")
    if kind in ("rise_time", "fall_time") and params["low_pct"] >= params["high_pct"]:
        raise ValueError("low_pct is below high_pct")
    if kind == "noise_integrated" and params["fstart"] >= params["fstop"]:
        raise ValueError("fstart is below fstop")
    if kind in ("dc_voltage", "noise_integrated") and params.get("ref") == params.get("node", params.get("out")):
        raise ValueError("the node and its reference are the same")


# ------------------------------------------------------------------ the engine's harness

def new_nonce() -> str:
    return secrets.token_hex(8)


def _num(x: float) -> str:
    return f"{x:.12g}"


def _v(node: str, ref: str = "0") -> str:
    return f"v({node})" if ref == "0" else f"(v({node})-v({ref}))"


def _h(m: Measurement) -> str:
    """The small-signal transfer v(out)/v(in) (or v(out) against a 1 V AC source)."""
    return f"v({m.get('out')})/v({m.get('in')})" if m.get("in") else f"v({m.get('out')})"


def _group(m: Measurement) -> str:
    return "zout" if m.kind == "output_impedance" else KINDS[m.kind][0]


def _expand(m: Measurement, i: int, nonce: str, an: Analyses, state: dict[str, int]) -> list[str]:
    """The control lines that leave this measurement's value in ``k_<nonce>_<i>`` (or leave it undefined when the
    simulation could not produce it), then print it."""
    k = f"k_{nonce}_{i}"
    w = f"w_{nonce}_{i}_"
    g = m.get
    out: list[str] = []
    if m.kind == "dc_voltage":
        out.append(f"let {k} = {_v(g('node'), g('ref'))}")
    elif m.kind == "dc_current":
        out.append(f"let {k} = i({g('source')})")
    elif m.kind == "supply_power":
        p, n = state_vsrc(state, g("source"))
        out.append(f"let {k} = -({_v(p, n) if p != '0' else '(0-v(' + n + '))'})*i({g('source')})")
    elif m.kind in ("gain_db_at", "gain_at", "phase_at"):
        fn = {"gain_db_at": "db({})", "gain_at": "mag({})", "phase_at": "180/pi*cph({})"}[m.kind]
        out += [f"let {w}g = {fn.format(_h(m))}", f"meas ac {w}m find {w}g at={_num(g('freq'))}",
                f"let {k} = {w}m"]
    elif m.kind == "bandwidth_3db":
        direction = g("direction")
        if g("ref_freq") is not None:
            ref_line = f"meas ac {w}r find {w}g at={_num(g('ref_freq'))}"
        else:   # the sweep's first (low-pass) or last (high-pass) point: an `at=` on the very edge misses it
            ref_line = f"let {w}r = {w}g[0]" if direction == "fall" else f"let {w}r = {w}g[length({w}g)-1]"
        out += [f"let {w}g = db({_h(m)})", ref_line,
                f"let {w}n = {w}g - {w}r", f"meas ac {w}m when {w}n={_HALF_POWER_DB} {direction}=1",
                f"let {k} = {w}m"]
    elif m.kind == "unity_gain_freq":
        out += [f"let {w}g = db({_h(m)})", f"meas ac {w}m when {w}g=0 fall=1", f"let {k} = {w}m"]
    elif m.kind == "phase_margin":
        out += [f"let {w}g = db({_h(m)})", f"let {w}p = 180/pi*cph({_h(m)})",
                f"meas ac {w}m find {w}p when {w}g=0 fall=1", f"let {k} = 180 + {w}m"]
    elif m.kind == "impedance":
        out += [f"let {w}z = mag({_v(g('pos'), g('neg'))}/i({g('source')}))",
                f"meas ac {w}m find {w}z at={_num(g('freq'))}", f"let {k} = {w}m"]
    elif m.kind == "output_impedance":
        inj = f"i_z{nonce}_{i}"
        for src in sorted(state_sources(state)):
            out.append(f"alter @{src}[acmag] = 0")
        out += [f"alter @{inj}[acmag] = 1", _ac_line(an, [g("freq")]),
                f"let {w}z = mag(v({g('node')}))", f"meas ac {w}m find {w}z at={_num(g('freq'))}",
                f"let {k} = {w}m", f"alter @{inj}[acmag] = 0"]
    elif m.kind in ("rise_time", "fall_time", "overshoot_pct", "settling_time"):
        ts = g("t_start")
        out += _normalised(w + "n", g("node"), ts, an)
        if m.kind in ("rise_time", "fall_time"):
            cmp = "gt" if m.kind == "rise_time" else "lt"
            out += [f"meas tran {w}1 when {w}n={_num(g('low_pct') / 100)} rise=1 td={_num(ts)}",
                    f"meas tran {w}2 when {w}n={_num(g('high_pct') / 100)} rise=1 td={_num(ts)}",
                    f"let {w}d = {w}nb - {w}na", f"if {w}d {cmp} 0", f"let {k} = {w}2 - {w}1", "end"]
        elif m.kind == "overshoot_pct":
            out += [f"meas tran {w}x max {w}n from={_num(ts)}", f"let {k} = 100*({w}x - 1)"]
        else:
            band = g("pct") / 100
            out += [f"let {w}1 = -1", f"let {w}2 = -1",
                    f"meas tran {w}1 when {w}n={_num(1 - band)} rise=last td={_num(ts)}",
                    f"meas tran {w}2 when {w}n={_num(1 + band)} fall=last td={_num(ts)}",
                    f"let {w}m = {w}1*({w}1 ge {w}2) + {w}2*({w}2 gt {w}1)",
                    f"if {w}m ge 0", f"let {k} = {w}m - {_num(ts)}", "end"]
    elif m.kind == "delay":
        ts, frac = g("t_start"), _num(g("pct") / 100)
        out += _normalised(w + "a", g("from_node"), ts, an) + _normalised(w + "b", g("to_node"), ts, an)
        out += [f"meas tran {w}1 when {w}a={frac} cross=1 td={_num(ts)}",
                f"meas tran {w}2 when {w}b={frac} cross=1 td={_num(ts)}", f"let {k} = {w}2 - {w}1"]
    elif m.kind in ("max_voltage", "min_voltage", "peak_to_peak", "average_voltage", "rms_voltage"):
        fn = {"max_voltage": "max", "min_voltage": "min", "peak_to_peak": "pp", "average_voltage": "avg",
              "rms_voltage": "rms"}[m.kind]
        te = g("t_end") if g("t_end") is not None else an.tran_stop
        out += [f"meas tran {w}m {fn} v({g('node')}) from={_num(g('t_start'))} to={_num(te)}", f"let {k} = {w}m"]
    elif m.kind == "frequency":
        ts, n = g("t_start"), g("cycles")
        out += [f"meas tran {w}h max v({g('node')}) from={_num(ts)}",
                f"meas tran {w}l min v({g('node')}) from={_num(ts)}",
                f"let {w}s = v({g('node')}) - ({w}h + {w}l)/2",
                f"meas tran {w}1 when {w}s=0 rise=1 td={_num(ts)}",
                f"meas tran {w}2 when {w}s=0 rise={n + 1} td={_num(ts)}", f"let {k} = {n}/({w}2 - {w}1)"]
    elif m.kind == "thd_pct":
        state["fourier"] = state.get("fourier", 0) + 1
        vec = f"fourier{state['fourier']}1"
        h = g("harmonics")
        out += [f"set nfreqs={h}", f"fourier {_num(g('freq'))} v({g('node')})", f"let {w}h = {vec}[1]",
                f"let {w}r = {w}h[2,{h - 1}]",
                f"let {k} = 100*sqrt(mean({w}r*{w}r)*length({w}r))/{w}h[1]"]
    elif m.kind == "noise_integrated":
        outv = f"v({g('out')})" if g("ref") == "0" else f"v({g('out')},{g('ref')})"
        out += [f"noise {outv} {g('source')} dec 50 {_num(g('fstart'))} {_num(g('fstop'))}",
                f"let {k} = onoise_total"]
    else:   # parse_measurements admits only KINDS
        raise ValueError(f"unknown measurement kind {m.kind!r}")
    out.append(f"print {k}")
    return out


def _normalised(name: str, node: str, ts: float, an: Analyses) -> list[str]:
    """``name`` = (v(node) - v(t_start)) / (v(end) - v(t_start)): 0 at the start, 1 at the final value."""
    return [f"meas tran {name}a find v({node}) at={_num(ts)}",
            f"meas tran {name}b find v({node}) at={_num(an.tran_stop or 0.0)}",
            f"let {name} = (v({node}) - {name}a)/({name}b - {name}a)"]


def _ac_line(an: Analyses, freqs: list[Optional[float]]) -> str:
    fs = [f for f in freqs if f is not None]
    # a frequency read with `at=` lies strictly inside the sweep: the sweep's float end points can miss it by an ulp
    lo = min([an.ac_fstart, *(f / 1.05 for f in fs)])
    hi = max([an.ac_fstop, *(f * 1.05 for f in fs)])
    return f"ac dec {an.ac_ppd} {_num(lo)} {_num(hi)}"


def state_vsrc(state: dict[str, Any], name: str) -> tuple[str, str]:
    return state["vsources"][name]


def state_sources(state: dict[str, Any]) -> list[str]:
    return list(state["vsources"]) + list(state["isources"])


def build_harness(measurements: list[Measurement], netlist: str, analyses: Analyses, nonce: str) -> str:
    """The engine's cards (a test-current source per output-impedance measurement) and its ``.control`` block:
    each analysis run once, the measurement lines, and the KPI prints."""
    if not re.fullmatch(r"[0-9a-f]{16}", nonce):
        raise ValueError("nonce is 16 lowercase hex characters")
    facts = netlist_facts(netlist)
    state: dict[str, Any] = {"vsources": facts.vsources, "isources": facts.isources}
    cards: list[str] = []
    control: list[str] = [".control", "set numdgt=12"]
    indexed = list(enumerate(measurements))
    for group in _GROUP_ORDER:
        members = [(i, m) for i, m in indexed if _group(m) == group]
        if not members:
            continue
        if group == "op":
            control.append("op")
        elif group == "ac":
            control.append(_ac_line(analyses, [m.get("freq") or m.get("ref_freq") for _, m in members]))
        elif group == "tran":
            step, stop = analyses.tran_step, analyses.tran_stop
            control.append(f"tran {_num(step or 0)} {_num(stop or 0)} 0 {_num(step or 0)}")
        for i, m in members:
            if group == "zout":
                cards.append(f"i_z{nonce}_{i} 0 {m.get('node')} DC 0 AC 0")
            control += _expand(m, i, nonce, analyses, state)
    control += [".endc"]
    head = [f"* {HARNESS_MARK} {nonce}: generated by the engine, not the model"]
    return "\n".join(head + cards + control) + "\n"


def assemble(netlist: str, harness: str) -> str:
    """The run's whole netlist: the engine's title line, the model's circuit cards, the engine's cards + control
    block, ``.end``. ngspice reads a netlist's first line as its title, so the model's first card is never lost."""
    head, _, rest = harness.partition("\n")
    return f"{head}\n{circuit_cards(netlist)}\n{rest.rstrip()}\n.end\n"


_KPI_LINE = re.compile(r"^k_(?P<nonce>[0-9a-f]{16})_(?P<idx>\d+) = (?P<value>[-+]?(?:\d+\.?\d*|\.\d+)"
                       r"(?:[eE][-+]?\d+)?)$")


def read_kpis(stdout: str, nonce: str, measurements: list[Measurement]) -> dict[str, float]:
    """The harness's own KPI lines (this run's nonce, a known index), keyed by constraint id. Every other line --
    a ``meas`` echo, an ngspice message, anything the circuit's run printed -- is not a measurement."""
    out: dict[str, float] = {}
    for raw in (stdout or "").splitlines():
        m = _KPI_LINE.match(raw.strip())
        if not m or m.group("nonce") != nonce:
            continue
        idx = int(m.group("idx"))
        if idx >= len(measurements):
            continue
        value = float(m.group("value"))
        if math.isfinite(value):
            out[measurements[idx].id] = value
    return out


def harness_nonce(netlist: str) -> Optional[str]:
    """The nonce of the engine harness in a stored netlist, or None (a netlist from before §17.3080)."""
    m = _HARNESS_MARK.search(netlist or "")
    return m.group("nonce") if m else None


def catalogue_text() -> str:
    """The catalogue as the sizing prompt shows it: one line per kind with its parameters."""
    lines = []
    for kind, (analysis, what, params) in KINDS.items():
        ps = []
        for name, p in params.items():
            tag = name if p.required else f"{name}?"
            if p.default is not None:
                tag += f"={p.default}"
            ps.append(tag)
        lines.append(f"  - {kind} [{analysis if kind != 'output_impedance' else 'ac'}] ({', '.join(ps)}): {what}")
    return "\n".join(lines)


__all__ = [
    "ALLOWED_DOT_CARDS",
    "KINDS",
    "Analyses",
    "Measurement",
    "assemble",
    "build_harness",
    "catalogue_text",
    "circuit_cards",
    "harness_nonce",
    "netlist_facts",
    "new_nonce",
    "parse_analyses",
    "parse_measurements",
    "read_kpis",
    "refuse_model_netlist",
]
