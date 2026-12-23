"""Sprint X.6 — per-job synthesis opt-in column.

Verifies:
  - `_resolve_synthesis_enabled` returns the per-job override when non-null,
    falling through to settings.compile_synthesis_enabled when NULL.
  - `_maybe_synthesize` honors the resolution: True forces on, False forces
    off, regardless of the global setting.
  - DB-error path fails open to the global setting (matches the synthesis
    fail-open contract).
  - `execution_status` (/exec/status) surfaces `synthesis_override` distinct
    from the existing `synthesized` (was-actually-synthesized) flag.

The migration + endpoint integration is covered live (migration 029 was
applied + the endpoint is exercised end-to-end via the SDK schemas).
This file isolates the resolution logic + status surface — the high-value
correctness checks.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from tests.conftest import mock_session

import pytest

from app.config import settings
from app.modules import execution_compile


@pytest.fixture(autouse=True)
def _pin_grounding_gate(monkeypatch):
    """§17.943 — pin the grounding gate OFF for this whole module.

    This file is about the per-job synthesis OVERRIDE, not about grounding.
    But `_maybe_synthesize` runs `_maybe_grounding_gate` on whatever it
    synthesizes, and `grounding_gate_enabled` defaults **True** — so the
    override tests were calling `score_faithfulness`, which makes a LIVE
    inference call. When the model happened to return a low score the gate
    prepended its "⚠️ Grounding check" banner and the exact-equality assertion
    below blew up.

    That is the whole flake: `test_override_true_runs_synthesis_when_global_off`
    failed roughly one run in five, passed in isolation and in cloud CI (no
    live services), and was proven non-deterministic by running the SAME commit
    twice — 1 failed / 0 failed. It was never a bug in the code under test; it
    was a unit test reaching live inference for a behaviour it does not test.

    `tests/test_execution_compile_grounding.py` already pins this flag on both
    sides — that is the file that IS about grounding, and it is the pattern
    this one was missing.
    """
    monkeypatch.setattr(settings, "grounding_gate_enabled", False)


def _db_with_override(value):
    """Build an AsyncMock db whose first execute() returns a row with
    `compile_synthesis_override = value`.

    Subsequent execute() calls (e.g. by _synthesize_compiled_output) are
    not stubbed — tests that exercise those paths patch _synthesize_*
    directly so the call never reaches further DB use.
    """
    db = mock_session()
    row_result = MagicMock()
    row_result.scalar.return_value = value
    db.execute = AsyncMock(return_value=row_result)
    return db


@pytest.mark.smoke
class TestResolveSynthesisEnabled:
    """Per-job override resolution: True / False / NULL semantics."""

    async def test_override_true_forces_on_even_when_global_off(self):
        """jobs.compile_synthesis_override = TRUE → synthesis runs even
        when settings.compile_synthesis_enabled = False (global off)."""
        db = _db_with_override(True)
        with patch.object(settings, "compile_synthesis_enabled", False):
            result = await execution_compile._resolve_synthesis_enabled("jid", db)
        assert result is True

    async def test_override_false_forces_off_even_when_global_on(self):
        """jobs.compile_synthesis_override = FALSE → synthesis is skipped
        even when the global flag is True."""
        db = _db_with_override(False)
        with patch.object(settings, "compile_synthesis_enabled", True):
            result = await execution_compile._resolve_synthesis_enabled("jid", db)
        assert result is False

    async def test_null_inherits_global_on(self):
        """jobs.compile_synthesis_override IS NULL → fall through to global."""
        db = _db_with_override(None)
        with patch.object(settings, "compile_synthesis_enabled", True):
            result = await execution_compile._resolve_synthesis_enabled("jid", db)
        assert result is True

    async def test_null_inherits_global_off(self):
        db = _db_with_override(None)
        with patch.object(settings, "compile_synthesis_enabled", False):
            result = await execution_compile._resolve_synthesis_enabled("jid", db)
        assert result is False

    async def test_db_error_falls_open_to_global(self):
        """If the SELECT fails (transient connection drop, missing row),
        we fail open to the global setting — same fail-open pattern that
        already governs synthesis itself. Operators shouldn't lose
        synthesis output because of a flaky read on the override column."""
        db = mock_session()
        db.execute = AsyncMock(side_effect=RuntimeError("connection refused"))
        with patch.object(settings, "compile_synthesis_enabled", True):
            result = await execution_compile._resolve_synthesis_enabled("jid", db)
        assert result is True

        db2 = AsyncMock()
        db2.execute = AsyncMock(side_effect=RuntimeError("connection refused"))
        with patch.object(settings, "compile_synthesis_enabled", False):
            result2 = await execution_compile._resolve_synthesis_enabled("jid", db2)
        assert result2 is False


@pytest.mark.smoke
class TestMaybeSynthesizeHonorsOverride:
    """End-to-end: _maybe_synthesize must consult the override before
    running the LLM pass. The override bypasses settings entirely."""

    async def test_override_true_runs_synthesis_when_global_off(self):
        """Global off + override True → synthesis runs, returns synthesized
        text and was_synthesized=True."""
        db = _db_with_override(True)
        with patch.object(settings, "compile_synthesis_enabled", False), \
             patch.object(
                 execution_compile, "_synthesize_compiled_output",
                 new=AsyncMock(return_value="LLM-rewritten narrative"),
             ):
            text_value, was_syn = await execution_compile._maybe_synthesize(
                job_id="jid", heuristic="raw heuristic body",
                strategy="0_single_leaf", source_tool="LLM", db=db,
            )
        assert text_value == "LLM-rewritten narrative"
        assert was_syn is True

    async def test_synthesis_path_does_not_reach_the_faithfulness_scorer(self):
        """§17.943 — the regression pin. With the gate off this unit must not
        call `score_faithfulness` at all; if it does, it is talking to live
        inference again and the flake is back."""
        db = _db_with_override(True)
        scorer = AsyncMock(return_value={"score": 0.1, "unsupported": [], "reason": ""})
        with patch.object(settings, "compile_synthesis_enabled", False), \
             patch("app.modules.faithfulness.score_faithfulness", new=scorer), \
             patch.object(
                 execution_compile, "_synthesize_compiled_output",
                 new=AsyncMock(return_value="LLM-rewritten narrative"),
             ):
            text_value, _ = await execution_compile._maybe_synthesize(
                job_id="jid", heuristic="raw heuristic body",
                strategy="0_single_leaf", source_tool="LLM", db=db,
            )
        scorer.assert_not_awaited()
        assert text_value == "LLM-rewritten narrative"

    async def test_override_false_skips_synthesis_when_global_on(self):
        """Global on + override False → heuristic returned unchanged,
        was_synthesized=False. The LLM pass is never called."""
        db = _db_with_override(False)
        synth_mock = AsyncMock(return_value="this should never be returned")
        with patch.object(settings, "compile_synthesis_enabled", True), \
             patch.object(execution_compile, "_synthesize_compiled_output", new=synth_mock):
            text_value, was_syn = await execution_compile._maybe_synthesize(
                job_id="jid", heuristic="raw heuristic body",
                strategy="0_single_leaf", source_tool="LLM", db=db,
            )
        assert text_value == "raw heuristic body"
        assert was_syn is False
        synth_mock.assert_not_called()


@pytest.mark.smoke
class TestExecutionStatusSurface:
    """`execution_status` must include `synthesis_override` alongside the
    existing `synthesized` flag — distinct semantics (knob-state vs.
    last-compile-result)."""

    async def test_status_includes_synthesis_override_field(self):
        from app.modules.execution_handler import execution_status

        # Two-result mock: first SELECT (job row), second SELECT (nodes).
        job_row = SimpleNamespace(
            id="job-1", title="x", status="completed",
            compiled_output="...",
            compiled_output_synthesized=True,
            compile_synthesis_override=True,
        )
        job_result = MagicMock()
        job_result.fetchone.return_value = job_row
        nodes_result = MagicMock()
        nodes_result.fetchall.return_value = []  # no nodes; counts/total = 0

        db = mock_session()
        db.execute = AsyncMock(side_effect=[job_result, nodes_result])

        result = await execution_status("00000000-0000-0000-0000-000000000001", db)

        assert "synthesis_override" in result
        assert result["synthesis_override"] is True
        # Distinct from the existing "did the last compile run synthesis" flag.
        assert "synthesized" in result
        assert result["synthesized"] is True

    async def test_status_synthesis_override_null_renders_null(self):
        """The default state (override never set) surfaces as None — the
        clients render this as "inherits global" / "auto"."""
        from app.modules.execution_handler import execution_status

        job_row = SimpleNamespace(
            id="job-1", title="x", status="planning",
            compiled_output=None,
            compiled_output_synthesized=False,
            compile_synthesis_override=None,
        )
        job_result = MagicMock()
        job_result.fetchone.return_value = job_row
        nodes_result = MagicMock()
        nodes_result.fetchall.return_value = []

        db = mock_session()
        db.execute = AsyncMock(side_effect=[job_result, nodes_result])

        result = await execution_status("00000000-0000-0000-0000-000000000002", db)

        assert result["synthesis_override"] is None
        assert result["synthesized"] is False


@pytest.mark.smoke
class TestSynthesisReleasesConnectionBeforeLLM:
    """§17.619 (audit #12) — _synthesize_compiled_output must release the pooled
    DB connection (db.commit) BEFORE the synthesis LLM round-trip, so the
    connection is not pinned across a multi-minute model call."""

    async def test_commits_before_tool_call(self):
        order: list[str] = []

        db = mock_session()
        brief_row = MagicMock()
        brief_row.mappings.return_value.first.return_value = {
            "refined_brief": {"description": "a goal"}
        }
        db.execute = AsyncMock(return_value=brief_row)
        db.commit = AsyncMock(side_effect=lambda: order.append("commit"))

        async def _tool_call(*a, **k):
            order.append("tool_call")
            return SimpleNamespace(
                success=True, text="",
                tool_calls=[SimpleNamespace(arguments={"summary": "narrative"})],
            )

        with patch("app.model_router.tool_call", new=AsyncMock(side_effect=_tool_call)):
            out = await execution_compile._synthesize_compiled_output(
                job_id="jid", heuristic="raw body",
                source_strategy="0_single_leaf", source_tool="LLM", db=db,
            )

        assert out == "narrative"
        # The connection release must precede the LLM call.
        assert order == ["commit", "tool_call"], (
            f"db connection must be released before the synthesis LLM call, got {order}"
        )
