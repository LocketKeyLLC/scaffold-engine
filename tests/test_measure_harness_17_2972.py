"""§17.2972 — the engine generates the digital measurement harness (clock, reset, measurement logic, KPI lines); the
model's code drives the design and chooses WHAT is measured from a fixed vocabulary.

The harness text below was built and run by the real Verilator 5.024 image with the sidecar's own flags
(``--binary --timing -j 0``, warnings fatal) on 2026-12-15: it built clean and printed wrap_count=16, max 15, min 0,
count 2, final 8, period 20 ns, 50 MHz and a 4-cycle interval for a 4-bit counter with a divide-by-2 output over
40 cycles. These tests pin that text's shape and the refusals around it; no simulator runs here."""
from __future__ import annotations

import pytest

from app.sim.dut_pin import pinned_source
from app.sim.measure_harness import (
    KINDS,
    assemble,
    build_harness,
    harness_nonce,
    operating_point,
    parse_expr,
    parse_measurements,
    read_kpis,
    refuse_model_code,
    refuse_printing,
)

NONCE = "0123456789abcdef"
SPEC = {"constraints": [{"id": i, "kind": "timing.latency", "unit": "cycles", "max": 100}
                        for i in ("wrap_count", "peak", "low", "zeros", "last", "half_period_ns", "half_freq_hz",
                                  "gap")]}
MEASURE = [
    {"id": "wrap_count", "kind": "cycles_until", "expr": "u_dut.count == 0"},
    {"id": "peak", "kind": "max", "expr": "count"},
    {"id": "low", "kind": "min", "expr": "count"},
    {"id": "zeros", "kind": "count", "expr": "count == 4'd0"},
    {"id": "last", "kind": "final", "expr": "count"},
    {"id": "half_period_ns", "kind": "period_ns", "expr": "div2"},
    {"id": "half_freq_hz", "kind": "frequency_hz", "expr": "div2"},
    {"id": "gap", "kind": "cycles_between", "start": "count == 4'd2", "stop": "count == 4'd6"},
]
DESIGN = ("module counter(input logic clk, input logic rst_n, output logic [3:0] count, output logic div2);\n"
          "  always_ff @(posedge clk or negedge rst_n) if (!rst_n) begin count <= '0; div2 <= 1'b0; end\n"
          "    else begin count <= count + 1'b1; div2 <= ~div2; end\nendmodule\n"
          "module stim(input logic clk, input logic rst_n);\n  logic [3:0] count;\n  logic div2;\n"
          "  counter u_dut (.clk(clk), .rst_n(rst_n), .count(count), .div2(div2));\nendmodule\n")


def test_every_kind_is_generated_and_the_vocabulary_is_the_whole_contract():
    measures, refused = parse_measurements(SPEC, MEASURE)
    assert refused == [] and {m.kind for m in measures} == set(KINDS)
    tb = build_harness(measures, clock_period_ns=10.0, run_cycles=40, nonce=NONCE)
    assert tb.startswith(f"// §17.2972 engine measurement harness {NONCE}")
    assert "always #(5.000000) clk = ~clk;" in tb and "u_stim (.clk(clk), .rst_n(rst_n));" in tb
    assert "if (h_m0 < 0 && (u_stim.u_dut.count == 0)) h_m0 = h_cycle;" in tb
    assert "if (h_m7_s >= 0 && h_m7 < 0 && (u_stim.count == 4'd6)) h_m7 = h_cycle - h_m7_s;" in tb
    assert "assign h_m5_w = |(u_stim.div2);" in tb
    assert f'$display("KPIH {NONCE} half_freq_hz=%0.6f", (1.0e9 / (h_m6_b - h_m6_a)));' in tb
    assert "    #(2.500000) rst_n = 1'b1;\n    repeat (40) @(negedge clk);" in tb
    src = assemble(DESIGN, tb)
    assert src.startswith("`timescale 1ns/1ps\n") and harness_nonce(src) == NONCE


