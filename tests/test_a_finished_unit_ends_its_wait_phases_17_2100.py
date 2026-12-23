"""§17.2100 — a detached in-guest step stops waiting once its unit finished.

Live (job 0fb4ea7f RD95–RD97, 2026-12-01): the in-guest templates run a step as `start`, `wait` ×N, `last` (§17.1317),
the ssh one with three `boot` phases before them (§17.1744). The unit finished on an early phase and every later
phase still ran -- ~4 guest calls each -- printing "(the log was printed by the phase that saw scaffold-RD97 finish)"
and "scaffold-RD97 finished (exit 0)" twenty times in the record; the boots printed "VM 110 answers ssh at …" three
times.

These drive the PRODUCTION `run_block` (only the runner's transport is faked: a guest whose unit finishes on a given
phase) and `resolve_run` on top of it. Addresses and accounts are invented.
"""
from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.modules import assist_supervised as sw
from app.modules import runbook_templates as rt
from app.modules import supervised_runs as sr

pytestmark = pytest.mark.smoke

GID = "910"
UNIT = "scaffold-RD2100"
_PHASE_RE = re.compile(r"bash\s+(/tmp/in_(?:vm|ct)_\d+(?:_agent)?\.sh)\s+(\w+)")


def _agent_run() -> list[str]:
    return [c.replace("{GID}", GID) for c in rt.RUN_IN_VM_VIA_AGENT.run]


def _ssh_run(waits: int = 7) -> list[str]:
    return [c.replace("{GID}", GID).replace("<{GUEST_USER_NAME}>", "opsuser") for c in rt._reach_run(waits)]


class _Guest:
    """The runner's transport for one guest: its unit finishes (or fails) on the `finish_on`-th start/wait/last phase;
    the boot phases answer from `answers_on` on. Every phase it is asked to run is recorded."""

    def __init__(self, finish_on: int, exit_code: int = 0, answers_on: int = 1):
        self.finish_on, self.exit_code, self.answers_on = finish_on, exit_code, answers_on
        self.calls: list[str] = []
        self.unit_phases = 0
        self.boots = 0

    async def __call__(self, spec_, tool, args):
        cmd = args["command"]
        m = _PHASE_RE.search(cmd)
        phase = m.group(2) if m else "other"
        self.calls.append(phase)
        r = MagicMock()
        r.structured = None
        if phase == "boot":
            self.boots += 1
            out = (f"VM {GID} answers ssh at 10.77.0.42" if self.boots >= self.answers_on
                   else f"STILL BOOTING: VM {GID} does not answer ssh at 10.77.0.42 yet (the next phase keeps waiting)")
            r.text = f"[exit 0]\n{out}\n"
            return r
        if phase not in ("start", "wait", "last"):
            r.text = "[exit 0]\nok\n"
            return r
        self.unit_phases += 1
        lines = [f"started {UNIT} inside {GID}"] if phase == "start" else []
        code = 0
        if self.unit_phases < self.finish_on:
            if phase == "last":
                lines.append(f"FAILED: {UNIT} is still running after the whole wait budget; the step did not finish")
                code = 1
            else:
                lines.append(f"STILL RUNNING: {UNIT} inside {GID} (waited 165 s more; the next command keeps waiting)")
        elif self.unit_phases == self.finish_on:
            lines += ["deployed 1a2b3c4d", "-- exit 0"]
            if self.exit_code == 0:
                lines.append(f"{UNIT} finished (exit 0)")
            else:
                lines.append(f"FAILED: {UNIT} ended with exit={self.exit_code}")
                code = self.exit_code
        else:                                      # what the template prints on every phase after the finish
            lines += [f"(the log was printed by the phase that saw {UNIT} finish)", f"{UNIT} finished (exit 0)"]
        r.text = f"[exit {code}]\n" + "\n".join(lines) + "\n"
        return r


