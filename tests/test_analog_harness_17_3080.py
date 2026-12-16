"""§17.3080 — the engine writes the analog measurement harness: the model's netlist builds and drives the circuit and
the model CHOOSES measurements from a fixed catalogue; the engine expands them into analyses + meas/let lines with
nonce-named vectors, prints them itself, and reads only its own lines.

Pure expansion / refusal / reading tests: no simulator runs here. The same expansions were run by the real ngspice
sidecar image against analytic reference circuits (tests/integration/test_analog_harness_reference_17_3080.py)."""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.providers.base import ModelResponse
from app.sim import device_sizing as ds_mod
from app.sim.analog_harness import (
    KINDS,
    Analyses,
    assemble,
    build_harness,
    catalogue_text,
    harness_nonce,
    netlist_facts,
    parse_analyses,
    parse_measurements,
    read_kpis,
    refuse_model_netlist,
)
from app.sim.spec_store import SpecRow
from tests.conftest import make_mock_db

NONCE = "0123456789abcdef"
OTHER = "fedcba9876543210"
NET = ("* rc with source, load and a supply\nV1 src 0 DC 0 AC 1 PULSE(0 1 0 1n 1n 1 2)\nR_source src in 50\n"
       "R1 in out 1.5k\nC1 out 0 100n\nR_load out lprobe 100k\nVload lprobe 0 DC 0\nVdd vdd 0 DC 5\n"
       "Rdd vdd out 1meg\nX1 out vdd buf\n.subckt buf a b\nRi a inner 1k\nRo inner b 1k\n.ends\n.end\n")

#: one measurement of every catalogue kind, with parameters a model would give
EVERY = [
    {"id": "m_dc_voltage", "kind": "dc_voltage", "node": "out"},
    {"id": "m_dc_current", "kind": "dc_current", "source": "Vdd"},
    {"id": "m_supply_power", "kind": "supply_power", "source": "Vdd"},
    {"id": "m_gain_db_at", "kind": "gain_db_at", "out": "out", "in": "src", "freq": 1},
    {"id": "m_gain_at", "kind": "gain_at", "out": "out", "freq": 1000},
    {"id": "m_phase_at", "kind": "phase_at", "out": "out", "in": "src", "freq": 1000},
    {"id": "m_bandwidth_3db", "kind": "bandwidth_3db", "out": "out", "in": "src"},
    {"id": "m_unity_gain_freq", "kind": "unity_gain_freq", "out": "out", "in": "src"},
    {"id": "m_phase_margin", "kind": "phase_margin", "out": "out", "in": "src"},
    {"id": "m_impedance", "kind": "impedance", "pos": "src", "neg": "in", "source": "V1", "freq": 1},
    {"id": "m_output_impedance", "kind": "output_impedance", "node": "out", "freq": 1000},
    {"id": "m_rise_time", "kind": "rise_time", "node": "out"},
    {"id": "m_fall_time", "kind": "fall_time", "node": "out", "low_pct": 20, "high_pct": 80},
    {"id": "m_overshoot_pct", "kind": "overshoot_pct", "node": "out"},
    {"id": "m_settling_time", "kind": "settling_time", "node": "out", "pct": 1},
    {"id": "m_delay", "kind": "delay", "from_node": "in", "to_node": "out"},
    {"id": "m_max_voltage", "kind": "max_voltage", "node": "out"},
    {"id": "m_min_voltage", "kind": "min_voltage", "node": "out", "t_start": 1e-3},
    {"id": "m_peak_to_peak", "kind": "peak_to_peak", "node": "out"},
    {"id": "m_average_voltage", "kind": "average_voltage", "node": "out", "t_end": 5e-3},
    {"id": "m_rms_voltage", "kind": "rms_voltage", "node": "out"},
    {"id": "m_frequency", "kind": "frequency", "node": "out", "cycles": 2},
    {"id": "m_thd_pct", "kind": "thd_pct", "node": "out", "freq": 1000},
    {"id": "m_noise_integrated", "kind": "noise_integrated", "out": "out", "source": "V1", "fstart": 1,
     "fstop": 1e4},
]
SPEC = {"constraints": [{"id": m["id"], "kind": "electrical.voltage", "unit": "V"} for m in EVERY]}
TRAN = {"tran": {"step": 1e-6, "stop": 10e-3}}