@pytest.mark.parametrize("expr,why", [
    ("count == 0); $display(\"x\"", "unbalanced"),
    ("$root.tb.h_m0", "not allowed"),
    ("count = 16", "not allowed"),
    ("count == 0; h_m0 = 16", "not allowed"),
    ("\"KPIH\"", "not allowed"),
    ("{count, 1'b0}", "not allowed"),
    ("((count)", "unbalanced"),
    ("", "non-empty"),
])
def test_an_expression_outside_the_grammar_is_refused(expr, why):
    with pytest.raises(ValueError, match=why):
        parse_expr(expr)


def test_an_expression_is_rescoped_into_the_stimulus():
    assert parse_expr("u_dut.fifo.level[3:0] >= 8'hA0 && !(full)") == \
        "u_stim.u_dut.fifo.level [3:0] >= 8'hA0 && ! ( u_stim.full )"


def test_a_measurement_must_name_a_constraint_a_kind_and_an_allowed_expression():
    measures, refused = parse_measurements(SPEC, [
        {"id": "wrap_count", "kind": "cycles_until", "expr": "count == 0"},
        {"id": "wrap_count", "kind": "max", "expr": "count"},
        {"id": "nope", "kind": "max", "expr": "count"},
        {"id": "peak", "kind": "mean", "expr": "count"},
        {"id": "gap", "kind": "cycles_between", "start": "count == 1"},
        "peak",
    ])
    assert [m.id for m in measures] == ["wrap_count"]
    assert len(refused) == 5 and "declared twice" in refused[0] and "names no spec constraint" in refused[1]
    assert parse_measurements(SPEC, "wrap_count")[1] == ["`measurements` is a list: the engine measures only what "
                                                         "it lists"]


def test_the_models_code_may_not_print_end_the_run_or_reach_the_harness():
    stim_ok = "module stim(input logic clk, input logic rst_n); endmodule\n"
    assert refuse_model_code(stim_ok) is None
    for bad, word in [
        ('initial $display("KPIH 0123456789abcdef wrap_count=16");', "prints"),
        ('always @(negedge clk) $write("x");', "prints"),
        ("initial #100 $finish;", "ends the run"),
        ("initial tb.h_m0 = 16;", "references the harness"),
        ("initial $root.tb.h_m0 = 16;", "$root"),
        ("bind counter spy u_spy();", "binds"),
        ("module tb; endmodule", "defines the harness"),
        ('`include "x.sv"', "includes"),
    ]:
        assert word in (refuse_model_code(stim_ok + bad) or ""), bad
    assert "no `module stim" in refuse_model_code("module counter; endmodule\n")
    assert refuse_model_code(stim_ok + '// $display("in a comment")\n') is None
    assert refuse_printing("module counter; initial $display(\"x\"); endmodule") is not None


def test_only_this_runs_harness_lines_are_measurements():
    out = "\n".join([f"KPIH {NONCE} wrap_count=16", "KPI wrap_count=99", "KPIH ffffffffffffffff wrap_count=1",
                     f"KPIH {NONCE} half_period_ns=20.000000", f"  KPIH {NONCE} peak=15  ", "- Verilator: $finish"])
    assert read_kpis(out, NONCE) == {"wrap_count": 16.0, "half_period_ns": 20.0, "peak": 15.0}


def test_the_operating_point_is_bounded():
    assert operating_point({"clock_period_ns": "8", "run_cycles": "64"}) == (8.0, 64, [])
    period, cycles, refused = operating_point({"clock_period_ns": -1, "run_cycles": 10 ** 9})
    assert (period, cycles) == (10.0, 1000) and len(refused) == 2


def test_a_formal_rewrite_may_not_replace_the_stimulus():
    src = assemble(DESIGN, build_harness(parse_measurements(SPEC, MEASURE[:1])[0], clock_period_ns=10.0,
                                         run_cycles=40, nonce=NONCE))
    assert pinned_source(src, "module stim(input logic clk, input logic rst_n); endmodule", "tb") is None
    rewrite = DESIGN.split("module stim")[0].replace("count + 1'b1", "count + 4'd1")
    pinned = pinned_source(src, rewrite, "tb")
    assert pinned is not None and "count + 4'd1" in pinned and harness_nonce(pinned) == NONCE