def _spec():
    spec = MagicMock()
    spec.name = "pve-runner"
    spec.headers = {"X-Runner-Token": "tok"}
    return spec


@pytest.mark.asyncio
async def test_a_unit_finished_on_phase_two_runs_no_later_phase():
    run = _agent_run()
    assert len(run) == 9
    guest = _Guest(finish_on=2)
    with patch("app.modules.mcp_client.call_tool", new=guest):
        done = await sw.run_block(_spec(), run)
    assert guest.calls == ["start", "wait"], "phases 3..9 were sent to the guest after the unit finished"
    assert len(done) == len(run), "every command is accounted for"
    assert all(d["ok"] for d in done)
    assert [bool(d.get("skipped")) for d in done] == [False, False] + [True] * 7
    assert done[1]["exit"] == 0 and f"{UNIT} finished (exit 0)" in done[1]["output"]
    rec = sw.record_text("pve-runner", done)
    assert rec.count(f"{UNIT} finished (exit 0)") == 1, rec
    assert "(the log was printed" not in rec
    assert rec.count("(skipped 7 later phases of `/tmp/in_vm_910_agent.sh`") == 1, rec
    assert "(skipped" in sw.render_note("pve-runner", done, [])


@pytest.mark.asyncio
async def test_the_boot_answer_is_printed_once_and_the_secret_wrap_is_still_read():
    run = _ssh_run(7)                              # boot ×3, start, wait ×7, last
    guest = _Guest(finish_on=1)
    with patch("app.modules.mcp_client.call_tool", new=guest):
        done = await sw.run_block(_spec(), run, env={"MASS_PASSWORD": "not-a-real-password"})
    assert guest.calls == ["boot", "start"], guest.calls
    assert done[0]["command"].startswith("bash -c "), "the phase ran inside the secret wrap"
    rec = sw.record_text("pve-runner", done)
    assert rec.count("answers ssh at") == 1, rec
    assert "(skipped 2 later phases of `/tmp/in_vm_910.sh`: the guest already answered ssh" in rec
    assert "(skipped 8 later phases of `/tmp/in_vm_910.sh`: scaffold-RD2100 already ended clean" in rec
    assert "not-a-real-password" not in rec


@pytest.mark.asyncio
async def test_a_guest_still_booting_keeps_booting():
    guest = _Guest(finish_on=3, answers_on=2)
    with patch("app.modules.mcp_client.call_tool", new=guest):
        await sw.run_block(_spec(), _ssh_run(7))
    assert guest.calls == ["boot", "boot", "start", "wait", "wait"], guest.calls


@pytest.mark.asyncio
async def test_a_failed_unit_still_fails_the_block_with_its_own_exit():
    guest = _Guest(finish_on=2, exit_code=3)
    with patch("app.modules.mcp_client.call_tool", new=guest):
        done = await sw.run_block(_spec(), _agent_run())
    assert guest.calls == ["start", "wait"]
    assert len(done) == 2 and not done[-1]["ok"] and done[-1]["exit"] == 3
    assert not any(d.get("skipped") for d in done)


@pytest.mark.asyncio
async def test_a_unit_still_running_is_waited_on_to_the_last_phase():
    guest = _Guest(finish_on=99)
    with patch("app.modules.mcp_client.call_tool", new=guest):
        done = await sw.run_block(_spec(), _agent_run())
    assert guest.calls == ["start"] + ["wait"] * 7 + ["last"]
    assert not done[-1]["ok"] and not any(d.get("skipped") for d in done)


@pytest.mark.asyncio
async def test_another_steps_phases_are_not_skipped():
    other = [c.replace(f"in_vm_{GID}_agent", "in_vm_911_agent") for c in _agent_run()[:2]]
    guest = _Guest(finish_on=2)
    with patch("app.modules.mcp_client.call_tool", new=guest):
        await sw.run_block(_spec(), _agent_run()[:3] + other)
    # the first script's third phase is skipped; the other script's start still runs (it then sees its own finish)
    assert guest.calls == ["start", "wait", "start"], guest.calls


