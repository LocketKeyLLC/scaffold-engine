"""§17.4000 — a text step that reads files from the operator's own run is reviewed against those files: every clause of
its output that says something did not happen is listed by the engine, the reviewer names the file entries where it
did, and any such entry fails the output whatever the reviewer's verdict says.

Live (job 62bcf026, 2026-12-28): T13 said the τ = 0 cut-off "left a single survivor without any rule firing" and T14
"nothing was eliminated by a rule there at all" on Q2–Q4, while the attached benchmark_comparison.json lists R8 and R7
removing Q2's B and C, R7 Q3's D and R6 Q4's C. The presence checker saw only the title and the output; both passed.
Replays before the denial list (glm-5.3-flash, then deepseek-v4-pro told to check every claim): the reviewer checked
every figure, quoted R8/R7/R6 in its own evidence, and still called "without any rule firing" agreeing.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import execution_verify as ev
from tests.conftest import mock_session

# the live sentences (T13 and T14, 2026-12-28)
T13_SLIP = ("The cut-off at 0 was expected almost never to remove anything, since a language model almost never emits "
            "an exact zero (Part 1 §2); on these three questions it did, and left a single survivor without any rule "
            "firing.")
T14_SLIP = "On Q2, Q3 and Q4 no rule fired wrongly — nothing was eliminated by a rule there at all."
OUTPUT = f"""## Part 3 — Test Record

- Q2 — key A; scores 0.00/0.00/0.00/1.00; baseline D; binary D; warning no, no, no, no; forced yes, yes, yes, yes.

```text
Rule-attribution mismatches: 3   no rule here is a claim
```

