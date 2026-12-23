"""§17.2106 — a supervised read whose "Done when" was not met is not recorded done.

Live, job 0fb4ea7f, 2026-12-03 (hosts and accounts below are made up):

- RS1 "Read only, inside VM 110: read the engine's research sessions that are not finished; change nothing ... Done
  when it prints the session's row." Its three reads printed nothing (there was no such session); the frame's only
  check was `qm status 110` -- the place, not the step -- and the step was recorded done on exit 0.
- DDR1 "Done when it prints the `dry-run: nothing deleted` line": with nothing to delete the script returned before
  that line, exited 0, and the step was recorded done. §17.1630 reads only "prints `X`"; §17.2060's "the `X` line"
  was read only when the connection dropped.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import supervised_runs as sr

GUEST = 'MASS_PASSWORD="$MASS_PASSWORD" GUEST_USER="opuser" bash /tmp/in_vm_110.sh'

RS1 = {"title": "Read the unfinished research sessions",
       "description": "",
       "prompt_template": ("Read only, inside VM 110: read the engine's research sessions that are not finished; change "
                           "nothing.\nRun, as root inside the guest:\n`docker exec scaffold-postgres psql -U scaffold -d "
                           "scaffold_engine -Atc \"select id, status from research_sessions where status not in "
                           "('completed', 'cancelled', 'failed')\"`\nDone when it prints the session's row.")}
RS1_EMPTY = [  # the live record's shape: boot, start (the unit printed nothing), every later phase skipped
    {"command": f"{GUEST} boot", "ok": True, "exit": 0,
     "output": "VM 110 answers ssh at 10.20.30.40\n(skipped 2 later phases of `/tmp/in_vm_110.sh`: the guest already "
               "answered ssh on an earlier boot phase)"},
    {"command": f"{GUEST} start", "ok": True, "exit": 0,
     "output": "started scaffold-RS1 inside VM 110\nscaffold-RS1 finished (exit 0)\n(skipped 8 later phases of "
               "`/tmp/in_vm_110.sh`: scaffold-RS1 already ended clean on an earlier phase)"}]
RS1_ROW = [RS1_EMPTY[0], {"command": f"{GUEST} start", "ok": True, "exit": 0,
                          "output": "started scaffold-RS1 inside VM 110\n0b6e…|awaiting_decision\n"
                                    "scaffold-RS1 finished (exit 0)"}]

DDR1 = {"title": "Dry-run the corpus dedup backfill", "description": "",
        "prompt_template": ("Inside VM 110: dry-run the engine's corpus dedup backfill; delete nothing.\nRun, as root "
                            "inside the guest:\n`docker exec -w /code scaffold-orchestrator python scripts/dedup_backfill.py "
                            "--plan /var/log/scaffold/plan.jsonl 2>&1 | tail -n 40`\n"
                            "Done when it prints the `dry-run: nothing deleted` line.")}
DDR1_LIVE = [{"command": f"{GUEST} start", "ok": True, "exit": 0, "output": (
    "started scaffold-DDR1 inside VM 110\nrows scanned: 0; decisions: new=0 chain=0 (not applied) reject=0\n"
    "to delete: 0 (same-source 0)\nplan: 0 line(s) -> /var/log/scaffold/plan.jsonl\nscaffold-DDR1 finished (exit 0)")}]
DDR1_MET = [{"command": f"{GUEST} start", "ok": True, "exit": 0, "output": (
    "started scaffold-DDR1 inside VM 110\nrows scanned: 40; to delete: 3\n"
    "dry-run: nothing deleted (pass --apply --backup PATH to delete these rows)\nscaffold-DDR1 finished (exit 0)")}]

SRVCHK5 = {"title": "Read the server engine's health signals", "description": "",
           "prompt_template": ("Inside VM 110: read the server engine's own health signals; change nothing.\nRun, as "
                               "root inside the guest:\n`docker exec -w /code scaffold-orchestrator python "
                               "scripts/withdraw_orphan_exemplars.py 2>&1 || true`\n"
                               "Done when it prints the `exemplars in corpus` line.")}
SRVCHK5_LIVE = [{"command": f"{GUEST} start", "ok": True, "exit": 0, "output": (
    "VM 110 is at 10.20.30.40\nkey auth works for opuser@10.20.30.40\nstarted scaffold-SRVCHK5 inside VM 110\n"
    "exemplars in corpus: 0; orphans: 0\nscaffold-SRVCHK5 finished (exit 0)")}]

ACT = {"title": "Restart the orchestrator in VM 110", "description": "",
       "prompt_template": "Inside VM 110: restart the orchestrator.\nRun: `docker restart scaffold-orchestrator`\n"
                          "Done when the orchestrator answers its health check."}
ACT_RAN = [{"command": f"{GUEST} start", "ok": True, "exit": 0,
            "output": "started scaffold-ACT inside VM 110\nscaffold-ACT finished (exit 0)"}]


def _judge(empty_verdict: str):
    async def j(claim, cmds, pasted, expects=None):
        if "(the read printed nothing)" in pasted:
            return [{"id": "V1", "verdict": empty_verdict, "reason": "no row is shown"}]
        return [{"id": "V1", "verdict": "confirmed", "reason": "VM 110 is running"}]   # the place check
    return j


async def _run(node: dict, executed: list[dict], key: str, empty_verdict: str = "unknown"):
    db = mock_session()
    claim = MagicMock(); claim.rowcount = 1
    db.execute = AsyncMock(return_value=claim); db.commit = AsyncMock()
    cmds = [str(e["command"]) for e in executed]
    waiting = {"kind": "run", "node_key": key, "title": node["title"], "description": node["description"],
               "prompt_template": node["prompt_template"], "runbook": "## Run this", "commands": cmds,
               "verify": ["qm status 110"], "refused": []}
    judge = AsyncMock(side_effect=_judge(empty_verdict))
    with patch.object(sr, "channel", AsyncMock(return_value=(SimpleNamespace(name="pve-runner"), {"allow": ["ANY"]}))), \
         patch("app.modules.assist_supervised.gate_block", return_value=(cmds, [])), \
         patch("app.modules.assist_supervised.run_block", new=AsyncMock(return_value=[dict(e) for e in executed])), \
         patch("app.modules.assist_local_runner.run_probes",
               new=AsyncMock(return_value=("== V1 ==\nstatus: running\n", [{"id": "V1", "command": "qm status 110"}]))), \
         patch.object(sr, "_verify_verdicts", judge), \
         patch.object(sr, "diagnose_failure", AsyncMock(return_value="")):
        out = await sr.resolve_run(db, "j", key, "run", waiting)
    return out, judge


# ---- (a) a literal the Done when names as a line ----------------------------------------------------------------

def test_a_named_line_is_a_literal_unless_the_step_runs_it():
    assert sr.done_when_literals(DDR1) == ["dry-run: nothing deleted"]
    assert sr.done_when_literals(SRVCHK5) == ["exemplars in corpus"], "words with a space are not a command it runs"
    ran_it = {"prompt_template": "Run `uptime -s`.\nDone when it prints the `uptime -s` line."}
    assert sr.done_when_literals(ran_it) == [], "§17.2060's command output, not a literal"
    assert sr.done_when_literals(RS1) == [], "no backticked text"


@pytest.mark.asyncio
async def test_the_live_ddr1_without_its_line_is_not_done():
    out, _ = await _run(DDR1, DDR1_LIVE, "DDR1")
    assert out["node_status"] == "failed", out
    assert "`dry-run: nothing deleted` line" in out["reason"] and "does not meet its Done when" in out["reason"]


@pytest.mark.asyncio
async def test_ddr1_that_printed_its_line_is_done():
    out, _ = await _run(DDR1, DDR1_MET, "DDR1")
    assert out["node_status"] == "done", out.get("reason")


@pytest.mark.asyncio
async def test_the_live_srvchk5_that_printed_its_line_is_done():
    out, _ = await _run(SRVCHK5, SRVCHK5_LIVE, "SRVCHK5")
    assert out["node_status"] == "done", out.get("reason")


def test_template_chatter_never_counts_as_the_line():
    node = {"prompt_template": "Read only.\nDone when it prints the `started scaffold-X inside VM 110` line."}
    assert sr.done_when_literals_missing(node, [{"output": "started scaffold-X inside VM 110"}])


# ---- (b) a read-only step that printed nothing, checked only by where it runs ------------------------------------

def test_the_live_rs1_output_has_no_substance():
    assert sr.read_substance("\n".join(e["output"] for e in RS1_EMPTY)) == []
    assert sr.read_substance(SRVCHK5_LIVE[0]["output"]) == ["exemplars in corpus: 0; orphans: 0"]


@pytest.mark.asyncio
async def test_the_live_rs1_empty_read_is_not_done():
    out, judge = await _run(RS1, RS1_EMPTY, "RS1")
    assert out["node_status"] == "failed", out
    assert "the read printed nothing" in out["reason"] and "prints the session's row" in out["reason"]
    assert "can be the true one" in out["reason"], "the operator is told an empty answer may be right"
    assert any("(the read printed nothing)" in str(c.args[2]) for c in judge.await_args_list), "judged on its Done when"


@pytest.mark.asyncio
async def test_rs1_the_judge_confirms_empty_is_done():
    out, _ = await _run(RS1, RS1_EMPTY, "RS1", empty_verdict="confirmed")
    assert out["node_status"] == "done", out.get("reason")


@pytest.mark.asyncio
async def test_a_done_when_that_accepts_nothing_is_done_without_the_judge():
    node = dict(RS1, prompt_template=RS1["prompt_template"].replace(
        "prints the session's row.", "prints the session's row, or nothing when there is none."))
    out, judge = await _run(node, RS1_EMPTY, "RS1")
    assert out["node_status"] == "done", out.get("reason")
    assert not any("(the read printed nothing)" in str(c.args[2]) for c in judge.await_args_list)


@pytest.mark.asyncio
async def test_an_ordinary_read_that_prints_its_row_is_done():
    out, judge = await _run(RS1, RS1_ROW, "RS1")
    assert out["node_status"] == "done", out.get("reason")
    assert not any("(the read printed nothing)" in str(c.args[2]) for c in judge.await_args_list)


@pytest.mark.asyncio
async def test_an_act_step_is_unchanged():
    out, judge = await _run(ACT, ACT_RAN, "ACT")
    assert out["node_status"] == "done", out.get("reason")
    assert not any("(the read printed nothing)" in str(c.args[2]) for c in judge.await_args_list)


@pytest.mark.asyncio
async def test_a_read_with_a_real_check_is_left_to_its_check():
    assert await sr.an_empty_read({"title": "t", "prompt_template": RS1["prompt_template"]}, "RS1", RS1_EMPTY,
                                  ["bash /tmp/in_vm_110.sh check 'docker ps'"], [f"{GUEST} start"]) == []
