"""§17.3650 — a code step's refusal that ends in another step's file names that step, and an unchanged redraft is
redrawn before it spends an attempt.

Live (job 62bcf026 T9, 2026-12-26): the harness's sandbox run ended in `engine.py` line 283, `key = q["key"]` -- T7's
`check_consistency` reads a field the harness's question records lack. The refusal was the bare traceback, and the
three attempts each returned the refused draft byte for byte. The fixture is that refusal, T9's draft, and T7/T8.
"""
from __future__ import annotations

import json
import pathlib
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import execution_agent as xa
from app.sandbox import codegen_check as cc
from app.sandbox import job_files as jf

LIVE = json.loads((pathlib.Path(__file__).parent / "fixtures" / "sibling_traceback_job_2026_12_26.json").read_text())
REASON, STEPS, T9 = LIVE["reason"], LIVE["steps"], LIVE["t9"]
JOB = "62bcf026-0bc2-4ade-817f-f0765c48930a"


def _files_and_owners():
    files, own = jf.sibling_files(STEPS, "T9", T9["draft"])
    names = jf.module_names(STEPS + [{"node_key": "T9", "output_text": T9["draft"]}])
    titles = {s["node_key"]: s["title"] for s in STEPS}
    return files, {f"{m}.py": (k, titles.get(k, "")) for k, m in names.items() if k != "T9"}, own


def test_the_live_refusal_names_t7_its_line_the_callers_line_and_the_function():
    files, owners, own = _files_and_owners()
    assert own == "harness" and owners["engine.py"][0] == "T7"
    out = jf.name_the_sibling(REASON, files, owners, own, jf._source(T9["draft"]))
    assert out.startswith(REASON)
    added = out[len(REASON):]
    assert '`engine.py`, the code of step T7 ("Implement core inference engine")' in added
    assert '`check_consistency` at its line 283 runs `key = q["key"]`' in added
    assert "what this step passes has no key 'key'" in added                   # §17.3700
    assert "its line 635, `bad_ids = engine.check_consistency(questions)`." in added
    code = added.split("```python\n", 1)[1]
    assert code.lstrip().startswith("def check_consistency(") and 'q["key"]' in code


def test_a_failure_in_the_steps_own_code_is_left_as_it_is():
    files, owners, own = _files_and_owners()
    mine = REASON.rsplit('  File "/tmp/coderun-drppqh6b/engine.py"', 1)[0] + "NameError: name 'x' is not defined"
    assert jf.name_the_sibling(mine, files, owners, own) == mine
    as_own = REASON.replace("/engine.py", "/harness.py")
    assert jf.name_the_sibling(as_own, files, owners, own) == as_own
    assert jf.name_the_sibling("no traceback here", files, owners, own) == "no traceback here"
    unknown = REASON.replace("/engine.py", "/numpy_shim.py")      # a file the job did not write
    assert jf.name_the_sibling(unknown, files, owners, own) == unknown


@pytest.mark.asyncio
async def test_the_executor_check_gives_the_step_the_named_refusal():
    class _Res:
        def mappings(self):
            return self

        def all(self):
            return STEPS

    class _Sess:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *a, **k):
            return _Res()

    smoke = AsyncMock(return_value=cc.ExecCheckResult("fail", REASON))
    with patch("app.database.async_session", lambda: _Sess()), \
         patch("app.modules.execution_agent.codegen_exec_smoke", smoke):
        out = await jf.job_exec_smoke(JOB, "T9", T9["draft"])
    assert sorted(smoke.await_args.kwargs["siblings"]) == ["baseline.py", "engine.py", "harness.py"]
    assert out.verdict == "fail" and "step T7" in out.reason and out.reason.startswith(REASON)


def test_the_unchanged_draft_is_seen_and_a_changed_one_is_not():
    prior = xa._kept_prior(xa.failed_draft(T9["draft"]))
    assert xa.same_as_refused(T9["draft"], prior)
    assert xa.same_as_refused(T9["draft"].replace("\n", "   \n") + "\n\n", prior)   # trailing spaces aside
    assert not xa.same_as_refused(T9["draft"].replace('"key_letter"', '"key": "x", "key_letter"', 1), prior)
    assert not xa.same_as_refused(T9["draft"], "")
    long_ = "a = 1\n" * 12_000                      # past both cuts: compared as it was logged, then kept
    kept = xa._kept_prior(xa.failed_draft(long_))
    assert xa.same_as_refused(long_, kept)
    assert not xa.same_as_refused(long_ + "b = 2\n", kept)


@pytest.mark.asyncio
async def test_an_unchanged_redraft_is_redrawn_once_and_told_so():
    snap = {"prior_draft": xa._kept_prior(T9["draft"])}
    fixed = T9["draft"].replace('"key_letter"', '"key": "x", "key_letter"', 1)
    regen = AsyncMock(return_value=fixed)
    assert await xa._redraw_if_unchanged(T9["draft"], tool="CodeGen", node_snapshot=snap, regen=regen,
                                         node_key="T9") == fixed
    regen.assert_awaited_once()
    assert "returned unchanged" in regen.await_args.args[0]


@pytest.mark.asyncio
async def test_a_changed_draft_or_another_tool_is_not_redrawn():
    snap = {"prior_draft": xa._kept_prior(T9["draft"])}
    regen = AsyncMock(return_value="other")
    changed = T9["draft"] + "\n# changed"
    assert await xa._redraw_if_unchanged(changed, tool="CodeGen", node_snapshot=snap, regen=regen, node_key="T9") \
        == changed
    assert await xa._redraw_if_unchanged(T9["draft"], tool="LLM", node_snapshot=snap, regen=regen, node_key="T9") \
        == T9["draft"]
    assert await xa._redraw_if_unchanged(T9["draft"], tool="CodeGen", node_snapshot={}, regen=regen, node_key="T9") \
        == T9["draft"]
    regen.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_redraw_that_fails_or_comes_back_empty_keeps_the_draft():
    snap = {"prior_draft": xa._kept_prior(T9["draft"])}
    for regen in (AsyncMock(side_effect=RuntimeError("model gone")), AsyncMock(return_value="")):
        assert await xa._redraw_if_unchanged(T9["draft"], tool="CodeGen", node_snapshot=snap, regen=regen,
                                             node_key="T9") == T9["draft"]
    same = AsyncMock(return_value=T9["draft"])
    assert await xa._redraw_if_unchanged(T9["draft"], tool="CodeGen", node_snapshot=snap, regen=same,
                                         node_key="T9") == T9["draft"]


def test_the_executor_redraws_before_the_evidence_check():
    import inspect
    src = inspect.getsource(xa.execute_next_node)
    assert src.index("_redraw_if_unchanged(") < src.index("verify_node_output(")
