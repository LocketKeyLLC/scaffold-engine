"""§17.3080 — every catalogue measurement, expanded by the engine and run by the REAL ngspice sidecar image, returns
the analytic answer of a small reference circuit within a stated tolerance.

Runs only where a sidecar built from docker/ngspice is reachable at ``NGSPICE_REFERENCE_URL`` (a throwaway container,
never the live scaffold-ngspice): e.g.

    docker build -t ngspice-ref docker/ngspice
    docker run -d --rm --name ngspice-ref --network ai-network ngspice-ref
    NGSPICE_REFERENCE_URL=http://ngspice-ref:8001 pytest tests/integration/test_analog_harness_reference_17_3080.py

Without it every test skips. The netlists go through the same chokepoints as a sizing run (`refuse_model_netlist`,
`parse_analyses`, `parse_measurements`, `build_harness`, `assemble`, `read_kpis`).
"""
from __future__ import annotations

import math
import os

import httpx
import pytest

from app.sim.analog_harness import (
    KINDS,
    assemble,
    build_harness,
    new_nonce,
    parse_analyses,
    parse_measurements,
    read_kpis,
    refuse_model_netlist,
)

URL = os.environ.get("NGSPICE_REFERENCE_URL", "").rstrip("/")

K_B = 1.380649e-23
T_NOM = 300.15          # ngspice's default 27 C


def _sidecar_up() -> bool:
    if not URL:
        return False
    try:
        return bool(httpx.get(f"{URL}/health", timeout=5).json().get("ok"))
    except (httpx.HTTPError, ValueError):
        return False


pytestmark = [pytest.mark.timeout(300),
              pytest.mark.skipif(not _sidecar_up(), reason="NGSPICE_REFERENCE_URL names no reachable ngspice sidecar")]

#: names every measured kind across the suite, so the last test can prove the whole catalogue was exercised
_COVERED: set[str] = set()


def _run(netlist: str, measurements: list[dict], analyses: dict | None = None) -> tuple[dict[str, float], str]:
    assert refuse_model_netlist(netlist) is None
    spec = {"constraints": [{"id": m["id"]} for m in measurements]}
    an, refused = parse_analyses(analyses or {})
    assert refused == []
    measures, refused = parse_measurements(spec, measurements, netlist, an)
    assert refused == []
    nonce = new_nonce()
    full = assemble(netlist, build_harness(measures, netlist, an, nonce))
    r = httpx.post(f"{URL}/run", json={"netlist": full, "timeout_s": 120}, timeout=150)
    r.raise_for_status()
    body = r.json()
    assert body["ok"], body["stderr"][-2000:]
    _COVERED.update(m["kind"] for m in measurements)
    return read_kpis(body["stdout"], nonce, measures), body["stdout"]


def _close(got: float, want: float, rel: float = 0.0, abs_: float = 0.0) -> bool:
    return abs(got - want) <= max(rel * abs(want), abs_)


def test_resistive_divider_operating_point():
    net = "* divider\nV1 in 0 DC 10\nR1 in out 3k\nR2 out 0 1k\n"
    got, _ = _run(net, [
        {"id": "vout", "kind": "dc_voltage", "node": "out"},
        {"id": "vdrop", "kind": "dc_voltage", "node": "in", "ref": "out"},
        {"id": "isup", "kind": "dc_current", "source": "V1"},
        {"id": "psup", "kind": "supply_power", "source": "V1"},
    ])
    # tolerance: 1e-6 relative (an exact linear solve)
    assert _close(got["vout"], 2.5, rel=1e-6)
    assert _close(got["vdrop"], 7.5, rel=1e-6)
    assert _close(got["isup"], -2.5e-3, rel=1e-6)          # ngspice: + into the source's first node
    assert _close(got["psup"], 0.025, rel=1e-6)


def test_rc_low_pass_small_signal():
    r, c = 1e3, 1e-6
    fc = 1 / (2 * math.pi * r * c)                            # 159.155 Hz
    net = "* rc\nV1 in 0 DC 0 AC 1\nR1 in out 1k\nC1 out 0 1u\n"
    got, _ = _run(net, [
        {"id": "fc", "kind": "bandwidth_3db", "out": "out", "in": "in"},
        {"id": "g_dc_db", "kind": "gain_db_at", "out": "out", "freq": 1},
        {"id": "g_fc", "kind": "gain_at", "out": "out", "in": "in", "freq": fc},
        {"id": "ph_fc", "kind": "phase_at", "out": "out", "in": "in", "freq": fc},
    ], {"ac": {"fstart": 1, "fstop": 1e6, "points_per_decade": 100}})
    # tolerance: 0.5 % (linear interpolation between 100-per-decade sweep points)
    assert _close(got["fc"], fc, rel=5e-3)
    assert _close(got["g_dc_db"], -10 * math.log10(1 + (1 / fc) ** 2), abs_=1e-3)
    assert _close(got["g_fc"], 1 / math.sqrt(2), rel=5e-3)
    assert _close(got["ph_fc"], -45.0, abs_=0.25)


