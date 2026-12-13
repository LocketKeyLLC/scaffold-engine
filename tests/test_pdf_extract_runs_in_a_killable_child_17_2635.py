"""§17.2635 — PDF extraction runs in a child process that is killed on timeout (rag-3).

A timed-out pypdf/pdfplumber parse used to keep a thread of the shared default executor (Milvus search fan-out,
reranker, getaddrinfo) busy until the library returned. The real extractors now run in
`app/utils/pdf_extract_worker.py` as a child; at the deadline the child is killed and no thread is left behind."""
from __future__ import annotations

import asyncio
import os
import threading

import pytest

from app.config import settings
from app.modules import research_extractors as rx
from tests.test_research_pdf_mode import _make_test_pdf


async def test_the_real_extractors_read_a_pdf_in_a_child():
    pdf = _make_test_pdf("Milvus is a vector database.")
    text, pages = await rx._bounded_extract(rx._extract_pypdf, pdf)
    assert pages == 1 and "vector database" in text
    text2, pages2 = await rx._bounded_extract(rx._extract_pdfplumber, pdf)
    assert pages2 == 1 and "Milvus" in text2


async def test_a_hung_parse_is_killed_at_the_deadline_and_leaves_no_thread(monkeypatch, tmp_path):
    hang = tmp_path / "hang.py"
    hang.write_text("import sys, time\nsys.stdin.buffer.read()\ntime.sleep(600)\n")
    monkeypatch.setattr(rx, "_PDF_WORKER", str(hang))
    monkeypatch.setattr(settings, "research_pdf_extract_timeout", 1)
    pids: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        proc = await real_exec(*args, **kw)
        pids.append(proc.pid)
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    threads_before = threading.active_count()
    for _ in range(2):
        with pytest.raises(RuntimeError, match="exceeded"):
            await rx._bounded_extract(rx._extract_pypdf, b"%PDF-1.4 x")
    assert len(pids) == 2
    for pid in pids:                       # killed and reaped
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert threading.active_count() <= threads_before


async def test_a_failing_child_is_a_runtime_error(monkeypatch, tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import sys\nsys.stderr.write('boom: not a pdf\\n')\nsys.exit(3)\n")
    monkeypatch.setattr(rx, "_PDF_WORKER", str(bad))
    with pytest.raises(RuntimeError, match="exit 3"):
        await rx._bounded_extract(rx._extract_pdfplumber, b"junk")
