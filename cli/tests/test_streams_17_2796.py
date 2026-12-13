"""§17.2796/§17.2798/§17.2799/§17.2800 — the CLI's streaming commands, driven
through the REAL SDK over an httpx.MockTransport (only the HTTP boundary is
fake), so the SSE parsing, the Last-Event-ID header and the run-end table are
the production code.

- confirm --chain reports every way a run ends (decision, hands-on park,
  budget, failure), read against the job's real status — not 'status=unknown'.
- Ctrl-C on a detached run says the run keeps going and names `jobs cancel`.
- research topic starts a detached run and follows it to research_complete
  (it used to break on `convergence`, which cancelled the run server-side),
  re-attaching after a drop with Last-Event-ID.
- a ScaffoldError on research prints one line and exits 1 — no traceback.
"""
from __future__ import annotations

import json

import httpx
import pytest
from click.testing import CliRunner

from scaffold_cli.main import _run_stream, cli

JOB = "11111111-2222-4333-8444-555555555555"
RUN = "99999999-8888-4777-8666-555555555555"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for v in ("SCAFFOLD_API_URL", "SCAFFOLD_API_KEY", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)


def _sse(frames: list[tuple[str | None, str, dict]]) -> bytes:
    out = []
    for fid, ev, data in frames:
        out.append((f"id: {fid}\n" if fid else "") + f"event: {ev}\ndata: {json.dumps(data)}\n\n")
    return "".join(out).encode()


@pytest.fixture
def http(monkeypatch):
    """Route every SDK request (sync and async) through ``state['handler']``."""
    state: dict = {"seen": [], "handler": None}

    def handler(req: httpx.Request) -> httpx.Response:
        state["seen"].append(req)
        return state["handler"](req)

    real_async, real_sync = httpx.AsyncClient, httpx.Client
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda *a, **kw: real_async(*a, transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(httpx, "Client",
                        lambda *a, **kw: real_sync(*a, transport=httpx.MockTransport(handler), **kw))
    return state


def _chain_handler(terminal: tuple[str, dict], job_status: str):
    def h(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/ideate/confirm":
            return httpx.Response(200, json={"status": "planning"})
        if p == "/dag":
            return httpx.Response(200, json={"node_count": 3})
        if p == "/execute/all":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse([
                ("e-1", "node_start", {"node_key": "T1"}),
                ("e-2", "node_done", {"node_key": "T1", "status": "done"}),
                ("e-3", terminal[0], terminal[1]),
                ("e-4", "node_start", {"node_key": "NEVER"}),
            ]))
        if p == f"/exec/status/{JOB}":
            return httpx.Response(200, json={"job_id": JOB, "job_status": job_status, "nodes": []})
        return httpx.Response(404, json={"detail": f"unexpected {p}"})
    return h


@pytest.mark.parametrize("terminal,job_status,expect,hint,code", [
    (("awaiting_decision", {"node_key": "T2", "question": "Wipe the disk on node B?"}), "awaiting_decision",
     "stopped to ask you a decision", "Wipe the disk on node B?", 0),
    (("awaiting_assist", {"hands_on_nodes": 4, "total_nodes": 6}), "awaiting_assist",
     "parked for Assist Mode", f"scaffold assist start {JOB}", 0),
    (("budget_exhausted", {"message": "cost cap $2.00 reached"}), "failed",
     "cost budget ran out", "cost cap $2.00 reached", 1),
    (("execution_failed", {"message": "boom"}), "failed", "Execution failed", f"scaffold logs {JOB}", 1),
    (("pipeline_complete", {"passed": 3, "total_nodes": 3}), "completed",
     "chain complete", "3/3 steps passed", 0),
])
def test_confirm_chain_reports_every_run_ending(http, terminal, job_status, expect, hint, code):
    http["handler"] = _chain_handler(terminal, job_status)
    res = CliRunner().invoke(cli, ["confirm", JOB, "--chain"])
    assert res.exit_code == code, res.output
    assert expect in res.output
    assert hint in res.output
    assert "status=unknown" not in res.output
    assert "NEVER" not in res.output                     # stopped at the terminal frame
    assert "Traceback" not in res.output


def test_confirm_chain_trusts_the_job_status_over_a_missing_frame(http):
    """The stream ends with no terminal frame; the job says it is still running."""
    def h(req):
        if req.url.path == "/execute/all":
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=_sse([("e-1", "warning", {"reason": "runner_unreachable"})]))
        return _chain_handler(("pipeline_complete", {}), "running")(req)
    http["handler"] = h
    res = CliRunner().invoke(cli, ["confirm", JOB, "--chain"])
    assert res.exit_code == 0, res.output
    assert "still going on the server" in res.output
    assert "chain complete" not in res.output