def test_rc_high_pass_corner_rises():
    fc = 1 / (2 * math.pi * 1e3 * 1e-6)
    net = "* hp\nV1 in 0 DC 0 AC 1\nC1 in out 1u\nR1 out 0 1k\n"
    got, _ = _run(net, [{"id": "fc", "kind": "bandwidth_3db", "out": "out", "direction": "rise"}],
                  {"ac": {"fstart": 0.1, "fstop": 1e6}})
    assert _close(got["fc"], fc, rel=5e-3)


def test_single_pole_loop_unity_gain_and_phase_margin():
    a0, fp = 100.0, 1e3
    ugf = fp * math.sqrt(a0 ** 2 - 1)                         # 99.995 kHz
    pm = 180 - math.degrees(math.atan(ugf / fp))              # 90.573 deg
    net = ("* loop gain A0=100, pole at 1 kHz\nVx x 0 DC 0 AC 1\nE1 e 0 x 0 100\nR1 e f 1k\n"
           "C1 f 0 159.1549431n\n")
    got, _ = _run(net, [
        {"id": "ugf", "kind": "unity_gain_freq", "out": "f", "in": "x"},
        {"id": "pm", "kind": "phase_margin", "out": "f", "in": "x"},
    ], {"ac": {"fstart": 1, "fstop": 1e7, "points_per_decade": 200}})
    assert _close(got["ugf"], ugf, rel=5e-3)
    assert _close(got["pm"], pm, abs_=0.25)


def test_source_load_and_output_impedance():
    net = ("* rc with source and load\nV1 src 0 DC 0 AC 1\nR_source src in 50\nR1 in out 1.5k\nC1 out 0 100n\n"
           "R_load out lprobe 100k\nVload lprobe 0 DC 0\n")
    got, _ = _run(net, [
        {"id": "zs", "kind": "impedance", "pos": "src", "neg": "in", "source": "V1", "freq": 1},
        {"id": "zl", "kind": "impedance", "pos": "out", "source": "Vload", "freq": 1},
        {"id": "zout", "kind": "output_impedance", "node": "out", "freq": 1000},
        {"id": "fc", "kind": "bandwidth_3db", "out": "out", "in": "src"},
    ])
    w = 2 * math.pi * 1000
    zc = 1 / (1j * w * 100e-9)
    zout = 1 / (1 / 1550 + 1 / 100e3 + 1 / zc)
    # V1 is a short to AC once its magnitude is zeroed, so Rs + R1 sits from `out` to ground
    assert _close(got["zs"], 50.0, rel=1e-4)
    assert _close(got["zl"], 100e3, rel=1e-4)
    assert _close(got["zout"], abs(zout), rel=1e-4)
    # the test current is switched off again: a measurement after it is not disturbed (the AC sweep ran first)
    reff = 1550 * 100e3 / (1550 + 100e3)
    assert _close(got["fc"], 1 / (2 * math.pi * reff * 100e-9), rel=5e-3)


def test_first_order_step_response():
    rc = 1e3 * 1e-6
    net = "* rc step\nV1 in 0 PULSE(0 1 0 1n 1n 1 2)\nR1 in out 1k\nC1 out 0 1u\n"
    got, _ = _run(net, [
        {"id": "tr", "kind": "rise_time", "node": "out"},
        {"id": "ts", "kind": "settling_time", "node": "out", "pct": 2},
        {"id": "os", "kind": "overshoot_pct", "node": "out"},
        {"id": "td", "kind": "delay", "from_node": "in", "to_node": "out"},
        {"id": "wrong_way", "kind": "fall_time", "node": "out"},
    ], {"tran": {"step": 1e-6, "stop": 20e-3}})
    # tolerance: 1 % (1 us steps on a 1 ms time constant)
    assert _close(got["tr"], rc * math.log(9), rel=1e-2)        # 2.197 ms: the "2.2 RC" rule
    assert _close(got["ts"], rc * math.log(50), rel=1e-2)       # 3.912 ms
    assert _close(got["os"], 0.0, abs_=0.1)
    assert _close(got["td"], rc * math.log(2), rel=1e-2)        # 0.693 ms
    assert "wrong_way" not in got      # a falling-edge measurement of a rising response is not measured