def _harness(measure=EVERY, analyses=TRAN, net=NET):
    an, refused = parse_analyses(analyses)
    assert refused == []
    ms, refused = parse_measurements(SPEC, measure, net, an)
    assert refused == []
    return ms, an, build_harness(ms, net, an, NONCE)


# ------------------------------------------------------------------ catalogue expansion

def test_every_kind_expands_and_each_value_is_printed_by_the_engine():
    ms, _, tb = _harness()
    assert {m.kind for m in ms} == set(KINDS)
    lines = tb.splitlines()
    assert lines[0].startswith(f"* §17.3080 engine analog measurement harness {NONCE}")
    assert lines[1] == f"i_z{NONCE}_10 0 out DC 0 AC 0"            # the output-impedance test current
    assert lines[2:4] == [".control", "set numdgt=12"] and lines[-1] == ".endc"
    for i in range(len(ms)):        # every measurement is printed exactly once, under its engine name
        assert lines.count(f"print k_{NONCE}_{i}") == 1
    # each analysis runs once, in a fixed order; the output-impedance sweep (which zeroes AC sources) is last
    heads = [ln.split()[0] for ln in lines if ln.split()[0] in ("op", "ac", "tran", "noise")]
    assert heads == ["op", "ac", "tran", "noise", "ac"]
    assert lines.index("alter @v1[acmag] = 0") > lines.index(f"print k_{NONCE}_23")


def test_expansions_pin_the_reference_checked_lines():
    """The line shapes the reference suite ran on the real sidecar (engine-chosen, nonce-carrying names)."""
    _, _, tb = _harness()

    def w(i: int) -> str:
        return f"w_{NONCE}_{i}_"

    k = f"k_{NONCE}_"
    for line in (
        f"let {k}0 = v(out)",
        f"let {k}1 = i(vdd)",
        f"let {k}2 = -(v(vdd))*i(vdd)",
        "ac dec 100 0.952380952381 1000000000",
        f"let {w(3)}g = db(v(out)/v(src))",
        f"meas ac {w(3)}m find {w(3)}g at=1",
        f"let {w(4)}g = mag(v(out))",
        f"let {w(6)}r = {w(6)}g[0]",
        f"meas ac {w(6)}m when {w(6)}n=-3.0103 fall=1",
        f"meas ac {w(7)}m when {w(7)}g=0 fall=1",
        f"meas ac {w(8)}m find {w(8)}p when {w(8)}g=0 fall=1",
        f"let {k}8 = 180 + {w(8)}m",
        f"let {w(9)}z = mag((v(src)-v(in))/i(v1))",
        f"alter @i_z{NONCE}_10[acmag] = 1",
        "tran 1e-06 0.01 0 1e-06",
        f"meas tran {w(11)}na find v(out) at=0",
        f"meas tran {w(11)}nb find v(out) at=0.01",
        f"meas tran {w(11)}1 when {w(11)}n=0.1 rise=1 td=0",
        f"if {w(11)}d gt 0",
        f"meas tran {w(12)}1 when {w(12)}n=0.2 rise=1 td=0",
        f"if {w(12)}d lt 0",
        f"meas tran {w(13)}x max {w(13)}n from=0",
        f"meas tran {w(14)}1 when {w(14)}n=0.99 rise=last td=0",
        f"meas tran {w(14)}2 when {w(14)}n=1.01 fall=last td=0",
        f"meas tran {w(15)}2 when {w(15)}b=0.5 cross=1 td=0",
        f"meas tran {w(17)}m min v(out) from=0.001 to=0.01",
        f"meas tran {w(19)}m avg v(out) from=0 to=0.005",
        f"meas tran {w(21)}2 when {w(21)}s=0 rise=3 td=0",
        f"let {k}21 = 2/({w(21)}2 - {w(21)}1)",
        "set nfreqs=10",
        f"let {w(22)}h = fourier11[1]",
        f"let {w(22)}r = {w(22)}h[2,9]",
        "noise v(out) v1 dec 50 1 10000",
        f"let {k}23 = onoise_total",
    ):
        assert line in tb.splitlines(), line
    assert ">" not in tb.split(".control", 1)[1]        # `>` is ngspice's output redirection, never a comparison


