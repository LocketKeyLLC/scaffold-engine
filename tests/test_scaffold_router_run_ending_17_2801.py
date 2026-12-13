"""§17.2801 — the OWUI /execute stream says "All steps completed" only when the
job IS completed.

`_handle_sse_event` dropped awaiting_decision / awaiting_assist /
budget_exhausted / execution_failed, and the tail of `_execute_and_stream`
printed "✅ All steps completed." on every branch — after a decision park, a
hands-on park, the budget gate, a crash, a non-200 status read and an
exception. Driven through the real reader thread and tail: only the HTTP
session is fake (the SSE body and the /exec/status answer).
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from tests._scaffold_router_setup import Pipeline

JOB = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def pipe():
    p = Pipeline()
    p.valves.advanced_commands_enabled = True
    return p


def _sse_lines(frames):
    lines = []
    for i, (ev, data) in enumerate(frames, 1):
        lines += [f"id: e-{i}", f"event: {ev}", f"data: {json.dumps(data)}", ""]
    return lines


def _run(pipe, frames, status_resp):
    post_resp = MagicMock(status_code=200)
    post_resp.iter_lines.return_value = iter(_sse_lines(frames))
    with patch("scaffold_router._HTTP_SESSION.post", return_value=post_resp), \
         patch("scaffold_router._HTTP_SESSION.get", side_effect=status_resp), \
         patch("scaffold_router.time.sleep"):
        return "".join(pipe._execute_and_stream(JOB, 0))


def _status(job_status, **extra):
    def _get(*a, **kw):
        return MagicMock(status_code=200, json=MagicMock(return_value={"job_id": JOB, "job_status": job_status,
                                                                       **extra}))
    return _get


@pytest.mark.parametrize("frame,job_status,must_say", [
    (("awaiting_decision", {"node_key": "T3", "question": "Reboot the host now?",
                            "options": [{"label": "Reboot now"}, {"label": "Wait for the window"}]}),
     "awaiting_decision", ["stopped to ask you a decision", "Reboot the host now?", "Wait for the window"]),
    (("awaiting_assist", {"hands_on_nodes": 5, "total_nodes": 7}), "awaiting_assist",
     ["parked for Assist Mode", "5 of 7 steps", f"/assist start {JOB}"]),
    (("budget_exhausted", {"message": "cost cap reached"}), "failed",
     ["cost budget ran out", "cost cap reached"]),
    (("execution_failed", {"message": "Execution failed: boom"}), "failed", ["Execution failed: boom"]),
])
def test_a_stopped_run_never_claims_completion(pipe, frame, job_status, must_say):
    out = _run(pipe, [("node_start", {"node_key": "T1", "title": "a", "tool": "LLM"}),
                      ("node_done", {"node_key": "T1"}), frame], _status(job_status))
    assert "All steps completed" not in out
    for s in must_say:
        assert s in out, (s, out)


def test_completed_job_still_says_completed(pipe):
    out = _run(pipe, [("pipeline_complete", {"total_nodes": 1})], _status("completed"))
    assert "All steps completed" in out


@pytest.mark.parametrize("status_resp,expect", [
    (lambda *a, **kw: MagicMock(status_code=503, json=MagicMock(return_value={})), "could not be read"),
    (MagicMock(side_effect=ConnectionError("down")), "could not be read"),
    (_status("running"), "still going on the server"),
])
def test_stream_end_without_a_frame_reports_what_the_job_says(pipe, status_resp, expect):
    out = _run(pipe, [("node_start", {"node_key": "T1", "title": "a", "tool": "LLM"})], status_resp)
    assert "All steps completed" not in out
    assert expect in out