def test_first_order_fall_time():
    net = "* rc fall\nV1 in 0 PULSE(1 0 0 1n 1n 1 2)\nR1 in out 1k\nC1 out 0 1u\n.ic v(out)=1\n"
    got, _ = _run(net, [{"id": "tf", "kind": "fall_time", "node": "out"}], {"tran": {"step": 1e-6, "stop": 20e-3}})
    assert _close(got["tf"], 1e-3 * math.log(9), rel=1e-2)


def test_second_order_overshoot():
    r, ind, c = 20.0, 1e-3, 1e-6
    zeta = r / 2 * math.sqrt(c / ind)                           # 0.316
    os_pct = 100 * math.exp(-zeta * math.pi / math.sqrt(1 - zeta ** 2))   # 35.09 %
    net = "* series RLC step\nV1 in 0 PULSE(0 1 0 1n 1n 1 2)\nR1 in a 20\nL1 a out 1m\nC1 out 0 1u\n"
    got, _ = _run(net, [{"id": "os", "kind": "overshoot_pct", "node": "out"}],
                  {"tran": {"step": 2e-7, "stop": 10e-3}})
    assert _close(got["os"], os_pct, rel=1e-2)


def test_sine_window_statistics_and_frequency():
    net = "* sine\nV1 a 0 SIN(0 1 1k)\nR1 a 0 1k\n"
    got, _ = _run(net, [
        {"id": "f", "kind": "frequency", "node": "a", "cycles": 3, "t_start": 0.5e-3},
        {"id": "pp", "kind": "peak_to_peak", "node": "a"},
        {"id": "vmax", "kind": "max_voltage", "node": "a"},
        {"id": "vmin", "kind": "min_voltage", "node": "a"},
        {"id": "avg", "kind": "average_voltage", "node": "a", "t_end": 4e-3},
        {"id": "rms", "kind": "rms_voltage", "node": "a", "t_end": 4e-3},
    ], {"tran": {"step": 1e-6, "stop": 5e-3}})
    assert _close(got["f"], 1000.0, rel=1e-3)
    assert _close(got["pp"], 2.0, rel=1e-3)
    assert _close(got["vmax"], 1.0, rel=1e-3)
    assert _close(got["vmin"], -1.0, rel=1e-3)
    assert _close(got["avg"], 0.0, abs_=1e-3)
    assert _close(got["rms"], 1 / math.sqrt(2), rel=1e-3)


def test_thd_of_a_known_third_harmonic():
    net = "* 10 % third harmonic\nV2 a 0 SIN(0 1 1k)\nV3 b a SIN(0 0.1 3k)\nRb b 0 1k\n"
    got, _ = _run(net, [{"id": "thd", "kind": "thd_pct", "node": "b", "freq": 1000},
                        {"id": "thd_clean", "kind": "thd_pct", "node": "a", "freq": 1000}],
                  {"tran": {"step": 1e-6, "stop": 5e-3}})
    assert _close(got["thd"], 10.0, rel=5e-3)
    assert _close(got["thd_clean"], 0.0, abs_=1e-3)


def test_integrated_thermal_noise_of_a_divider():
    want = math.sqrt(4 * K_B * T_NOM * 500 * (10e3 - 1))     # 1k || 1k = 500 ohm over 1 Hz..10 kHz
    net = "* divider noise\nV1 in 0 DC 0 AC 1\nR1 in out 1k\nR2 out 0 1k\n"
    got, _ = _run(net, [{"id": "vn", "kind": "noise_integrated", "out": "out", "source": "V1", "fstart": 1,
                         "fstop": 10e3}])
    assert _close(got["vn"], want, rel=1e-2)


def test_a_line_the_run_prints_for_another_nonce_is_not_read():
    """Two harnesses for the same circuit: each run's stdout carries only its own KPI lines, and reading run A's
    stdout with run B's nonce yields nothing."""
    net = "* divider\nV1 in 0 DC 10\nR1 in out 3k\nR2 out 0 1k\n"
    spec = {"constraints": [{"id": "vout"}]}
    an, _ = parse_analyses({})
    measures, _ = parse_measurements(spec, [{"id": "vout", "kind": "dc_voltage", "node": "out"}], net, an)
    a, b = new_nonce(), new_nonce()
    body = httpx.post(f"{URL}/run", json={"netlist": assemble(net, build_harness(measures, net, an, a))},
                      timeout=60).json()
    assert read_kpis(body["stdout"], a, measures) == {"vout": pytest.approx(2.5)}
    assert read_kpis(body["stdout"], b, measures) == {}
    # the sidecar's own generic parse does see `name = value` lines -- which is why the engine never uses it
    assert body["measurements"]


def test_every_catalogue_kind_was_checked_against_a_reference():
    assert set(KINDS) - _COVERED == set()

