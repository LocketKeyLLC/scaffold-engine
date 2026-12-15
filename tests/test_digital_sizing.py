"""
Unit tests for ``app.sim.digital_sizing`` — Verilator-in-the-loop
sizing.

Both the LLM (``model_router.chat``) and the Verilator wrapper
(``run_verilator``) are mocked. Tests focus on the same control-
flow surfaces as ``test_device_sizing.py``: budget exhaustion,
convergence on first hit, feedback-driven retry, refusal paths, and
the persistence-on-attempt rule.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app.providers.base import ModelResponse
from app.sim import digital_sizing as ds_mod
from app.sim.device_sizing import (
    CandidateIndexError,
    TopologySelectionNotFoundError,
)
from app.sim.digital_sizing import (
    DEFAULT_TOP_MODULE,
    DigitalSizingResult,
    size_digital_device,
)
from app.sim.spec_store import SpecRow
from app.sim.measure_harness import harness_nonce
from app.sim.verilator import VerilatorResult
from tests.conftest import make_mock_db


SEL_ID = uuid.uuid4()
SPEC_ID = uuid.uuid4()


def _spec_json(kind: str = "digital_logic") -> dict:
    return {
        "schema_version": "1.0.0",
        "design": {
            "name": "Counter",
            "kind": kind,
            "description": "N-bit counter that wraps at 2^N.",
        },
        "constraints": [
            {
                "id": "wrap_count",
                "kind": "timing.latency",
                "description": "Cycles to first wrap.",
                "target": 16.0,
                "tolerance_pct": 5.0,
                "unit": "cycles",
                "criticality": "required",
            },
        ],
    }


def _spec_row(*, confirmed: bool = True, kind: str = "digital_logic") -> SpecRow:
    return SpecRow(
        id=SPEC_ID,
        job_id=None,
        schema_version="1.0.0",
        spec_json=_spec_json(kind=kind),
        spec_sha256="abc",
        confirmed_by="api_key" if confirmed else None,
        confirmed_at=datetime.now(timezone.utc) if confirmed else None,
        created_at=datetime.now(timezone.utc),
    )


def _selection_row(candidates: list[dict] | None = None) -> dict:
    return {
        "id": SEL_ID,
        "spec_id": SPEC_ID,
        "candidates": candidates if candidates is not None else [
            {
                "name": "Synchronous counter",
                "description": "Wrapping counter.",
                "rationale": "Standard.",
                "citations": ["chunk-A"],
            }
        ],
        "rag_chunk_ids": ["chunk-A"],
    }


def _patch_topology_fetch(monkeypatch, *, exists: bool = True, candidates=None):
    async def _fake(db, sid):
        if not exists:
            raise TopologySelectionNotFoundError(f"{sid} not found")
        return _selection_row(candidates)
    # Patched on device_sizing because digital_sizing imports it from there.
    monkeypatch.setattr(
        "app.sim.digital_sizing._fetch_topology_selection", _fake
    )


def _patch_require_confirmed(monkeypatch, row: SpecRow):
    async def _fake(db, sid):
        from app.sim.spec_store import SpecNotConfirmedError
        if not row.is_confirmed:
            raise SpecNotConfirmedError(row.id)
        return row
    monkeypatch.setattr(
        "app.sim.digital_sizing.require_confirmed_spec", _fake
    )


def _patch_chat(monkeypatch, responses: list[ModelResponse]):
    mock = AsyncMock(side_effect=responses)
    monkeypatch.setattr(
        "app.sim.digital_sizing.model_router.chat", mock
    )
    return mock


def _patch_verilator(monkeypatch, results: list):
    """Each item is a VerilatorResult, or {kpi: value} -- what the ENGINE's harness in the source it is given prints
    (§17.2972: lines carrying that harness's nonce; the sidecar's own KPI parse does not read them)."""
    queue = list(results)
    sources: list[str] = []

    async def _run(sv_source, **kw):
        sources.append(sv_source)
        item = queue.pop(0)
        if isinstance(item, dict):
            nonce = harness_nonce(sv_source)
            item = _result(stdout="\n".join(f"KPIH {nonce} {k}={v:g}" for k, v in item.items()))
        return item
    mock = AsyncMock(side_effect=_run)
    mock.sources = sources
    monkeypatch.setattr(
        "app.sim.digital_sizing.run_verilator", mock
    )
    return mock


def _patch_insert(monkeypatch):
    async def _fake(db, **kwargs):
        return uuid.uuid4()
    mock = AsyncMock(side_effect=_fake)
    monkeypatch.setattr(
        "app.sim.digital_sizing._insert_digital_sizing", mock
    )
    return mock


DUT = ("module counter #(parameter WIDTH = 4) (input logic clk, input logic rst_n, output logic [WIDTH-1:0] count);\n"
       "  always_ff @(posedge clk or negedge rst_n) if (!rst_n) count <= '0; else count <= count + 1'b1;\n"
       "endmodule\n")
STIM = ("module stim(input logic clk, input logic rst_n);\n  logic [3:0] count;\n"
        "  counter #(.WIDTH(4)) u_dut (.clk(clk), .rst_n(rst_n), .count(count));\nendmodule\n")
MEASURE = [{"id": "wrap_count", "kind": "cycles_until", "expr": "u_dut.count == 0"}]


def _llm_proposal(params: dict, dut: str = DUT, stimulus: str = STIM, measurements=None) -> ModelResponse:
    return ModelResponse(
        text=json.dumps({"params": params, "dut": dut, "stimulus": stimulus,
                         "measurements": MEASURE if measurements is None else measurements}),
        model="qwen3-vl:235b-instruct-cloud",
        success=True,
    )


def _result(*, stdout: str = "", measurements: dict | None = None) -> VerilatorResult:
    return VerilatorResult(
        ok=True,
        exit_code=0,
        stdout=stdout,
        stderr="",
        measurements=measurements or {},
        duration_ms=200,
        tool_version="verilator-5.024",
        timed_out=False,
        build_failed=False,
        seed=None,
        netlist_sha256="x",
        sim_run_id=uuid.uuid4(),
    )


def _verilator_ok(measurements: dict) -> dict:
    """The KPIs the engine's harness prints for this run."""
    return dict(measurements)