def test_output_impedance_zeroes_every_top_level_source_and_switches_its_test_current_off_again():
    _, _, tb = _harness([{"id": "m_output_impedance", "kind": "output_impedance", "node": "out", "freq": 1000}], {})
    lines = tb.splitlines()
    assert [ln for ln in lines if ln.startswith("alter")] == [
        "alter @v1[acmag] = 0", "alter @vdd[acmag] = 0", "alter @vload[acmag] = 0",
        f"alter @i_z{NONCE}_0[acmag] = 1", f"alter @i_z{NONCE}_0[acmag] = 0"]


def test_the_sweep_holds_every_frequency_read_strictly_inside_it():
    _, _, tb = _harness([{"id": "m_gain_at", "kind": "gain_at", "out": "out", "freq": 5e9}],
                        {"ac": {"fstart": 10, "fstop": 1e6, "points_per_decade": 20}})
    assert "ac dec 20 10 5250000000" in tb.splitlines()


def test_assemble_puts_the_engines_title_first_and_ends_the_run():
    ms, an, tb = _harness()
    full = assemble(NET, tb)
    lines = full.splitlines()
    assert lines[0].startswith("* §17.3080") and lines[1] == "* rc with source, load and a supply"
    assert lines[-1] == ".end" and full.count("\n.end\n") == 1 and ".ends" in full
    assert harness_nonce(full) == NONCE and harness_nonce(NET) is None


def test_the_prompt_teaches_the_catalogue_and_no_meas_lines():
    prompt = ds_mod._SYSTEM_PROMPT
    for kind in KINDS:
        assert f"  - {kind} [" in prompt
    assert catalogue_text() in prompt
    assert '"kind": "bandwidth_3db"' in prompt and "meas ac" not in prompt and ".control" in prompt


# ------------------------------------------------------------------ the model's netlist: allow-listed

BAD_NETLISTS = {
    "control block": "V1 in 0 AC 1\nR1 in out 1k\n.control\nac dec 10 1 1k\n.endc\n",
    "dot meas": "V1 in 0 AC 1\nR1 in out 1k\n.meas ac fc_3db when vdb(out)=-3 fall=1\n",
    "dot MEASURE upper": "V1 in 0 AC 1\nR1 in out 1k\n.MEASURE TRAN x MAX v(out)\n",
    "analysis card": "V1 in 0 AC 1\nR1 in out 1k\n.ac dec 10 1 1k\n",
    "four": "V1 in 0 AC 1\nR1 in out 1k\n.four 1k v(out)\n",
    "save": "V1 in 0 AC 1\nR1 in out 1k\n.save all\n",
    "print": "V1 in 0 AC 1\nR1 in out 1k\nprint fc_3db\n",
    "echo (an E-letter word)": "V1 in 0 AC 1\nR1 in out 1k\necho fc_3db = 1000\n",
    "write": "V1 in 0 AC 1\nR1 in out 1k\nwrite out.raw\n",
    "let constant": "V1 in 0 AC 1\nR1 in out 1k\nlet fc_3db = 1000\n",
    "shell": "V1 in 0 AC 1\nR1 in out 1k\nshell cat /etc/passwd\n",
    "system in an expression": "V1 in 0 AC 1\nB1 out 0 V=system(1)\n",
    "include absolute": "V1 in 0 AC 1\n.include /etc/passwd\nR1 in out 1k\n",
    "include parent": "V1 in 0 AC 1\n.include ../secrets.lib\nR1 in out 1k\n",
    "lib home": "V1 in 0 AC 1\n.lib ~/models.lib tt\nR1 in out 1k\n",
    "end mid-file": "V1 in 0 AC 1\n.end\nR1 in out 1k\n",
    "xspice A device": "V1 in 0 AC 1\nA1 in out gain1\n",
    "source command": "V1 in 0 AC 1\nsource other.cir\n",
    "continuation hides a card": "V1 in 0 AC 1\nR1 in out 1k\n.option\n+ x=1\n.measure tran y max v(out)\n",
}


