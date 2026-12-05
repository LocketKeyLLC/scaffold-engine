"""§17.2130 — run_broker is the ONLY way a job's ``execute_all_nodes`` runs.

Six call sites drove the generator themselves: ``POST /jobs/{id}/resume`` and
``/jobs/{id}/advance`` (execute=true) streamed it as the response body, and the
crash-resume drain, the advance chain, the decomposition children, the MCP
``run_job`` tool and the assist all-remaining SSE handoff drained it inline.
Each of those runs was invisible to the broker: closing the tab cancelled it
(the §17.1007 hostage bug), ``POST /jobs/{id}/cancel`` could not stop it,
``shutdown_all`` never saw it, a reattach got 409 with no frames, and a second
start ran the DAG twice beside it.

The ratchet: no module outside ``app/modules/run_broker.py`` may name
``execute_all_nodes`` — not a call, not a reference passed as a value, not an
import. ``run_broker.start_job`` / ``run_job`` are the entries. Tests are
exempt (they drive the generator directly on purpose).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCANNED_DIRS = ("app", "scripts", "pipelines", "cli", "sdk")
ALLOWED = {"app/modules/run_broker.py"}
NAME = "execute_all_nodes"


def references(source: str) -> list[int]:
    """Line numbers where ``source`` names ``execute_all_nodes``: a call, a
    bare reference (``start(j, execute_all_nodes)``, ``partial(...)``), an
    attribute (``ea.execute_all_nodes``) or an import. Its own ``def`` is not
    a reference."""
    out: list[int] = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.Name) and n.id == NAME:
            out.append(n.lineno)
        elif isinstance(n, ast.Attribute) and n.attr == NAME:
            out.append(n.lineno)
        elif isinstance(n, (ast.Import, ast.ImportFrom)) and any(a.name.split(".")[-1] == NAME for a in n.names):
            out.append(n.lineno)
    return sorted(out)


def violations(files: dict[str, str]) -> dict[str, list[int]]:
    return {path: refs for path, src in sorted(files.items())
            if path not in ALLOWED and (refs := references(src))}


def _engine_files() -> dict[str, str]:
    files: dict[str, str] = {}
    for d in SCANNED_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for f in base.rglob("*.py"):
            files[f.relative_to(ROOT).as_posix()] = f.read_text(encoding="utf-8")
    return files


def test_no_module_outside_the_broker_runs_execute_all_nodes():
    files = _engine_files()
    assert len(files) > 200, f"the scan found only {len(files)} files — the gate has gone blind"
    assert "app/modules/execution_agent.py" in files and "app/modules/run_broker.py" in files
    bad = violations(files)
    assert not bad, (
        "execute_all_nodes is named outside run_broker — start the run with "
        f"run_broker.start_job / run_broker.run_job instead: {bad}")


def test_the_broker_itself_is_the_one_reference():
    """The allow-list is not a blind spot: the broker really holds the call."""
    assert references((ROOT / "app/modules/run_broker.py").read_text(encoding="utf-8")), \
        "run_broker no longer calls execute_all_nodes — the ratchet's allow-list is stale"


@pytest.mark.parametrize("snippet", [
    "async def f(j):\n    async for _ in execute_all_nodes(j):\n        pass\n",
    "from app.modules.execution_agent import execute_all_nodes\n",
    "def f(j):\n    return StreamingResponse(execute_all_nodes(j))\n",
    "def f(j):\n    run_broker.start(j, lambda: ea.execute_all_nodes(j))\n",
    "import functools\ndef f(j):\n    return functools.partial(execute_all_nodes, j)\n",
])
def test_the_gate_bites_on_every_shape(snippet):
    files = {
        "app/routers/jobs.py": snippet,
        "app/modules/run_broker.py": "def start_job(j):\n    return start(j, lambda: ea.execute_all_nodes(j))\n",
        "app/modules/other.py": "def g():\n    return run_broker.start_job('j')\n",
    }
    assert list(violations(files)) == ["app/routers/jobs.py"]


def test_a_definition_and_a_mention_in_text_are_not_references():
    files = {
        "app/modules/execution_agent.py": "async def execute_all_nodes(job_id):\n    yield 'x'\n",
        "app/modules/a.py": "# execute_all_nodes(job_id) used to run here\nX = 'execute_all_nodes(j)'\n",
    }
    assert violations(files) == {}


# ── the behaviour the ratchet protects ───────────────────────────────────

@pytest.mark.asyncio
async def test_a_crash_resumed_run_is_visible_to_cancel_and_attach(monkeypatch):
    """The crash-resume drain used to iterate the generator itself: no broker
    entry, so /jobs/{id}/cancel returned without stopping it and a tab could
    not attach. Now it is a broker run like any other."""
    import asyncio

    from app.modules import execution_resume, run_broker

    produced: list[int] = []

    async def fake_execute_all_nodes(job_id, model_overrides=None):
        for i in range(500):
            await asyncio.sleep(0.01)
            produced.append(i)
            yield f"event: node_done\ndata: {{\"n\": {i}}}\n\n"

    monkeypatch.setattr("app.modules.execution_agent.execute_all_nodes", fake_execute_all_nodes)
    run_broker._runs.pop("job-resumed", None)
    drain = asyncio.create_task(execution_resume._drain_execution("job-resumed"))
    try:
        await asyncio.sleep(0.05)
        assert run_broker.is_running("job-resumed"), "the resumed run is not a broker run"
        assert await run_broker.cancel("job-resumed") is True
        await asyncio.wait_for(drain, timeout=2)       # the drain ends with its run
        seen = len(produced)
        await asyncio.sleep(0.05)
        assert len(produced) == seen, "cancel did not stop the resumed run"
    finally:
        drain.cancel()
        run_broker._runs.pop("job-resumed", None)