def _verilator_failed(stderr: str = "build failed") -> VerilatorResult:
    return VerilatorResult(
        ok=False,
        exit_code=1,
        stdout="",
        stderr=stderr,
        measurements={},
        duration_ms=50,
        tool_version="verilator-5.024",
        timed_out=False,
        build_failed=True,
        seed=None,
        netlist_sha256="x",
        sim_run_id=uuid.uuid4(),
    )


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------

@pytest.mark.smoke
async def test_size_digital_converges_first_iteration(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    chat = _patch_chat(monkeypatch, [
        _llm_proposal({"WIDTH": "4", "CLK_PERIOD_NS": "10"}),
    ])
    ver = _patch_verilator(monkeypatch, [_verilator_ok({"wrap_count": 16.0})])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)

    assert result.ok is True
    assert result.converged is True
    assert result.iterations == 1
    assert result.top_module == DEFAULT_TOP_MODULE
    assert chat.await_count == 1
    assert ver.await_count == 1
    assert ins.await_count == 1
    insert_kwargs = ins.await_args.kwargs
    assert insert_kwargs["converged"] is True
    assert insert_kwargs["iterations"] == 1
    assert insert_kwargs["top_module"] == DEFAULT_TOP_MODULE
    assert len(insert_kwargs["sim_run_ids"]) == 1


@pytest.mark.smoke
async def test_size_digital_converges_iter_2_after_gap(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [
        _llm_proposal({"WIDTH": "8"}),  # iter 1 wraps at 256
        _llm_proposal({"WIDTH": "4"}),  # iter 2 wraps at 16
    ])
    _patch_verilator(monkeypatch, [
        _verilator_ok({"wrap_count": 256.0}),  # out of tolerance
        _verilator_ok({"wrap_count": 16.0}),
    ])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)
    assert result.converged is True
    assert result.iterations == 2
    assert len(result.sim_run_ids) == 2


@pytest.mark.smoke
async def test_size_digital_budget_exhausted_persists_row(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [
        _llm_proposal({"WIDTH": "8"}),
        _llm_proposal({"WIDTH": "8"}),
        _llm_proposal({"WIDTH": "8"}),
    ])
    _patch_verilator(monkeypatch, [
        _verilator_ok({"wrap_count": 256.0}),
        _verilator_ok({"wrap_count": 256.0}),
        _verilator_ok({"wrap_count": 256.0}),
    ])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db, max_iterations=3)
    assert result.ok is False
    assert result.converged is False
    assert result.iterations == 3
    assert len(result.sim_run_ids) == 3
    assert ins.await_count == 1
    assert ins.await_args.kwargs["converged"] is False


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------