Forced check, 2026-12-28. The re-check reports 3 forced mismatches. {T13_SLIP} {T14_SLIP}
"""
# the measured run's own record for Q2–Q4 at τ = 0 (benchmark_comparison.json, engine_by_tau → 0.0 → results)
FILES = [{"name": "benchmark_comparison.json", "content": json.dumps({"engine_by_tau": {"0.0": {"results": [
    {"question_id": "Q2", "eliminations": {"A": "cutoff", "B": "R8", "C": "R7"}},
    {"question_id": "Q3", "eliminations": {"A": "cutoff", "B": "cutoff", "D": "R7"}},
    {"question_id": "Q4", "eliminations": {"A": "cutoff", "B": "cutoff", "C": "R6"}}]}}})}]
COUNTER = ['Q2 0.0 eliminations: B R8, C R7', 'Q3 0.0 eliminations: D R7', 'Q4 0.0 eliminations: C R6']


def test_the_engine_lists_every_denial_outside_headings_data_rows_and_code():
    sents = ev.absolute_sentences(OUTPUT)
    assert T13_SLIP in sents
    assert "On Q2, Q3 and Q4 no rule fired wrongly — nothing was eliminated by a rule there at all." in sents
    assert not [s for s in sents if s.startswith(("- Q2", "##", "Rule-attribution"))], sents


def test_each_denial_is_its_own_clause_the_live_ones_included():
    assert ev.denials(T13_SLIP) == ["never to remove anything", "never emits an exact zero", "without any rule firing"]
    assert ev.denials(T14_SLIP) == ["no rule fired wrongly", "nothing was eliminated by a rule there at all"]
    assert ev.denials("It ran end to end.") == []


def test_a_counter_entry_contradicts_whatever_the_verdict_says_and_an_empty_one_does_not():
    agreed_but_countered = {"quote": T13_SLIP, "files_show": "Q2 A cutoff, B R8", "agrees": True,
                            "denied": "a rule removed a candidate on Q2–Q4", "counter_entries": COUNTER}
    no_counter = {"quote": "Nothing touches the network.", "files_show": "", "agrees": True,
                  "denied": "network access", "counter_entries": []}
    denied_nothing = {"quote": "65% (13 of 20).", "files_show": "accuracy 0.65", "agrees": True, "denied": "",
                      "counter_entries": ["stray"]}
    disagreed = {"quote": "refusals 11", "files_show": "refusals 10", "agrees": False, "denied": "",
                 "counter_entries": []}
    got = ev.contradicted_claims({"claims": [agreed_but_countered, no_counter, denied_nothing, disagreed]})
    assert got == [f'"{T13_SLIP}" -- the files show: ' + "; ".join(COUNTER),
                   '"refusals 11" -- the files show: refusals 10']
    assert ev.contradicted_claims({}) == [] and ev.contradicted_claims({"claims": "x"}) == []


def _resp(args: dict) -> SimpleNamespace:
    return SimpleNamespace(success=True, text="", error=None, tool_calls=[SimpleNamespace(arguments=args)])


class _NoCache:
    async def get(self, *a):
        return None

    async def put(self, *a):
        return None


async def _review(args: dict, files=FILES):
    call = AsyncMock(return_value=_resp(args))
    with patch.object(ev.model_router, "tool_call", new=call), patch.object(ev, "get_verifier_cache", return_value=_NoCache()):
        verdict = await ev._verify_output("Record smoke-test in design doc", OUTPUT, files=files)
    return verdict, call


SLIP_CLAIM = {"quote": T13_SLIP, "files_show": "Q2 A cutoff, B R8, C R7", "agrees": True,
              "denied": "a single survivor left without any rule firing", "counter_entries": COUNTER}


@pytest.mark.asyncio
async def test_the_live_slip_fails_the_step_and_the_retry_is_told_which_entries():
    (status, reason, _c), call = await _review({"pass": True, "reason": "figures match", "confidence": 0.9,
                                                 "claims": [SLIP_CLAIM]})
    assert status == "fail"
    assert reason.startswith("The reviewer passed it but named statement(s) the operator's files contradict: "
                             f'"{T13_SLIP}" -- the files show: Q2 0.0 eliminations: B R8, C R7')
    kw = call.call_args.kwargs
    assert kw["tools"] == [ev.FILE_VERIFY_TOOL] and kw["role"] == ev.settings.operator_file_check_role
    sent = kw["messages"][1]["content"]
    assert '<operator_file name="benchmark_comparison.json">' in sent and '"B": "R8"' in sent
    assert f'- DENIES "without any rule firing" IN: {T13_SLIP}' in sent
    assert ev.FILE_CHECK_RULES in kw["messages"][0]["content"]


@pytest.mark.asyncio
async def test_a_fail_names_its_contradictions_and_a_clean_record_passes():
    (status, reason, _c), _ = await _review({"pass": False, "reason": "rules fired", "confidence": 0.9,
                                              "claims": [SLIP_CLAIM]})
    assert status == "fail" and reason.startswith("rules fired | Contradicted by the operator's files: ")
    clean = dict(SLIP_CLAIM, counter_entries=[])
    (status, reason, _c), _ = await _review({"pass": True, "reason": "matches", "confidence": 0.9, "claims": [clean]})
    assert (status, reason) == ("pass", "matches")


@pytest.mark.asyncio
async def test_a_step_with_no_files_keeps_the_presence_check_unchanged():
    (status, _r, _c), call = await _review({"pass": True, "reason": "ok", "confidence": 0.9}, files=None)
    kw = call.call_args.kwargs
    assert status == "pass" and kw["tools"] == [ev.VERIFY_TOOL] and kw["role"] == "model_verifier"
    assert kw["messages"] == [{"role": "system", "content": ev.VERIFY_SYSTEM},
                              {"role": "user", "content": f"TASK: Record smoke-test in design doc\n\nOUTPUT:\n{OUTPUT}"}]


# ── the production path ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_executor_hands_the_step_s_files_to_its_reviewer():
    import app.modules.execution_agent as xa
    db = mock_session(); db.commit = AsyncMock()
    rows = MagicMock(); rows.mappings.return_value.all.return_value = []; rows.fetchall.return_value = []
    db.execute = AsyncMock(return_value=rows)
    sess = MagicMock(); sess.return_value.__aenter__ = AsyncMock(return_value=db)
    sess.return_value.__aexit__ = AsyncMock(return_value=False)
    job = AsyncMock(return_value={"id": "job-1", "status": "running", "refined_brief": {"description": "A benchmark."}})
    node = AsyncMock(return_value={
        "id": "node-13", "node_key": "T13", "title": "Record smoke-test in design doc", "tool": "LLM",
        "node_type": "llm", "prompt_template": "Record the measured run.", "domain": None, "depends_on": [],
        "assigned_model": None, "retry_count": 0, "last_verification_reason": None,
        "tool_config": json.dumps({"operator_files": FILES})})

    async def chat(messages, **kw):
        return SimpleNamespace(text=OUTPUT, success=True, model="m", error=None, tool_calls=None,
                               fallback_used=False, prompt_tokens=1, completion_tokens=1, retries=0)
    verify = AsyncMock(return_value=("pass", "ok", 0.9))
    with patch.object(xa.settings, "execution_optimize_enabled", False), \
         patch.object(xa.settings, "best_of_n_enabled", False), \
         patch.object(xa.settings, "node_token_streaming_enabled", False), \
         patch("app.modules.execution_agent.async_session", sess), \
         patch("app.modules.execution_agent._get_job", job), \
         patch("app.modules.execution_agent._get_next_node", node), \
         patch("app.modules.execution_agent._fetch_upstream_outputs", new=AsyncMock(return_value={})), \
         patch("app.modules.execution_agent.fetch_upstream_flagged", new=AsyncMock(return_value=set())), \
         patch("app.modules.execution_agent._fetch_rag_context", new=AsyncMock(return_value="")), \
         patch("app.modules.execution_agent.model_router.chat", new=chat), \
         patch("app.modules.execution_agent._verify_output", new=verify), \
         patch("app.modules.execution_agent._set_node_status", new=AsyncMock()), \
         patch("app.modules.execution_agent._log_execution", new=AsyncMock()):
        await xa.execute_next_node("job-1")
    assert verify.await_args.kwargs["files"] == FILES