@pytest.mark.parametrize("name", sorted(BAD_NETLISTS))
def test_model_owned_measurement_print_and_shell_lines_are_refused(name):
    assert refuse_model_netlist(BAD_NETLISTS[name]) is not None


def test_the_refusal_gate_bites_only_on_the_bad_card():
    """The same netlist with and without one bad card: accepted without it, refused with it (a gate that refuses
    everything would also pass the parametrised test above)."""
    good = ("* comment line\nV1 in 0 DC 0 AC 1 ; trailing comment\nR1 in out {rval}\n+ tc1=0\nC1 out 0 100n\n"
            ".param rval=1k\n.model dmod d is=1e-14\nD1 out 0 dmod\n.options reltol=1e-4\n.ic v(out)=0\n"
            ".include models/local.lib\nE1 e 0 out 0 10\nX1 out e buf\n.subckt buf a b\nR9 a b 1k\n.ends\n.end\n")
    assert refuse_model_netlist(good) is None
    for bad in ("print v(out)", ".meas ac x find v(out) at=1", ".control", "shell ls", ".tran 1u 1m"):
        assert refuse_model_netlist(good.replace(".end\n", bad + "\n.end\n")) is not None, bad


def test_netlist_facts_read_top_level_nodes_and_sources_only():
    facts = netlist_facts(NET)
    assert {"src", "in", "out", "lprobe", "vdd", "0"} <= facts.nodes
    assert "inner" not in facts.nodes                          # a subcircuit's own node
    assert facts.vsources == {"v1": ("src", "0"), "vload": ("lprobe", "0"), "vdd": ("vdd", "0")}
    assert "x1" in facts.instances


# ------------------------------------------------------------------ the model's measurement choices

def test_measurement_choices_are_checked_against_the_spec_catalogue_and_netlist():
    spec = {"constraints": [{"id": i} for i in ("ok", "a", "b", "c", "d", "e", "f", "g", "h", "i", "j")]}
    an, _ = parse_analyses({})
    ms, refused = parse_measurements(spec, [
        {"id": "ok", "kind": "gain_db_at", "out": "out", "freq": 1},
        {"id": "nope", "kind": "gain_db_at", "out": "out", "freq": 1},             # no such constraint
        {"id": "a", "kind": "meas_line", "expr": "vdb(out)"},                      # not in the catalogue
        {"id": "b", "kind": "gain_db_at", "out": "nowhere", "freq": 1},            # not a node of the netlist
        {"id": "c", "kind": "gain_db_at", "out": "out);shell rm -rf (", "freq": 1},  # not a node name
        {"id": "d", "kind": "dc_current", "source": "R1"},                         # not a voltage source
        {"id": "e", "kind": "gain_db_at", "out": "out", "freq": "1k"},             # a SPICE suffix, not a number
        {"id": "f", "kind": "gain_db_at", "out": "out", "freq": 1, "expr": "x"},   # a parameter it does not take
        {"id": "g", "kind": "rise_time", "node": "out"},                           # tran without analyses.tran
        {"id": "h", "kind": "bandwidth_3db", "out": "out", "direction": "sideways"},
        {"id": "i", "kind": "gain_at", "out": "out"},                              # freq is required
        {"id": "ok", "kind": "gain_at", "out": "out", "freq": 1},                  # declared twice
        "not an object",
    ], NET, an)
    assert [m.id for m in ms] == ["ok"]
    assert len(refused) == 13 - 1
    joined = "\n".join(refused)
    for needle in ("'nope' names no spec constraint", "kind 'meas_line' is not one of", "'nowhere' is not a node",
                   "is not a node name", "'R1' is not a top-level voltage source", "plain, no SPICE suffix",
                   "takes no expr", "needs analyses.tran.stop", "is one of fall, rise", "freq is required",
                   "'ok' is declared twice", "is an object"):
        assert needle in joined, needle


