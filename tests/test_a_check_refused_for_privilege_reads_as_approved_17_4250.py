"""§17.4250 — after an approved block, a plain check the read-only channel refused for privilege is read once more on
the approved channel when the runner elevates; the record says so.

Live (job c937f020 T8, 2027-01-02 12:35): the approved block wrote task_set.jsonl into a folder under the operator's
home (mode 750) as root. Both checks -- `wc -l …/task_set.jsonl` and `sha256sum …/engine.py` -- went to the read-only
channel as the unprivileged runner user, were refused, and the step failed on "nothing confirmed the work" although
the file had landed. The checks are the live ones (home folder masked); the refusal is the runner's own text
(scripts/local_runner_mcp.py `_privilege_note`).
"""
from __future__ import annotations

import inspect
from unittest.mock import MagicMock, patch

import pytest

from app.modules import keep_checking
from app.modules import supervised_runs as sr

FOLDER = "/home/operator/bench/trap-benchmark"
CHECKS = [f"wc -l {FOLDER}/task_set.jsonl", f"sha256sum {FOLDER}/engine.py"]
ROOT_ANSWERS = {CHECKS[0]: f"20 {FOLDER}/task_set.jsonl",
                CHECKS[1]: f"eefb7d4898d8a28a8ac5d20c112e7dc06b0086ba8a80370e921e6520bafe462e  {FOLDER}/engine.py"}
PRIVILEGE = ("(the runner is UNPRIVILEGED and this command needs root — the output below is a "
             "permission refusal, not a statement about your system. To let this one through, "
             "add it to the runner's --sudo-allow list and the matching sudoers rule.)\n"
             "wc: /home/operator/bench/trap-benchmark/task_set.jsonl: Permission denied")
LAPTOP = {"sudo": True, "allow": ["ANY"]}


async def _verify(checks, policy, *, read_only_answer=PRIVILEGE, root=None):
    spec = MagicMock(); spec.name = "laptop-runner"
    sent: list[list[str]] = []

    async def fake_call(spec_, tool, args):
        r = MagicMock(); r.text = read_only_answer; r.is_error = False; r.structured = None
        return r

    async def fake_block(spec_, cmds, env=None, **kw):
        sent.append(list(cmds))
        return [root(c) if root else {"command": c, "output": ROOT_ANSWERS.get(c, ""), "exit": 0, "ok": True,
                                      "refused": False, "unreachable": False} for c in cmds]

    with patch("app.modules.mcp_client.call_tool", new=fake_call), \
         patch("app.modules.assist_supervised.run_block", new=fake_block):
        pasted, ran = await sr.run_verify(spec, checks, {}, approved_policy=policy)
    return pasted, ran, sent


@pytest.mark.asyncio
async def test_the_live_checks_are_read_as_root_and_the_record_says_so():
    pasted, ran, sent = await _verify(CHECKS, LAPTOP)
    assert sent == [[CHECKS[0]], [CHECKS[1]]]                           # one at a time: one refusal stops nothing
    assert all(r["ran"] and r["ok"] and r["elevated"] for r in ran)
    assert sr._has_evidence(pasted, ran)
    report = sr.elevated_note(ran) + sr._probe_report(pasted, ran)
    assert report.startswith("(V1, V2 read as root on the approved channel")
    assert f"$ {CHECKS[0]}\n20 {FOLDER}/task_set.jsonl" in report
    record = "## Verify\n```bash\n" + "\n".join(CHECKS) + "\n```\n\n## Verify results\n" + report
    assert [c["command"] for c in keep_checking.checks_in(record)] == CHECKS   # the note is not a check


@pytest.mark.asyncio
async def test_no_second_read_without_an_approval_an_elevating_runner_or_a_privilege_refusal():
    for policy in (None, {"sudo": False, "allow": ["ANY"]}):
        _p, ran, sent = await _verify(CHECKS, policy)
        assert sent == [] and not any(r["ran"] for r in ran)
    _p, ran, sent = await _verify(CHECKS, LAPTOP, read_only_answer="(timed out after 20s)")
    assert sent == [] and not any(r["ran"] for r in ran)
    _p, ran, sent = await _verify(CHECKS, LAPTOP, read_only_answer="20 x")        # answered: nothing more to do
    assert sent == [] and all(r["ran"] and not r.get("elevated") for r in ran)


@pytest.mark.asyncio
async def test_a_check_that_writes_is_never_read_as_root_and_a_root_refusal_keeps_the_privilege_refusal():
    writes = f"wc -l {FOLDER}/task_set.jsonl > {FOLDER}/count.txt"
    _p, ran, sent = await _verify([writes, CHECKS[1]], LAPTOP)
    assert sent == [[CHECKS[1]]]
    assert [r["command"] for r in ran if r.get("elevated")] == [CHECKS[1]] and writes not in {r["command"] for r in ran}
    _p, ran, sent = await _verify(CHECKS, LAPTOP, root=lambda c: {"command": c, "output": "(refused)", "refused": True})
    assert len(sent) == 2 and not any(r["ran"] for r in ran)
    assert ran[0]["why"] == "the runner is not allowed to read this"


def test_only_the_checks_after_an_approval_are_read_as_approved():
    src = inspect.getsource(sr.resolve_run)
    assert src.count("approved_policy=policy") == 2                     # the first read and the re-check
    assert "approved_policy" not in inspect.getsource(sr.checks_confirm_met)        # before approval: unprivileged
    assert "approved_policy" not in inspect.getsource(sr.run_checks_with_their_values)   # periodic re-checks too
