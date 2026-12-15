"""§17.2930 / §17.2931 — a fetched page's text extraction has a wall-clock limit that stops it (rag-14).

Measured at the parent commit (dev image): trafilatura took 182 s on a 5 MB page of plain paragraphs and 26 s on
4.4 MB of small tables; a 3,000-hop `$ref` chain (180 KB) took 44 s in the OpenAPI walk; an XML body with 20,000
distinct child tags (170 KB) took 17 s. Each ran on a thread nothing could stop. Extraction now runs in a long-lived
child (`app/utils/page_extract.py`) that is killed at `research_page_extract_timeout`, and the two walks are linear.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from unittest.mock import AsyncMock, patch

import pytest

from app.modules import research_agent as ra
from app.utils import openapi_embedded as oe
from app.utils import page_extract as pe
from app.utils import page_text

_PAGE = ("<html><head><title>Widget order API</title>"
         '<meta property="article:published_time" content="2026-11-02"></head><body><article>'
         + "".join(f"<p>Paragraph {i}: an order is placed with a limit price and a time in force. </p>"
                   for i in range(20))
         + "</article></body></html>")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                          # a zombie still answers kill(0); read its state
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ", 1)[1][:1] != "Z"
    except OSError:
        return False


async def test_the_real_child_reads_a_page_its_title_and_its_text():
    text, date = await pe.run_extract("page", _PAGE, timeout=60)
    assert "time in force" in text and date.startswith("2026-11-02")
    assert await pe.run_extract("title", _PAGE, timeout=60) == "Widget order API"
    assert "Paragraph 19" in await pe.run_extract("text", _PAGE, timeout=60)
    doc = json.dumps({"filings": {"recent": {"form": ["10-K", "10-Q"]}}})
    text, _ = await pe.run_extract("page", doc, timeout=60)
    assert text.startswith("JSON document") and "filings.recent.form: list of str" in text
    # the same child answers again: it is kept, not respawned per page
    assert len(pe._get_pool().idle) >= 1


async def test_research_agent_extracts_through_the_child():
    text, date = await ra._extract_page(_PAGE)
    assert "limit price" in text and date
    assert (await ra._url_mode_text(_PAGE)).startswith(text[:40])


async def test_a_real_slow_page_is_stopped_at_the_deadline_and_the_pool_recovers():
    """A real trafilatura parse that runs for many seconds (1.5 MB of plain paragraphs) is killed at a 2 s deadline,
    after the child is warm, and the next page is read by a fresh child."""
    await pe.run_extract("text", _PAGE, timeout=60)                    # warm: the import is not what times out
    slow = "<html><body>" + "<p>hello world text here</p>" * 55000 + "</body></html>"
    pids_before = {p.pid for p in pe._get_pool().idle}
    t0 = time.monotonic()
    with pytest.raises(pe.PageExtractTimeout, match="exceeded 2s"):
        await pe.run_extract("page", slow, timeout=2)
    assert time.monotonic() - t0 < 6
    assert pids_before and not any(_alive(pid) for pid in pids_before - {p.pid for p in pe._get_pool().idle})
    text, _ = await pe.run_extract("page", _PAGE, timeout=60)
    assert "time in force" in text


async def test_a_hung_child_is_killed_and_leaves_no_thread(monkeypatch, tmp_path):
    hang = tmp_path / "hang.py"
    hang.write_text("import sys, time\nsys.stdin.buffer.read(8)\ntime.sleep(600)\n")
    monkeypatch.setattr(pe, "_WORKER", str(hang))
    monkeypatch.setattr(pe, "_pool", None)
    pids: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        proc = await real_exec(*args, **kw)
        pids.append(proc.pid)
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    threads_before = threading.active_count()
    for _ in range(2):
        with pytest.raises(pe.PageExtractTimeout):
            await pe.run_extract("page", "<p>x</p>", timeout=1)
    assert len(pids) == 2                                              # a killed child is never reused
    assert not any(_alive(pid) for pid in pids)
    assert threading.active_count() <= threads_before
    assert pe._get_pool().idle == []


async def test_a_cancelled_caller_kills_its_child(monkeypatch, tmp_path):
    hang = tmp_path / "hang.py"
    hang.write_text("import sys, time\nsys.stdin.buffer.read(8)\ntime.sleep(600)\n")
    monkeypatch.setattr(pe, "_WORKER", str(hang))
    monkeypatch.setattr(pe, "_pool", None)
    pids: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        proc = await real_exec(*args, **kw)
        pids.append(proc.pid)
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    task = asyncio.create_task(pe.run_extract("page", "<p>x</p>", timeout=60))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pids and not any(_alive(pid) for pid in pids)


async def test_a_child_that_dies_is_a_failure_not_a_hang(monkeypatch, tmp_path):
    die = tmp_path / "die.py"
    die.write_text("import sys\nsys.exit(3)\n")
    monkeypatch.setattr(pe, "_WORKER", str(die))
    monkeypatch.setattr(pe, "_pool", None)
    with pytest.raises(pe.PageExtractFailed, match="died"):
        await pe.run_extract("page", "<p>x</p>", timeout=10)


async def test_a_timed_out_page_is_a_counted_skip(caplog):
    """`_fetch_and_extract` counts a timed-out page as `extract_timeout` (progress and the batch summary) and logs it;
    the other pages are read."""
    async def fake_fetch(url, *a, failure=None, **k):
        return "<html>" + url + "</html>"

    async def fake_extract(html):
        if "slow" in html:
            raise pe.PageExtractTimeout("page text extraction exceeded 30s (5000000 chars)")
        return "y" * 200, ""

    progress: dict = {}
    with patch.object(ra, "_fetch_url_bounded", side_effect=fake_fetch), \
         patch.object(ra, "fetch_github_page", AsyncMock(return_value=None)), \
         patch.object(ra, "_extract_page", side_effect=fake_extract), \
         caplog.at_level("WARNING", logger=ra.logger.name):
        out = await ra._fetch_and_extract([{"url": "https://a.test/ok"}, {"url": "https://a.test/slow"},
                                           {"url": "https://a.test/ok2"}], progress=progress)
    assert [p["url"] for p in out] == ["https://a.test/ok", "https://a.test/ok2"]
    assert progress["failed_reasons"] == {"extract_timeout": 1} and progress["ok"] == 2
    assert any("page_extract_timeout: url=https://a.test/slow" in r.getMessage() for r in caplog.records)


# --------------------------------------------------------------- §17.2931 the walks are linear

def test_a_long_ref_chain_is_cut_at_the_hop_cap():
    """3,000 aliased `$ref`s used by 80 parameters on 5 paths: 44 s before the hop cap."""
    n = 3000
    schemas = {f"S{i}": {"$ref": f"#/components/schemas/S{i + 1}"} for i in range(n)}
    schemas[f"S{n}"] = {"type": "string"}
    params = [{"name": f"p{i}", "in": "query", "schema": {"$ref": "#/components/schemas/S0"}} for i in range(80)]
    doc = {"openapi": "3.0.0", "paths": {f"/p{j}": {"get": {"parameters": params}} for j in range(5)},
           "components": {"schemas": schemas}}
    page = '<script type="application/json">' + json.dumps(doc) + "</script>"
    t0 = time.monotonic()
    text = oe.embedded_openapi_text(page)
    assert time.monotonic() - t0 < 5
    assert "GET /p0" in text and "`p0` in query" in text
    # a short chain still resolves; a chain past the cap resolves to nothing
    short = {"components": {"schemas": {"A": {"$ref": "#/components/schemas/B"}, "B": {"type": "integer"}}}}
    assert oe._ref(short, {"$ref": "#/components/schemas/A"}) == {"type": "integer"}
    assert oe._ref(doc, {"$ref": "#/components/schemas/S0"}) == {}
    # the node itself is the first hop: `{"$ref": S_k}` takes n - k + 1 hops to reach the string
    assert oe._ref(doc, {"$ref": f"#/components/schemas/S{n - oe._MAX_REF_HOPS + 1}"}) == {"type": "string"}
    assert oe._ref(doc, {"$ref": f"#/components/schemas/S{n - oe._MAX_REF_HOPS}"}) == {}


def test_an_xml_body_with_many_distinct_tags_is_outlined_in_linear_time():
    """20,000 distinct child tags: 17 s with a `list.count` per tag. Repeated tags are still marked."""
    body = "<r>" + "".join(f"<a{i}>v</a{i}>" for i in range(20000)) + "<b>1</b><b>2</b></r>"
    t0 = time.monotonic()
    text = page_text._xml_text(body)
    assert time.monotonic() - t0 < 2
    assert text is not None and text.startswith("XML document `r` (b ×2)")
    assert "r.a0: e.g. 'v'" in text and len(text.splitlines()) <= 402


def test_json_nested_past_the_recursion_limit_is_not_an_exception():
    assert page_text._non_html_text("[" * 200000 + "]" * 200000) is None
