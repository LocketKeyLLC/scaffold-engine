"""§17.2256–2259 — the planner's requirement-coverage critic (app/modules/plan_critic.py), unit level.

The reply is held to the plan it judged (unknown step ids, self-contradictions, a reply that lists nothing); a gap is
repaired through the planner's own normalization, bounded by the cap; a critic failure is a record, never a raise;
the call is tagged ``plan.coverage_critic``."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.config import settings
from app.modules import plan_critic as pc
from app.utils import cost_tracking

TASKS = [
    {"id": "T1", "name": "Read the lab code", "type": "research", "tool": "Shell", "notes": "Read paper_*.py.",
     "depends_on": []},
    {"id": "T2", "name": "Write dashboard view builder", "type": "action", "tool": "CodeGen",
     "notes": "Builds positions, orders, fills.", "depends_on": ["T1"]},
    {"id": "T3", "name": "Deliver through the lab flow", "type": "action", "tool": "Shell", "notes": "", "depends_on": ["T2"]},
]
IDS = {t["id"] for t in TASKS}


def _reply(**over):
    base = {
        "requirements": [
            {"requirement": "Display open positions plus recent orders and fills", "covered_by": ["T2"]},
            {"requirement": "Display the full audit trail", "covered_by": []},
            {"requirement": "Chart span buttons", "covered_by": ["T9"]},            # T9 is not a step of the plan
        ],
        "uncovered": [
            {"requirement": "Display the full audit trail", "why": "no step reads the audit trail",
             "step": {"name": "Add audit trail view", "type": "action", "tool": "CodeGen",
                      "notes": "Render the audit trail. Done when the page lists every audit row.",
                      "depends_on": ["T2", "T99"]}},
            {"requirement": "Display open positions plus recent orders and fills", "why": "contradiction",
             "step": {"name": "x", "type": "action", "tool": "LLM", "notes": "", "depends_on": []}},
        ],
    }
    base.update(over)
    return base


def test_the_verdict_is_held_to_the_plan_it_judged():
    reqs, unc, dropped = pc.read_verdict(_reply(), IDS)
    assert [r["covered_by"] for r in reqs] == [["T2"], [], []], "an id the plan does not have covers nothing"
    assert [u["requirement"] for u in unc] == ["Display the full audit trail"]
    assert dropped == ["Display open positions plus recent orders and fills"], \
        "an 'uncovered' the same reply lists as covered by a real step is a contradiction, not a step to add"


@pytest.mark.parametrize("bad", [None, [], {"requirements": "x", "uncovered": []}, {"uncovered": []},
                                 {"requirements": [], "uncovered": []}])
def test_a_reply_that_did_not_audit_is_refused(bad):
    with pytest.raises(ValueError):
        pc.read_verdict(bad, IDS)


def test_a_gap_is_repaired_through_the_planners_normalization_and_bounded():
    result = pc.CriticResult(ran=True, model="m", requirements=[], uncovered=[
        {"requirement": "Display the full audit trail", "why": "w",
         "step": {"name": "Add the full audit trail view now please", "type": "bogus", "tool": "Hammer",
                  "notes": "Render it.", "depends_on": ["T2", "T99"]}},
        {"requirement": "Show Sharpe ratio", "why": "w", "step": None},
        {"requirement": "Show turnover", "why": "w",
         "step": {"name": "Add turnover", "type": "action", "tool": "CodeGen", "notes": "", "depends_on": []}},
        {"requirement": "Show drawdown", "why": "w",
         "step": {"name": "Add drawdown", "type": "action", "tool": "CodeGen", "notes": "", "depends_on": []}},
    ])
    tasks = [dict(t) for t in TASKS] + [{"id": "COV1", "name": "taken", "type": "action", "tool": "LLM",
                                         "depends_on": []}]
    gaps = pc.repair_plan(tasks, result, max_added=2)
    assert [g["repaired_by"] for g in gaps] == ["COV2", None, "COV3", None]
    added = {t["id"]: t for t in tasks}
    a = added["COV2"]
    assert a["name"] == "Add the full audit trail", "the planner's 5-word cap applies"
    assert (a["type"], a["tool"]) == ("action", "LLM"), "unknown type/tool coerced like a planner task"
    assert a["depends_on"] == ["T2"], "an id the plan does not have is dropped from depends_on"
    assert "Display the full audit trail" in a["notes"] and a["notes"].startswith("Render it.")
    assert "no usable step" in gaps[1]["reason"]
    assert "cap of 2" in gaps[3]["reason"]
    rec = pc.coverage_record(result, gaps)
    assert [g["repaired_by"] for g in rec["added"]] == ["COV2", "COV3"]
    assert [g["requirement"] for g in rec["open"]] == ["Show Sharpe ratio", "Show drawdown"]
    warns = pc.coverage_warnings(rec)
    assert sum(w.startswith("plan_coverage_step_added") for w in warns) == 2
    assert sum(w.startswith("plan_coverage_gap") for w in warns) == 2
    assert pc.status_note(rec).startswith("; 2 requirement(s) no step covers: Show Sharpe ratio; Show drawdown")


def test_a_critic_that_did_not_run_is_said_so():
    rec = pc.coverage_record(pc.CriticResult(ran=False, error="timed out after 5s"), [])
    assert rec == {"ran": False, "model": None, "error": "timed out after 5s"}
    assert pc.coverage_warnings(rec)[0].startswith("plan_coverage_critic_did_not_run: timed out")
    assert "did not run" in pc.status_note(rec)
    ok = pc.coverage_record(pc.CriticResult(ran=True, requirements=[{"requirement": "a", "covered_by": ["T1"]}]), [])
    assert pc.coverage_warnings(ok) == [] and pc.status_note(ok) == ""


class _Resp:
    def __init__(self, success=True, model="critic-model", error=None):
        self.success, self.model, self.error = success, model, error


@pytest.mark.asyncio
async def test_the_call_is_tagged_and_sees_the_brief_and_every_step(monkeypatch):
    seen = {}

    async def fake(prompt, schema, **kw):
        seen.update(kind=cost_tracking.current_call_kind.get(), prompt=prompt, schema=schema, kw=kw)
        return _reply(), _Resp()
    monkeypatch.setattr(pc.model_router, "generate_json", fake)
    brief = {"title": "Dash", "goals": ["Display the full audit trail"], "constraints": ["no new secrets"],
             "outputs_expected": ["Full audit trail view"], "ambiguities": ["ignored"]}
    r = await pc.critique_plan(brief, TASKS, {"role": "model_general", "overrides": None})
    assert r.ran and r.model == "critic-model" and len(r.uncovered) == 1
    assert seen["kind"] == "plan.coverage_critic"
    assert seen["schema"] is pc.CRITIC_SCHEMA and seen["kw"]["role"] == "model_general"
    assert "overrides" not in seen["kw"]
    for t in TASKS:
        assert json.dumps(t["id"]) in seen["prompt"]
    assert "Full audit trail view" in seen["prompt"] and "ignored" not in seen["prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["raise", "timeout", "failed", "empty"])
async def test_a_critic_failure_never_raises(monkeypatch, mode):
    async def fake(prompt, schema, **kw):
        if mode == "raise":
            raise RuntimeError("provider down")
        if mode == "timeout":
            await asyncio.sleep(5)
        if mode == "failed":
            return None, _Resp(success=False, error="HTTP 429")
        return {"requirements": [], "uncovered": []}, _Resp()
    monkeypatch.setattr(pc.model_router, "generate_json", fake)
    monkeypatch.setattr(settings, "plan_coverage_critic_timeout_s", 0.05)
    r = await pc.critique_plan({"goals": ["g"]}, TASKS, {"role": "model_general"})
    assert r.ran is False and r.error
    assert {"raise": "provider down", "timeout": "timed out", "failed": "HTTP 429",
            "empty": "listed no requirement"}[mode] in r.error


def test_the_setting_is_off_by_default():
    from app.config import Settings
    assert Settings.model_fields["plan_coverage_critic_enabled"].default is False


def test_the_replay_harness_reports_a_verdict():
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location(
        "plan_replay", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "plan_replay.py")
    pr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pr)
    reqs, unc, dropped = pc.read_verdict(_reply(), IDS)
    row = pr.critic_row({"id": "69fe61c4-x", "title": "Dash"}, TASKS,
                        pc.CriticResult(ran=True, model="m", requirements=reqs, uncovered=unc, dropped=dropped))
    assert (row["requirements"], row["covered"], len(row["uncovered"])) == (3, 1, 1)
    assert row["uncovered"][0]["step"] == "Add audit trail view" and row["uncovered"][0]["after"] == ["T2", "T99"]


def test_the_replay_critic_builds_the_clients_and_applies_the_stored_overrides_first():
    """§17.2259 — the first harness run without the server's clients failed every call to the fallback model."""
    import importlib.util
    import inspect
    import pathlib
    spec = importlib.util.spec_from_file_location(
        "plan_replay", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "plan_replay.py")
    pr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pr)
    src = inspect.getsource(pr._critic)
    assert src.index("init_clients()") < src.index("critique_plan(")
    assert src.index("load_overrides_into_settings(db)") < src.index("critique_plan(")


def test_a_reply_that_names_the_requirement_text_is_read():
    """§17.2259 — the measured run: with the schema unenforced and thinking off, the model keyed the requirement
    ``text``. It is read as the same verdict, not as "listed no requirement"."""
    reply = {"requirements": [{"id": "R1", "text": "Display the full audit trail", "covered_by": ["T2"]},
                              {"id": "R2", "text": "Show turnover", "covered_by": []}],
             "uncovered": [{"text": "Show turnover", "why": "none", "step": None}]}
    reqs, unc, _ = pc.read_verdict(reply, IDS)
    assert [r["requirement"] for r in reqs] == ["Display the full audit trail", "Show turnover"]
    assert [u["requirement"] for u in unc] == ["Show turnover"]


@pytest.mark.asyncio
async def test_the_critic_runs_with_thinking_off(monkeypatch):
    seen = {}

    async def fake(prompt, schema, **kw):
        seen.update(kw)
        return _reply(), _Resp()
    monkeypatch.setattr(pc.model_router, "generate_json", fake)
    await pc.critique_plan({"goals": ["g"]}, TASKS, {"role": "model_general"})
    assert seen["think"] is False and seen["temperature"] == 0.0
