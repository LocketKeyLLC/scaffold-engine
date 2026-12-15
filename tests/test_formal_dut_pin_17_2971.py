"""§17.2971 — the DUT a formal check ran on is pinned, and the report delivers a formal verdict only with that DUT.

Before (§17.2694 left it partial): the report showed the formal DUT (the model's rewrite) and flagged it, but the
delivered source stayed the simulated one and the verdict line still read PASS. Now the report pins the formal DUT by
its sha256 and delivers it only when a Verilator run of exactly the pinned source (the rewrite in the sizing's own
testbench) is among the formal row's runs; otherwise the verdict line refuses ("NOT DELIVERED").

The rows are written on the test database by the real producers (`verilator._insert_sim_run`,
`formal_verify._insert_formal_verification`) and read by the real `build_report`."""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from app.database import async_session
from app.sim import report as report_mod
from app.sim.dut_pin import (IDENTICAL, NOT_RESIMULATED, RESIMULATED, delivery, pinned_source, same_dut,
                             sha256_text)
from app.sim.formal_verify import _insert_formal_verification
from app.sim.verilator import _insert_sim_run, _sha256

SPEC = {"schema_version": "1.0.0",
        "design": {"name": "Counter", "kind": "digital_logic", "description": "4-bit counter"},
        "constraints": [{"id": "no_overflow", "kind": "timing.latency", "description": "peak count",
                         "max": 15.0, "unit": "cycles", "criticality": "required"}]}
SIZED = ("module counter(input logic clk, input logic rst_n, output logic [3:0] count);\n"
         "  always_ff @(posedge clk or negedge rst_n) if (!rst_n) count <= '0; else count <= count + 1'b1;\n"
         "endmodule\n"
         "module tb; logic clk = 0, rst_n = 0; logic [3:0] count; int peak = 0;\n"
         "  counter dut (.clk(clk), .rst_n(rst_n), .count(count));\n"
         "  always #5 clk = ~clk;\n"
         "  initial begin #20 rst_n = 1; repeat (40) begin @(negedge clk); if (count > peak) peak = count; end\n"
         "    $display(\"KPI no_overflow=%0d\", peak); $finish; end\n"
         "endmodule\n")
REWRITE = ("module counter(input logic clk, input logic rst_n, output logic [3:0] count);\n"
           "  always_ff @(posedge clk or negedge rst_n) begin\n"
           "    if (!rst_n) count <= 4'd0; else count <= count + 4'd1;\n  end\nendmodule\n")
PROPS = "module formal_top(input logic clk); always @(posedge clk) begin assert(1); cover(1); end endmodule\n"


def test_pinned_source_puts_the_rewrite_in_the_sizings_testbench():
    pinned = pinned_source(SIZED, REWRITE, "tb")
    assert pinned is not None and "count + 4'd1" in pinned and "count + 1'b1" not in pinned
    assert pinned.count("module counter") == 1 and "module tb;" in pinned
    assert pinned_source(SIZED, REWRITE.replace("counter(", "counter_f("), "tb") is None     # renamed: no pin
    assert pinned_source(SIZED, REWRITE + "module tb; endmodule\n", "tb") is None            # redefines the top
    helper = REWRITE + "module sat(input logic a); endmodule\n"
    assert "module sat" in pinned_source(SIZED, helper, "tb")                               # a new module is added
    assert same_dut("// formal\n" + SIZED.split("module tb")[0], SIZED)


def test_delivery_needs_a_clean_run_of_exactly_the_pinned_source():
    pinned = pinned_source(SIZED, REWRITE, "tb")
    run_id = uuid.uuid4()
    clean = {"id": run_id, "tool": "verilator", "netlist_sha256": _sha256(pinned), "exit_code": 0,
             "timed_out": False}
    sby = {"id": uuid.uuid4(), "tool": "symbiyosys", "netlist_sha256": _sha256(pinned), "exit_code": 0,
           "timed_out": False}
    assert delivery(REWRITE, SIZED, "tb", [sby, clean]) == (RESIMULATED, pinned, run_id)
    assert delivery(REWRITE, SIZED, "tb", [sby])[0] == NOT_RESIMULATED
    assert delivery(REWRITE, SIZED, "tb", [{**clean, "exit_code": 1}])[0] == NOT_RESIMULATED
    assert delivery(REWRITE, SIZED, "tb", [{**clean, "netlist_sha256": _sha256(SIZED)}])[0] == NOT_RESIMULATED
    assert delivery(SIZED.split("module tb")[0], SIZED, "tb", []) == (IDENTICAL, SIZED, None)