def test_ctrl_c_on_a_detached_run_says_it_keeps_going(capsys):
    async def _interrupted():
        raise KeyboardInterrupt

    with pytest.raises(SystemExit) as ei:
        _run_stream(_interrupted, label="execute_all",
                    interrupted=lambda: f"stopped following — the run keeps going; `scaffold jobs cancel {JOB}`")
    assert ei.value.code == 130
    out = capsys.readouterr().out
    assert "keeps going" in out and f"scaffold jobs cancel {JOB}" in out
    assert "finalize as cancelled" not in out


class _DropAfter(httpx.AsyncByteStream):
    """An SSE body that sends ``payload`` and then breaks like a dropped TCP stream."""

    def __init__(self, payload: bytes):
        self._payload = payload

    async def __aiter__(self):
        yield self._payload
        raise httpx.ReadError("connection reset")

    async def aclose(self) -> None:
        return None


def test_research_topic_runs_detached_and_follows_past_convergence(http):
    def h(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/research/runs" and req.method == "POST":
            return httpx.Response(200, json={"run_id": RUN, "status": "started"})
        if p == f"/research/runs/{RUN}/stream":
            if req.headers.get("last-event-id") is None:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_DropAfter(_sse([
                    ("r-1", "iteration_started", {"iteration": 1}),
                    ("r-2", "convergence", {"reason": "coverage 88%"}),
                ])))
            assert req.headers["last-event-id"] == "r-2"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse([
                ("r-3", "research_complete", {"topic": "zfs tuning", "summary": "done"}),
            ]))
        return httpx.Response(404, json={"detail": f"unexpected {req.method} {p}"})
    http["handler"] = h
    res = CliRunner().invoke(cli, ["research", "topic", "zfs", "tuning"])
    assert res.exit_code == 0, res.output
    assert "[convergence]" in res.output and "[research_complete]" in res.output
    assert "re-attaching" in res.output
    paths = [(r.method, r.url.path) for r in http["seen"]]
    assert ("POST", "/research") not in paths                 # never the run-is-the-stream endpoint
    assert paths == [("POST", "/research/runs"), ("GET", f"/research/runs/{RUN}/stream"),
                     ("GET", f"/research/runs/{RUN}/stream")]
    assert json.loads(http["seen"][0].content) == {"topic": "zfs tuning", "depth": "medium"}


@pytest.mark.parametrize("args", [["research", "topic", "kubernetes"], ["research", "url", "https://docs.invalid/x"],
                                  ["research", "reply", RUN, "use", "v2"]])
def test_research_error_prints_one_line_and_no_traceback(http, args):
    http["handler"] = lambda req: httpx.Response(401, json={"detail": "bad key"})
    res = CliRunner().invoke(cli, args)
    assert res.exit_code == 1, res.output
    assert "API key rejected (401)" in res.output
    assert "Traceback" not in res.output
    assert res.exception is None or isinstance(res.exception, SystemExit)


def test_jobs_cancel_posts_the_cancel(http):
    http["handler"] = lambda req: httpx.Response(200, json={
        "id": JOB, "cancelled": True, "was_already_cancelled": False,
        "status_before": "running", "status_after": "cancelled"})
    res = CliRunner().invoke(cli, ["jobs", "cancel", JOB])
    assert res.exit_code == 0, res.output
    assert "cancelled 11111111 (was running)" in res.output
    assert [(r.method, r.url.path) for r in http["seen"]] == [("POST", f"/jobs/{JOB}/cancel")]
