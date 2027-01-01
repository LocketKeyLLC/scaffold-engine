"""§17.4130 — a Shell step that runs the job's own program in the engine's sandbox is run there, not handed to the
operator's runner.

Live (job 62bcf026 T12 "Smoke-test in sandbox", 2026-12-27): "Run the program and harness inside the engine's sandbox
… No shell execution on the operator's machine". Tagged Shell, it was parked as hands-on and held for an unreachable
runner, and skipped. The step is the live one (tests/fixtures/t12_sandbox_step_2027_01_01.json).
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import sandbox_step as sb
from app.modules.step_classify import step_is_hands_on

T12 = json.loads((Path(__file__).parent / "fixtures" / "t12_sandbox_step_2027_01_01.json").read_text())
CLI = '''import argparse
def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")
    run_p = sub.add_parser(
        "run", help="run the benchmark")
    run_p.add_argument(
        "--output-path",
        default="benchmark_comparison.json")
    sub.add_parser("report")
if __name__ == "__main__":
    main()
'''
FILES = {"cli.py": CLI, "engine.py": "def infer():\n    return 1\n"}


def test_the_live_step_asks_for_the_sandbox_and_is_not_hands_on():
    assert sb.wants_sandbox(T12)
    assert step_is_hands_on(T12, shell_backend=False) == (False, "")


@pytest.mark.parametrize("node", [
    {"tool": "Shell", "title": "Restart Jellyfin", "prompt_template": "pct exec 105 -- systemctl restart jellyfin"},
    {"tool": "Shell", "title": "Smoke-test", "prompt_template": "Inside the sandbox on root@pve run the check."},
    {"tool": "Shell", "title": "Redeploy", "prompt_template": "ssh vm110 and rebuild in the engine's sandbox dir"},
])
def test_a_machine_step_stays_hands_on(node):
    assert not sb.wants_sandbox(node)
    assert step_is_hands_on(node, shell_backend=False) == (True, "tool:shell")


def test_only_a_shell_step_is_a_sandbox_step():
    assert not sb.wants_sandbox({**T12, "tool": "LLM"}) and not sb.wants_sandbox({**T12, "tool": "CodeGen"})


def test_the_plan_keeps_only_python_on_the_jobs_files_with_real_options():
    reply = ("```commands\n$ python cli.py run --output-path out.json\npython3 cli.py report\n"
             "python cli.py run --limit 1\n"                      # invented option (live: the model guessed --limit)
             "python cli.py report | tee x\n"                     # shell syntax
             "bash -c 'rm -rf /'\npython other.py\npython cli.py report\n```")
    assert sb.parse_plan(reply, FILES) == [["python", "cli.py", "run", "--output-path", "out.json"],
                                           ["python", "cli.py", "report"]]
    assert len(sb.parse_plan("\n".join(f"python engine.py {i}" for i in range(20)), FILES)) == 8


def test_the_prompt_shows_each_multiline_option_whole():
    shown = sb._cli_lines(CLI)
    assert any("'--output-path'" in ln and "default='benchmark_comparison.json'" in ln for ln in shown)
    assert "add_parser('run'" in sb.plan_prompt(T12["prompt_template"], FILES)


def test_the_markers_survive_parsing():
    """\\x1e is a line break to str.splitlines(): the first live replay read no result from a clean run."""
    out = sb.results_of('noise\n\x1eSANDBOX-STEP {"argv": ["python", "cli.py"], "rc": 0, "out": "ok\\n", "err": ""}\n')
    assert out == [{"argv": ["python", "cli.py"], "rc": 0, "out": "ok\n", "err": ""}]


def test_the_record_says_what_ran_and_what_did_not():
    plan = [["python", "cli.py", "run"], ["python", "cli.py", "report"]]
    ok = sb.record(FILES, [{"argv": plan[0], "rc": 0, "out": "done\n", "err": ""},
                           {"argv": plan[1], "rc": 0, "out": "table\n", "err": ""}], plan)
    assert ok.status == "done" and "exit code 0" in ok.output and "Result: all 2 commands exited 0." in ok.output
    assert "not the operator's machine" in ok.output and "cli.py, engine.py" in ok.output
    bad = sb.record(FILES, [{"argv": plan[0], "rc": 2, "out": "", "err": "usage: cli.py\n"}], plan, "the run ended")
    assert bad.status == "failed" and "stderr:" in bad.output and "Not run: `python cli.py report`" in bad.output
    assert bad.reason == "Result: 0 of 2 commands exited 0; did not: `python cli.py run` (2); 1 not run."
    long = sb.record(FILES, [{"argv": plan[0], "rc": 0, "out": "\n".join(map(str, range(100))), "err": ""}],
                     plan[:1])
    assert "… (60 earlier lines not shown)\n60\n" in long.output and "\n99\n```" in long.output


def _db(brief: str = "Build a benchmark program") -> MagicMock:
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock(scalar=MagicMock(return_value=brief)))
    return db


@pytest.mark.asyncio
async def test_not_a_sandbox_step_no_code_or_a_deploy_job_is_handed_back():
    with patch.object(sb, "_job_files", AsyncMock(return_value=FILES)):
        assert await sb.run_sandbox_step(_db(), "j", {"tool": "Shell", "prompt_template": "systemctl restart x"}) is None
        with patch("app.modules.step_classify.deploy_target_guest", return_value="CT 105"):
            assert await sb.run_sandbox_step(_db(), "j", T12) is None
    with patch.object(sb, "_job_files", AsyncMock(return_value={})):
        assert await sb.run_sandbox_step(_db(), "j", T12) is None


def _reply(text: str):
    return AsyncMock(return_value=MagicMock(text=text))


@pytest.mark.asyncio
async def test_a_run_is_recorded_from_the_sandbox_and_nothing_else():
    from app.sandbox.client import CodeRunResult
    stdout = "".join('\x1eSANDBOX-STEP ' + json.dumps({"argv": a, "rc": 0, "out": f"{a[2]} ok\n", "err": ""}) + "\n"
                     for a in (["python", "cli.py", "run"], ["python", "cli.py", "report"]))
    run = AsyncMock(return_value=CodeRunResult(ok=True, exit_code=0, stdout=stdout))
    with patch.object(sb, "_job_files", AsyncMock(return_value=FILES)), \
         patch("app.model_router.chat", _reply("```commands\npython cli.py run\npython cli.py report\n```")), \
         patch("app.sandbox.client.run_code", run):
        out = await sb.run_sandbox_step(_db(), "j", T12)
    assert out.status == "done" and "run ok" in out.output and "report ok" in out.output
    assert " UTC (isolated" in out.output                                  # §17.4132 — dated
    sent = run.await_args.args[0]
    assert set(FILES) <= set(sent) and json.loads(sent["_sandbox_plan.json"])["plan"] == [
        ["python", "cli.py", "run"], ["python", "cli.py", "report"]]
    # §17.4131 — within the sandbox's bounds (le=300): live, three commands asked for 390 s and were refused (422)
    assert run.await_args.kwargs["timeout_s"] <= 300 and run.await_args.kwargs["cpu_seconds"] <= 300


def test_every_plan_size_fits_the_sandbox():
    for n in range(1, 9):
        spec = sb.sandbox_spec([["python", "cli.py"]] * n)
        assert spec["each_s"] * n <= 300 - 20 and spec["each_s"] >= 10


@pytest.mark.asyncio
async def test_no_plan_or_no_sandbox_fails_the_step_honestly():
    from app.sandbox.client import CodeRunResult
    with patch.object(sb, "_job_files", AsyncMock(return_value=FILES)), \
         patch("app.model_router.chat", _reply("I would run the tests.")):
        out = await sb.run_sandbox_step(_db(), "j", T12)
    assert out.status == "failed" and "no runnable command" in out.reason
    with patch.object(sb, "_job_files", AsyncMock(return_value=FILES)), \
         patch("app.model_router.chat", _reply("python cli.py report")), \
         patch("app.sandbox.client.run_code", AsyncMock(return_value=CodeRunResult(ok=False, error="coderunner disabled"))):
        out = await sb.run_sandbox_step(_db(), "j", T12)
    assert out.status == "failed" and "did not run it" in out.reason and "`python cli.py report`" in out.output


@pytest.mark.asyncio
async def test_the_executor_settles_a_sandbox_run_and_hands_back_anything_else():
    from app.modules import execution_agent as ea
    node = {**T12, "id": "n1"}
    db = MagicMock(commit=AsyncMock())
    with patch("app.modules.sandbox_step.run_sandbox_step", AsyncMock(return_value=sb.Outcome("done", "rec", "ok"))), \
         patch.object(ea, "_set_node_status", AsyncMock(return_value=True)) as st, \
         patch.object(ea, "_log_execution", AsyncMock()), \
         patch.object(ea, "_hand_back_for_approval", AsyncMock()) as back:
        res = await ea._sandbox_or_hand_back(db, "j", node, "Shell")
    assert res["status"] == "done" and res["verified"] and res["output"] == "rec" and not back.await_count
    assert st.await_args.args[1:3] == ("n1", "done") and st.await_args.kwargs["expected_status"] == "running"
    held = {"status": "needs_approval"}
    with patch("app.modules.sandbox_step.run_sandbox_step", AsyncMock(return_value=None)), \
         patch.object(ea, "_hand_back_for_approval", AsyncMock(return_value=held)):
        assert await ea._sandbox_or_hand_back(db, "j", node, "Shell") is held
    with patch("app.modules.sandbox_step.run_sandbox_step", AsyncMock(side_effect=RuntimeError("boom"))), \
         patch.object(ea, "_hand_back_for_approval", AsyncMock(return_value=held)):
        assert await ea._sandbox_or_hand_back(db, "j", node, "Shell") is held


def test_the_record_says_when_it_ran():
    """§17.4132 — live: T13 kept "Smoke test, 2026-12-27" over T12's 2027-01-01 run; the record named no date."""
    from datetime import datetime, timedelta, timezone
    plan = [["python", "cli.py"]]
    res = [{"argv": plan[0], "rc": 0, "out": "", "err": ""}]
    when = datetime(2027, 1, 1, 8, 39, tzinfo=timezone(timedelta(hours=-5)))
    assert "Run in the engine's sandbox on 2027-01-01 at 13:39 UTC (isolated" in sb.record(FILES, res, plan, when=when).output
    assert "Run in the engine's sandbox (isolated" in sb.record(FILES, res, plan).output