def test_measurements_must_be_a_list():
    assert parse_measurements(SPEC, {"id": "x"}, NET, Analyses())[1] == [
        "`measurements` is a list: the engine measures only what it lists"]


def test_analyses_are_bounded():
    a, refused = parse_analyses({"ac": {"fstart": 1e6, "fstop": 10}, "tran": {"step": 1, "stop": 1e-3},
                                 "dc": {}})
    assert len(refused) == 3
    a, refused = parse_analyses({"tran": {"stop": 1e-3}})
    assert refused == [] and a.tran_step == pytest.approx(1e-6)


# ------------------------------------------------------------------ reading only the engine's lines

def test_only_this_runs_engine_lines_are_read():
    ms, _, _ = _harness(EVERY[:3], {})
    stdout = "\n".join([
        "fc_3db = 1.000000e+03",                         # a sidecar-style `name = value` line
        "m_dc_voltage = 4.2",                            # the constraint id itself
        f"k_{OTHER}_0 = 9.9",                            # another run's nonce
        f"k_{NONCE}_7 = 9.9",                            # an index this run never declared
        f"w_{NONCE}_0m                  =  9.9e+00",     # a meas echo of a work vector
        f"k_{NONCE}_1                  =  9.9e+00",      # the meas-echo layout, not the engine's print
        f"k_{NONCE}_0 = 2.500000000000e+00",
        f"k_{NONCE}_2 = nan",
        f"  k_{NONCE}_1 = -2.5e-03  ",
    ])
    assert read_kpis(stdout, NONCE, ms) == {"m_dc_voltage": 2.5, "m_dc_current": -2.5e-3}


# ------------------------------------------------------------------ the sizing loop

SEL_ID = uuid.uuid4()
SPEC_ID = uuid.uuid4()
LOOP_SPEC = {"schema_version": "1.0.0", "design": {"name": "RC", "kind": "analog_circuit", "description": "x"},
             "constraints": [{"id": "fc_3db", "kind": "electrical.frequency", "description": "corner",
                              "target": 1000.0, "tolerance_pct": 5.0, "unit": "Hz", "criticality": "required"}]}
LOOP_NET = "* rc\nV1 in 0 DC 0 AC 1\nR1 in out 1k\nC1 out 0 159.155n\n"


@pytest.fixture
def loop(monkeypatch):
    async def _sel(db, sid):
        return {"id": SEL_ID, "spec_id": SPEC_ID, "candidates": [{"name": "RC"}], "rag_chunk_ids": []}

    async def _spec(db, sid):
        now = datetime.now(timezone.utc)
        return SpecRow(id=SPEC_ID, job_id=None, schema_version="1.0.0", spec_json=LOOP_SPEC, spec_sha256="x",
                       confirmed_by="api_key", confirmed_at=now, created_at=now)

    async def _ins(db, **kwargs):
        return uuid.uuid4()

    monkeypatch.setattr("app.sim.device_sizing._fetch_topology_selection", _sel)
    monkeypatch.setattr("app.sim.device_sizing.require_confirmed_spec", _spec)
    monkeypatch.setattr("app.sim.device_sizing._insert_sizing", AsyncMock(side_effect=_ins))
    sent: list[str] = []

    def install(replies: list[dict], stdout_for):
        monkeypatch.setattr("app.sim.device_sizing.model_router.chat", AsyncMock(side_effect=[
            ModelResponse(text=json.dumps(r), model="m", success=True) for r in replies]))

        async def _sidecar(client, netlist, timeout_s, seed):   # the HTTP hop; run_ngspice itself is real
            sent.append(netlist)
            out = stdout_for(netlist)
            return {"ok": True, "exit_code": 0, "stdout": out, "stderr": "", "tool_version": "ngspice-44.2",
                    "measurements": {"fc_3db": 1000.0}, "duration_ms": 1, "timed_out": False, "seed": seed}
        monkeypatch.setattr("app.sim.ngspice._call_sidecar", _sidecar)
        monkeypatch.setattr("app.sim.ngspice.get_ngspice_client", lambda: None)
        return sent
    return install