def test_a_command_that_only_mentions_a_phase_word_is_never_skipped():
    finished, booted = {"/tmp/in_vm_910.sh": UNIT}, {"/tmp/in_vm_910.sh": "yes"}
    assert sw.phase_done_skip("echo wait for it", finished, booted) == ""
    assert sw.phase_done_skip("cat /tmp/in_vm_910.sh", finished, booted) == ""
    assert sw.phase_done_skip("bash /tmp/in_vm_910.sh check 'uptime -s'", finished, booted) == ""
    assert sw.phase_done_skip("bash /tmp/in_vm_910.sh wait", finished, booted)


WAITING = {
    "kind": "run", "node_key": "RD2100", "runbook": "## Run this",
    "title": f"VM {GID}: redeploy the engine at the merged commit",
    "description": "", "prompt_template": f"Pull and rebuild inside VM {GID}. Done when it prints `deployed`.",
    "commands": _agent_run(), "verify": ["echo deployed"], "refused": []}


@pytest.mark.asyncio
async def test_resolve_run_records_the_finish_once_and_the_step_done():
    db = mock_session()
    claim = MagicMock()
    claim.rowcount = 1
    db.execute = AsyncMock(return_value=claim)
    db.commit = AsyncMock()
    guest = _Guest(finish_on=2)
    ran = [{"id": "V1", "command": "echo deployed", "ok": True, "ran": True, "exit": 0}]
    with patch.object(sr, "channel", AsyncMock(return_value=(_spec(), {"allow": ["ANY"]}))), \
         patch("app.modules.assist_supervised.gate_block", return_value=(list(WAITING["commands"]), [])), \
         patch("app.modules.mcp_client.call_tool", new=guest), \
         patch("app.modules.assist_local_runner.run_probes",
               new=AsyncMock(return_value=("== V1 ==\ndeployed\n", ran))), \
         patch("app.modules.rewrite_guard.destructive_rewrites", new=AsyncMock(return_value=[])), \
         patch("app.modules.address_watch.around_run", new=AsyncMock(return_value=([], {}))), \
         patch("app.modules.address_watch.after_run", new=AsyncMock(return_value=None)), \
         patch("app.modules.machine_truth.after_step_done", new=AsyncMock(return_value=None)), \
         patch("app.modules.assist_state_check.judge_outputs",
               new=AsyncMock(side_effect=lambda probes, pasted, **_k: [
                   {"id": p["id"], "verdict": "confirmed", "reason": "prints deployed", "claim": p["claim"],
                    "command": p["command"]} for p in probes])), \
         patch.object(sr, "_RECHECK_DELAY_S", 0), \
         patch.object(sr, "diagnose_failure", AsyncMock(return_value="")):
        out = await sr.resolve_run(db, "job-2100", "RD2100", "run", WAITING)
    assert out["node_status"] == "done", out.get("reason")
    assert guest.calls == ["start", "wait"]
    records = [str((c.args[1] if len(c.args) > 1 else {}).get("out") or "") for c in db.execute.call_args_list]
    record = next(r for r in records if "## Executed on pve-runner" in r)
    assert record.count(f"{UNIT} finished (exit 0)") == 1, record
    assert "(the log was printed" not in record
    assert record.count("(skipped 7 later phases") == 1, record


def test_the_skip_line_and_the_boot_answer_are_template_chatter_not_a_reads_findings():
    out = ("VM 910 answers ssh at 10.77.0.42\nSTILL BOOTING: VM 910 does not answer ssh at 10.77.0.42 yet\n"
           "(skipped 7 later phases of `/tmp/in_vm_910.sh`: scaffold-RD2100 already ended clean on an earlier phase)\n"
           "deployed 1a2b3c4d")
    assert sr.read_substance(out) == ["deployed 1a2b3c4d"]