@pytest.mark.smoke
async def test_verilator_failure_feeds_back_to_llm(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [
        _llm_proposal({"WIDTH": "4"}, dut="broken sv source"),
        _llm_proposal({"WIDTH": "4"}),
    ])
    _patch_verilator(monkeypatch, [
        _verilator_failed(stderr="syntax error at line 1"),
        _verilator_ok({"wrap_count": 16.0}),
    ])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)
    assert result.converged is True
    assert result.iterations == 2
    # Both sim_runs captured (§17.140 audit invariant — even failures
    # get a sim_runs row).
    assert len(result.sim_run_ids) == 2


@pytest.mark.smoke
async def test_llm_proposal_failure_continues_loop(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [
        ModelResponse(text="garbage", model="x", success=True),
        _llm_proposal({"WIDTH": "4"}),
    ])
    _patch_verilator(monkeypatch, [
        _verilator_ok({"wrap_count": 16.0}),  # only iter 2 reaches verilator
    ])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)
    assert result.converged is True
    assert result.iterations == 2
    assert len(result.sim_run_ids) == 1


# ---------------------------------------------------------------------------
# Gate / refusal paths
# ---------------------------------------------------------------------------

@pytest.mark.smoke
async def test_unconfirmed_spec_refuses(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row(confirmed=False))
    chat = _patch_chat(monkeypatch, [])
    ver = _patch_verilator(monkeypatch, [])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)
    assert result.ok is False
    assert any("not confirmed" in e for e in result.errors)
    assert chat.await_count == 0
    assert ver.await_count == 0
    assert ins.await_count == 0


@pytest.mark.smoke
async def test_non_digital_kind_refused(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row(kind="analog_circuit"))
    chat = _patch_chat(monkeypatch, [])
    ver = _patch_verilator(monkeypatch, [])
    ins = _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)
    assert result.ok is False
    assert any("digital_logic" in e for e in result.errors)
    assert chat.await_count == 0
    assert ver.await_count == 0
    assert ins.await_count == 0


@pytest.mark.smoke
async def test_topology_missing_raises():
    db = make_mock_db()
    with pytest.raises(TopologySelectionNotFoundError):
        await size_digital_device(uuid.uuid4(), db=db)


@pytest.mark.smoke
async def test_candidate_idx_oob_raises(monkeypatch):
    _patch_topology_fetch(monkeypatch, candidates=[{"name": "X"}])
    db = make_mock_db()
    with pytest.raises(CandidateIndexError):
        await size_digital_device(SEL_ID, db=db, candidate_idx=5)


@pytest.mark.smoke
def test_system_prompt_teaches_the_engine_harness_contract():
    """§17.2972 — the model writes the DUT and a `stim` module and CHOOSES measurements; the engine writes `tb` and
    prints the KPIs. The prompt must teach exactly that (and never the old self-printing testbench)."""
    from app.sim.measure_harness import KINDS
    prompt = ds_mod._SYSTEM_PROMPT
    assert "THE ENGINE WRITES THE TESTBENCH TOP" in prompt
    assert "module stim(input logic clk, input logic rst_n);" in prompt
    assert all(kind in prompt for kind in KINDS)
    assert "must NOT print" in prompt and "$finish" in prompt
    assert "MEASUREMENT SEMANTICS" in prompt and "wrap_count" in prompt
    assert "negedge clk" in prompt                      # drive on the falling edge
    assert 'KPI wrap_count=%0d' not in prompt and "module tb;" not in prompt


# ---------------------------------------------------------------------------
# §17.494 — empty-draw guard (chat_until_nonempty)
# ---------------------------------------------------------------------------