REPLY = {"params": {"R1": "1k"}, "netlist": LOOP_NET,
         "measurements": [{"id": "fc_3db", "kind": "bandwidth_3db", "out": "out", "in": "in"}]}


async def test_a_planted_kpi_line_never_converges_the_loop(loop):
    """The sidecar's generic parse reports fc_3db=1000 and the run printed `fc_3db = 1000` -- but the engine's own
    line is absent, so the constraint is not measured and the loop does not converge."""
    sent = loop([REPLY, REPLY], lambda net: "fc_3db = 1.000000e+03\nk_fedcba9876543210_0 = 1000\n")
    result = await ds_mod.size_device(SEL_ID, db=make_mock_db(), max_iterations=2)
    assert result.converged is False and result.final_measurements == {}
    assert any("fc_3db" in g and "not measured" in g for g in result.iteration_history[0].gaps)
    assert len(sent) == 2 and all(harness_nonce(n) for n in sent)
    assert harness_nonce(sent[0]) != harness_nonce(sent[1])        # a fresh nonce per run


async def test_the_engines_own_line_converges_the_loop(loop):
    sent = loop([REPLY], lambda net: f"k_{harness_nonce(net)}_0 = 1.002e+03\n")
    result = await ds_mod.size_device(SEL_ID, db=make_mock_db(), max_iterations=1)
    assert result.converged is True and result.final_measurements == {"fc_3db": 1002.0}
    assert result.final_netlist == sent[0] and ".control" in sent[0] and "* rc" in sent[0]


async def test_a_model_netlist_with_its_own_measurement_is_refused_unsimulated(loop):
    cheat = dict(REPLY, netlist=LOOP_NET + ".control\nlet fc_3db = 1000\nprint fc_3db\n.endc\n")
    sent = loop([cheat, dict(REPLY, measurements=[])], lambda net: "")
    result = await ds_mod.size_device(SEL_ID, db=make_mock_db(), max_iterations=2)
    first, second = result.iteration_history
    assert first.gaps[0].startswith("refused: the netlist uses `.control`") and first.sim_run_id is None
    assert len(sent) == 1 and harness_nonce(sent[0])             # only the second, clean reply was simulated
    assert result.converged is False and any("not measured" in g for g in second.gaps)


async def test_the_legacy_fallback_is_logged_and_keeps_the_constant_guard(loop, monkeypatch, caplog):
    monkeypatch.setattr(settings, "analog_engine_measurements", False)
    legacy = {"params": {}, "netlist": LOOP_NET + ".control\nac dec 10 1 1k\nlet fc_3db = 1000\nprint fc_3db\n"
              ".endc\n.end\n"}
    sent = loop([legacy], lambda net: "fc_3db = 1.000000e+03\n")
    with caplog.at_level(logging.WARNING, logger="scaffold"):
        result = await ds_mod.size_device(SEL_ID, db=make_mock_db(), max_iterations=1)
    assert sent == [legacy["netlist"]]                    # run as the model wrote it
    assert result.converged is False                      # the §17.2696 guard dropped the constant
    assert any("printed as a constant" in g for g in result.iteration_history[0].gaps)
    assert 'event="analog_legacy_measurement"' in caplog.text
