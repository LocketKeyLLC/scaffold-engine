"""§17.2797 — the SDK keeps SSE event ids, sends Last-Event-ID, and the async
client has the same method signatures as the sync one.

Before: ``_sse.py`` dropped ``id:`` (every run-broker frame carries one since
§17.2134), so a consumer whose stream dropped could only re-attach from the
start; ``AsyncClient.skip`` lacked the §17.2065 ``reason``.
"""
from __future__ import annotations

import inspect
import json

import httpx

from scaffold_client import AsyncClient, Client
from scaffold_client._sse import parse_sse_lines

_BASE = "http://orchestrator.test"


async def _lines(text: str):
    for line in text.split("\n"):
        yield line


async def _parse(text: str) -> list[dict]:
    return [e async for e in parse_sse_lines(_lines(text))]


async def test_event_ids_persist_and_ride_on_each_event():
    text = (
        "id: 7f-1\nevent: node_start\ndata: {\"node_key\": \"T1\"}\n\n"
        "event: node_token\ndata: {\"delta\": \"x\"}\n\n"          # no id: keeps the last one (spec)
        "id: 7f-3\nretry: 1500\nevent: node_done\ndata: {}\n\n"
        "id: bad\0id\nevent: pipeline_complete\ndata: {}\n\n"     # NUL id is ignored
        "retry: soon\nevent: tail\ndata: {}\n\n"                   # non-digit retry is ignored
    )
    events = await _parse(text)
    assert [e["event"] for e in events] == [
        "node_start", "node_token", "node_done", "pipeline_complete", "tail"]
    assert [e.get("id") for e in events] == ["7f-1", "7f-1", "7f-3", "7f-3", "7f-3"]
    assert events[2]["retry"] == 1500
    assert "retry" not in events[3] and "retry" not in events[4]


async def test_stream_without_ids_keeps_the_two_key_shape():
    events = await _parse("event: a\ndata: {}\n\nevent: b\ndata: 1\n\n")
    assert events == [{"event": "a", "data": {}}, {"event": "b", "data": 1}]


def _aclient(handler) -> AsyncClient:
    c = AsyncClient(_BASE)
    c._http = httpx.AsyncClient(base_url=_BASE, transport=httpx.MockTransport(handler),
                                headers=c._http.headers, follow_redirects=False)
    return c


async def test_last_event_id_header_is_sent_and_resumes_after_it():
    seen: list[tuple[str, str | None]] = []
    frames = [("ab-1", "node_start"), ("ab-2", "node_done"), ("ab-3", "pipeline_complete")]

    def handler(req: httpx.Request) -> httpx.Response:
        last = req.headers.get("last-event-id")
        seen.append((req.url.path, last))
        after = int(last.split("-")[1]) if last else 0
        body = "".join(f"id: {fid}\nevent: {ev}\ndata: {{}}\n\n"
                       for fid, ev in frames if int(fid.split("-")[1]) > after)
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    c = _aclient(handler)
    try:
        first = []
        async for e in c.aiter_execute_all("job-1"):
            first.append(e)
            break                                  # the tail drops after one event
        resumed = [e async for e in c.aiter_execute_all("job-1", last_event_id=first[-1]["id"])]
        run_tail = [e async for e in c.aiter_research_run("run-1", last_event_id="ab-2")]
        resume_job = [e async for e in c.aiter_resume_job("job-1", last_event_id="ab-1")]
    finally:
        await c.aclose()
    assert first[0]["id"] == "ab-1"
    assert [e["event"] for e in resumed] == ["node_done", "pipeline_complete"]
    assert [e["event"] for e in run_tail] == ["pipeline_complete"]
    assert [e["event"] for e in resume_job] == ["node_done", "pipeline_complete"]
    assert seen == [("/execute/all", None), ("/execute/all", "ab-1"),
                    ("/research/runs/run-1/stream", "ab-2"), ("/jobs/job-1/resume", "ab-1")]


async def test_async_skip_sends_reason_and_cancel_job_posts_cancel():
    bodies: list[tuple[str, dict | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append((req.url.path, json.loads(req.content) if req.content else None))
        return httpx.Response(200, json={"ok": True})

    c = _aclient(handler)
    try:
        await c.skip("job-1", "T2", reason="not needed on this host")
        await c.skip("job-1", "T3")
        await c.cancel_job("job-1")
        await c.start_research_run("zfs tuning", depth="shallow")
    finally:
        await c.aclose()
    assert bodies == [
        ("/skip", {"job_id": "job-1", "node_key": "T2", "reason": "not needed on this host"}),
        ("/skip", {"job_id": "job-1", "node_key": "T3"}),
        ("/jobs/job-1/cancel", None),
        ("/research/runs", {"topic": "zfs tuning", "depth": "shallow"}),
    ]


def test_async_client_methods_match_the_sync_signatures():
    """Every public method the sync Client and AsyncClient share takes the same
    parameters (a drift like skip() without ``reason`` fails here)."""
    shared = {n for n in dir(Client) if not n.startswith("_") and callable(getattr(Client, n))} & {
        n for n in dir(AsyncClient) if not n.startswith("_") and callable(getattr(AsyncClient, n))}
    assert {"skip", "execute", "ideate", "confirm"} <= shared
    drift = {}
    for name in sorted(shared - {"close", "aclose"}):
        sp = list(inspect.signature(getattr(Client, name)).parameters)
        ap = list(inspect.signature(getattr(AsyncClient, name)).parameters)
        if sp != ap:
            drift[name] = (sp, ap)
    assert not drift, drift
