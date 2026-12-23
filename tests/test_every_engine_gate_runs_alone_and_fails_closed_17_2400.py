"""§17.2400–§17.2404 — the static gates of `engine_findings`:

- each gate runs on its own (the gate registry's runner): one gate's exception no longer skips the other ~45, and a
  crashed gate refuses the draft by name -- it never reads as clean (§17.1873: a RecursionError sent two attempts to
  the sandbox unchecked);
- the pure battery runs off the event loop, and the tool tree is built there from one cached engine copy;
- a file a draft names is written only inside the temporary tree (`# app/../../x.py` escaped it);
- a tool that times out is killed and reaped;
- an inherited line's owner is looked up once.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock
from tests.conftest import mock_session

import pytest

from app.modules import assist_gates
from app.modules import engine_contracts as ec
from app.modules import engine_source as es
from app.sandbox.engine_tests import files_of

DRAFT = '''```python
# app/modules/paper_probe.py
from app.clients.searxng import search


def probe(q):
    return search(q)
```
'''


def _db() -> AsyncMock:
    db = mock_session()
    nodes = MagicMock()
    nodes.mappings.return_value.all.return_value = [
        {"node_key": "T1", "title": "Write the probe", "description": "", "prompt_template": "", "output_text": "",
         "tool": "CodeGen"}]
    cols = MagicMock()
    cols.all.return_value = [("jobs", "id")]
    db.execute = AsyncMock(side_effect=[nodes, cols])
    return db


async def test_a_crashing_gate_is_named_and_the_others_still_run(monkeypatch):
    assist_gates.reset_for_tests()

    def stdlib_attrs(_files):
        raise RecursionError("maximum recursion depth exceeded")
    monkeypatch.setattr(ec, "stdlib_attrs", stdlib_attrs)
    found = await es.engine_findings(_db(), "job-1", "T1", DRAFT)
    assert any("app.clients" in f for f in found), found                      # another gate still refused
    crashed = [f for f in found if "check `stdlib_attrs` crashed" in f]
    assert len(crashed) == 1 and "RecursionError" in crashed[0], found        # fails closed, by name
    assert assist_gates.gate_health()["crashed"]["engine.stdlib_attrs"]["count"] == 1
    assert es.unresolved_reason(found)                                        # the attempt is refused with it


async def test_a_clean_draft_with_a_crashing_gate_is_still_refused(monkeypatch):
    def wrong_fakes(*_a, **_k):
        raise IndexError("odd tree")
    monkeypatch.setattr(ec, "wrong_fakes", wrong_fakes)
    clean = "```python\n# app/modules/paper_probe.py\ndef probe(q):\n    return q\n```\n"
    found = await es.engine_findings(_db(), "job-1", "T1", clean)
    assert [f for f in found if "crashed" in f] == found and len(found) == 1, found


async def test_the_gate_battery_runs_off_the_event_loop(monkeypatch):
    def slow(_files):
        time.sleep(0.4)
        return []
    monkeypatch.setattr(ec, "stdlib_attrs", slow)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1
    t = asyncio.create_task(ticker())
    before = ticks
    await es.engine_findings(_db(), "job-1", "T1", DRAFT)
    t.cancel()
    assert ticks - before >= 10, ticks                                        # the loop kept serving meanwhile


def test_a_draft_path_never_leaves_the_tree(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    assert es.contained(root, "app/../../escape.py") is None
    assert es.contained(root, "/etc/x.py") is None and es.contained(root, "app//x.py") is None
    assert es.contained(root, "app/modules/x.py") == (root / "app/modules/x.py").resolve()
    wrote = es._write_tree(root, {"app/../../escape.py": "x = 1\n", "app/modules/ok.py": "y = 2\n"})
    assert wrote == {"app/modules/ok.py": "y = 2\n"}
    assert not (tmp_path / "escape.py").exists() and (root / "app/modules/ok.py").read_text() == "y = 2\n"
    out = "```python\n# app/../../../code/.cache/x.py\nx = 1\n```\n```python\n# app/modules/fine.py\ny = 1\n```\n"
    assert list(files_of({"node_key": "T1", "tool": "CodeGen", "output_text": out})) == ["app/modules/fine.py"]


def test_the_engine_copy_is_made_once_and_a_job_file_never_writes_through_it(tmp_path):
    engine_app = es.ENGINE_PKG
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    es._audit_tree(engine_app, a, {"app/modules/engine_source.py": "x = 1\n"})
    cached = es._engine_tree(engine_app)
    es._audit_tree(engine_app, b, {"app/modules/paper_new.py": "y = 1\n"})
    assert es._engine_tree(engine_app) == cached                              # one copy per engine version
    assert (a / "app/modules/engine_source.py").read_text() == "x = 1\n"
    assert (cached / "app/modules/engine_source.py").read_text() == (engine_app / "modules/engine_source.py").read_text()
    assert (b / "app/modules/engine_source.py").read_text() == (engine_app / "modules/engine_source.py").read_text()


async def test_a_tool_that_times_out_is_killed_and_reaped(monkeypatch, tmp_path):
    made = []
    real = asyncio.create_subprocess_exec

    async def spy(*a, **k):
        p = await real(*a, **k)
        made.append(p)
        return p
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    with pytest.raises(TimeoutError):
        await es._run_tool(["sleep", "30"], str(tmp_path), 0.2)
    assert made and made[0].returncode is not None                           # reaped, not a zombie


async def test_an_inherited_lines_owner_is_looked_up_once(monkeypatch):
    found = ["`app/modules/m.py:3` reads `a`", "`app/modules/m.py:3` reads `b`"]
    cand = {"code": "x\ny\nbad()\n", "holder": "", "items": [(0, 3, "bad()", "reads `a`"), (1, 3, "bad()", "reads `b`")]}
    monkeypatch.setattr(es, "inherited_candidates", lambda *a, **k: {"app/modules/m.py": cand})
    monkeypatch.setattr(es, "engine_findings", AsyncMock(return_value=found))
    monkeypatch.setattr(es, "inherited_of", lambda *a, **k: {0, 1})
    owner = AsyncMock(return_value={"job": "abcd1234", "owner_step": "T9", "changed_by": []})
    monkeypatch.setattr(es, "line_owner", owner)
    mine, theirs = await es.split_inherited(AsyncMock(), "job-1", "T1", "", found, [], {})
    assert mine == [] and len(theirs) == 2 and owner.await_count == 1


def test_the_owner_query_reads_only_code_steps():
    import inspect
    src = inspect.getsource(es.line_owner)
    assert "(tool IS NULL OR lower(tool) = 'codegen')" in src                # as `writes_code` reads a row
