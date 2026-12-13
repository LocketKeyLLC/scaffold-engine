"""§17.2799 — every way a run stream ends is known to every client.

The executor ends a run by yielding one frame and returning. The CLI knew two
of those endings (it printed ``status=unknown`` for a run parked on a
decision) and the OWUI pipeline none (it printed "All steps completed" after
any of them). ``sdk/scaffold_client/run_outcome.py`` is the one table; this
gate reads the executor's own source, so a new terminal frame fails here until
the table — and through it the CLI and the OWUI pipeline — handles it.
"""
from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXECUTOR = ROOT / "app" / "modules" / "execution_agent.py"
SDK_TABLE = ROOT / "sdk" / "scaffold_client" / "run_outcome.py"
VENDOR_TABLE = ROOT / "pipelines" / "_vendor" / "_run_outcome.py"
SPA_THEATER = ROOT / "app" / "ui" / "static" / "views" / "theater.js"
CLI_MAIN = ROOT / "cli" / "scaffold_cli" / "main.py"

# Frames after which a stream ends but the RUN does not (it waits or is resumed
# by the engine itself): not an outcome — the client reads the job's status.
_NOT_AN_OUTCOME = {"warning", "progress"}


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"_ro_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _terminal_frames_in_executor() -> set[str]:
    """Literal ``yield _sse("<name>", …)`` statements directly followed by ``return``."""
    tree = ast.parse(EXECUTOR.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody", "handlers"):
            stmts = getattr(node, field, None)
            if not isinstance(stmts, list):
                continue
            for a, b in zip(stmts, stmts[1:], strict=False):
                if not (isinstance(a, ast.Expr) and isinstance(a.value, ast.Yield)
                        and isinstance(b, ast.Return)):
                    continue
                call = a.value.value
                if (isinstance(call, ast.Call) and getattr(call.func, "id", "") == "_sse" and call.args
                        and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)):
                    names.add(call.args[0].value)
    return names


def test_the_scan_finds_the_known_endings():
    found = _terminal_frames_in_executor()
    # the scan must see the endings this arc was about, or it is blind
    assert {"awaiting_decision", "awaiting_assist", "budget_exhausted", "pipeline_complete", "error"} <= found


def test_every_executor_ending_is_in_the_table():
    table = _load(SDK_TABLE)
    missing = _terminal_frames_in_executor() - set(table.RUN_TERMINAL_EVENTS) - _NOT_AN_OUTCOME
    assert not missing, f"run-ending frames with no run_outcome entry: {sorted(missing)}"


def test_every_table_entry_has_a_description():
    table = _load(SDK_TABLE)
    for ev in table.RUN_TERMINAL_EVENTS:
        out = table.describe_run_end(ev, {}, job_id="j1")
        assert out["event"] == ev and out["headline"] and out["cli_hint"] and out["chat_hint"], ev


def test_the_job_status_wins_over_the_frame():
    table = _load(SDK_TABLE)
    # a completion is earned from the job, not from the absence of a frame
    assert table.describe_run_end(None, None, job_id="j1", job_status=None)["state"] == "unknown"
    assert table.describe_run_end(None, None, job_id="j1", job_status="running")["state"] == "running"
    assert table.describe_run_end("awaiting_decision", {}, job_status="completed")["completed"] is True
    assert table.describe_run_end("pipeline_complete", {}, job_status="awaiting_decision")["state"] == "waiting"
    budget = table.describe_run_end("budget_exhausted", {"message": "cap"}, job_status="failed")
    assert budget["event"] == "budget_exhausted" and budget["detail"] == "cap"
    assert table.describe_run_end("error", {}, job_status="cancelled")["state"] == "cancelled"


def test_the_pipelines_copy_is_byte_equal():
    assert VENDOR_TABLE.read_bytes() == SDK_TABLE.read_bytes(), "run `make sync-run-outcome`"


def test_spa_terminal_set_is_within_the_table():
    m = re.search(r"const TERMINAL = new Set\(\[([^\]]*)\]\)", SPA_THEATER.read_text(encoding="utf-8"))
    assert m, "theater.js TERMINAL not found"
    spa = set(re.findall(r'"([a-z_]+)"', m.group(1)))
    assert spa <= set(_load(SDK_TABLE).RUN_TERMINAL_EVENTS)


def test_owui_handler_renders_every_ending():
    """§17.2801 — the OWUI execute handler names every ending (``done`` is the
    legacy completion alias the tail treats like pipeline_complete)."""
    router = ROOT / "pipelines" / "scaffold_router.py"
    tree = ast.parse(router.read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_handle_sse_event")
    named = {c.value for c in ast.walk(fn) if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    missing = set(_load(SDK_TABLE).RUN_TERMINAL_EVENTS) - {"done"} - named
    assert not missing, f"scaffold_router._handle_sse_event drops: {sorted(missing)}"


def test_cli_chain_breaks_on_the_table_not_a_literal_list():
    src = CLI_MAIN.read_text(encoding="utf-8")
    assert "if name in RUN_TERMINAL_EVENTS:" in src
    assert 'if name in ("pipeline_complete", "done"):' not in src