async def _seed(formal_dut: str, *, resim_source: str | None) -> tuple[uuid.UUID, list[uuid.UUID]]:
    async with async_session() as db:
        spec_id = (await db.execute(text(
            "INSERT INTO specs (schema_version, spec_json, spec_sha256, confirmed_by, confirmed_at) "
            "VALUES ('1.0.0', CAST(:sj AS JSONB), :sh, 'api_key', NOW()) RETURNING id"),
            {"sj": json.dumps(SPEC), "sh": f"pin-{uuid.uuid4().hex[:16]}"})).scalar_one()
        sel_id = (await db.execute(text(
            "INSERT INTO topology_selections (spec_id, candidates, rag_chunk_ids, rag_query, rag_domain, model_used) "
            "VALUES (:s, CAST(:c AS JSONB), :r, 'pin test', 'eng_design', 'test') RETURNING id"),
            {"s": spec_id, "c": json.dumps([{"name": "Counter", "description": "d", "rationale": "r"}]),
             "r": []})).scalar_one()
        ds_id = (await db.execute(text(
            "INSERT INTO digital_sizings (spec_id, topology_selection_id, candidate_idx, final_sv_source, "
            "top_module, converged, iterations, model_used, measurements_final) "
            "VALUES (:s, :t, 0, :sv, 'tb', TRUE, 1, 'test', CAST(:m AS JSONB)) RETURNING id"),
            {"s": spec_id, "t": sel_id, "sv": SIZED, "m": json.dumps({"no_overflow": 15.0})})).scalar_one()
        await db.commit()
        runs: list[uuid.UUID] = []
        if resim_source is not None:
            runs.append(await _insert_sim_run(
                db, tool_version="verilator-5.024", netlist_sha256=_sha256(resim_source), seed=None, exit_code=0,
                stdout="KPI no_overflow=15", stderr="", measurements={"no_overflow": 15.0}, duration_ms=10,
                timed_out=False, job_id=None, dag_node_id=None))
        await _insert_formal_verification(
            db, spec_id=spec_id, topology_selection_id=sel_id, digital_sizing_id=ds_id, candidate_idx=0,
            dut_source=formal_dut, properties_source=PROPS, top_module="formal_top", mode="bmc", depth=20,
            engine="smtbmc z3", verdict="PASS", depth_reached=20, converged=True, iterations=1, model_used="test",
            sim_run_ids=runs, errors=[])
    return ds_id, [spec_id, *runs]


async def _cleanup(ids: list[uuid.UUID]) -> None:
    async with async_session() as db:
        await db.execute(text("DELETE FROM specs WHERE id = :i"), {"i": str(ids[0])})
        for run in ids[1:]:
            await db.execute(text("DELETE FROM sim_runs WHERE id = :i"), {"i": str(run)})
        await db.commit()


async def _report(monkeypatch, ds_id) -> tuple[report_mod.ReportDocument, str]:
    async def _no_chunks(ids):
        return {}
    monkeypatch.setattr(report_mod, "_fetch_chunk_content", _no_chunks)
    async with async_session() as db:
        doc = await report_mod.build_report(ds_id, db=db)
    return doc, report_mod.render_markdown(doc)


@pytest.mark.asyncio
async def test_a_rewrite_re_simulated_in_the_testbench_is_delivered_pinned(monkeypatch):
    pinned = pinned_source(SIZED, REWRITE, "tb")
    ds_id, ids = await _seed(REWRITE, resim_source=pinned)
    try:
        doc, md = await _report(monkeypatch, ds_id)
    finally:
        await _cleanup(ids)
    assert doc.formal_delivery == RESIMULATED and doc.formal_dut_sha256 == sha256_text(REWRITE)
    assert doc.formal_resim_run_id == ids[1] and doc.formal_delivered_source == pinned
    assert "✅ PASS — no counterexample within 20 cycles" in md and f"sha256 `{sha256_text(REWRITE)}`" in md
    assert "## Delivered SystemVerilog Source — the pinned formal DUT, re-simulated" in md
    assert "NOT DELIVERED" not in md


@pytest.mark.asyncio
async def test_a_rewrite_nobody_re_simulated_is_not_delivered(monkeypatch):
    ds_id, ids = await _seed(REWRITE, resim_source=SIZED)      # a run of another text is no re-simulation
    try:
        doc, md = await _report(monkeypatch, ds_id)
    finally:
        await _cleanup(ids)
    assert doc.formal_delivery == NOT_RESIMULATED and doc.formal_delivered_source == ""
    assert "❌ NOT DELIVERED" in md and "✅ PASS" not in md
    assert "## Delivered SystemVerilog Source" not in md


@pytest.mark.asyncio
async def test_the_simulated_dut_itself_is_delivered_as_it_is(monkeypatch):
    ds_id, ids = await _seed(SIZED.split("module tb")[0], resim_source=None)
    try:
        doc, md = await _report(monkeypatch, ds_id)
    finally:
        await _cleanup(ids)
    assert doc.formal_delivery == IDENTICAL and "✅ PASS" in md
    assert "Identical to the DUT module in the simulated source" in md