@pytest.mark.smoke
async def test_size_digital_redraws_past_empty_llm_draw(monkeypatch):
    """An empty (success=True) draw re-draws within the iteration (§17.465)."""
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    chat = _patch_chat(monkeypatch, [
        ModelResponse(text="", model="m", success=True),          # empty draw
        _llm_proposal({"WIDTH": "4", "CLK_PERIOD_NS": "10"}),     # valid redraw
    ])
    _patch_verilator(monkeypatch, [_verilator_ok({"wrap_count": 16.0})])
    _patch_insert(monkeypatch)
    db = make_mock_db()

    result = await size_digital_device(SEL_ID, db=db)
    assert result.ok is True
    assert result.converged is True
    assert chat.await_count == 2  # re-drew past the empty draw


# ---------------------------------------------------------------------------
# §17.2972 — the engine's harness measures; what the design prints is no measurement
# ---------------------------------------------------------------------------

async def test_the_run_is_the_engines_harness_around_the_models_design(monkeypatch):
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [_llm_proposal({"WIDTH": "4", "clock_period_ns": 8, "run_cycles": 64})])
    ver = _patch_verilator(monkeypatch, [_verilator_ok({"wrap_count": 16.0})])
    _patch_insert(monkeypatch)
    result = await size_digital_device(SEL_ID, db=make_mock_db())
    assert result.converged is True
    ran = ver.sources[0]
    assert ran.startswith("`timescale 1ns/1ps") and DUT.strip() in ran and STIM.strip() in ran
    assert "module tb;" in ran and "always #(4.000000) clk = ~clk;" in ran and "repeat (64)" in ran
    assert "if (h_m0 < 0 && (u_stim.u_dut.count == 0)) h_m0 = h_cycle;" in ran
    assert result.final_sv_source == ran


async def test_a_kpi_the_design_prints_is_never_a_measurement(monkeypatch):
    printing = STIM.replace("endmodule", '  initial $display("KPI wrap_count=16");\nendmodule')
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [_llm_proposal({"WIDTH": "4"}, stimulus=printing), _llm_proposal({"WIDTH": "4"})])
    # iteration 2 runs; its stdout carries a model-shaped KPI line (and the sidecar parsed it) but no harness line
    ver = _patch_verilator(monkeypatch, [_result(stdout="KPI wrap_count=16", measurements={"wrap_count": 16.0})])
    _patch_insert(monkeypatch)
    result = await size_digital_device(SEL_ID, db=make_mock_db(), max_iterations=2)
    assert result.converged is False and ver.await_count == 1        # iteration 1 was refused before any run
    assert "prints" in result.iteration_history[0].gaps[0]
    assert result.iteration_history[1].measurements == {}
    assert any("wrap_count" in g and "not measured" in g for g in result.iteration_history[1].gaps)


async def test_a_measurement_outside_the_vocabulary_or_the_spec_is_refused(monkeypatch):
    bad = [{"id": "wrap_count", "kind": "cycles_until", "expr": "count == 0 || $root.tb.h_m0"},
           {"id": "made_up", "kind": "max", "expr": "count"},
           {"id": "wrap_count", "kind": "average", "expr": "count"}]
    _patch_topology_fetch(monkeypatch)
    _patch_require_confirmed(monkeypatch, _spec_row())
    _patch_chat(monkeypatch, [_llm_proposal({"WIDTH": "4"}, measurements=bad)])
    ver = _patch_verilator(monkeypatch, [])
    _patch_insert(monkeypatch)
    result = await size_digital_device(SEL_ID, db=make_mock_db(), max_iterations=1)
    gaps = result.iteration_history[0].gaps
    assert result.converged is False and ver.await_count == 0 and len(gaps) == 3
    assert "not allowed" in gaps[0] and "names no spec constraint" in gaps[1] and "is not one of" in gaps[2]


def test_literal_measurements_are_found_in_hdl_and_netlists():
    from app.sim._measure import drop_unmeasured, literal_kpis, literal_lets
    sv = ('$display("KPI a=10"); $display("KPI b=%0d", b); $display( "KPI c = 3.3e-9" );')
    assert literal_kpis(sv) == {"a", "c"}
    net = ".control\nrun\nlet fc_3db = 1000\nlet gain = 2.5k\nlet bw = vecmax(v(out))\nprint fc_3db gain bw\n.endc\n"
    assert literal_lets(net) == {"fc_3db", "gain"}
    kept, gaps = drop_unmeasured({"fc_3db": 1000.0, "bw": 5.0}, literal_lets(net))
    assert kept == {"bw": 5.0} and len(gaps) == 1 and "fc_3db" in gaps[0]
