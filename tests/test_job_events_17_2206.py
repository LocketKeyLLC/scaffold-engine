"""§17.2206–2208 — static gates: every node skip names its reason, the cancel API takes one, transition persists one.

Live (laptop DB, 2026-12-06): 80 of 166 skipped nodes carried no word on why, and all 8 cancelled jobs carried no
reason at all. The 0013 trigger records every change in `job_events` and labels a reasonless skip; these gates keep
the writers giving the reason, so the label stays the exception.
"""
from __future__ import annotations

import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

_SKIP_RE = re.compile(r"status\s*=\s*'skipped'(?!\s*(?:AND|OR|THEN|\)|,\s*'))", re.IGNORECASE)
_UPDATE_RE = re.compile(r"UPDATE\s+(\w+)", re.IGNORECASE)
_END_RE = re.compile(r"\bWHERE\b|\bRETURNING\b", re.IGNORECASE)


def skip_writes_without_reason(src: str) -> list[int]:
    """Line numbers of an ``UPDATE dag_nodes … SET status = 'skipped'`` whose statement sets no ``status_reason``."""
    bad: list[int] = []
    for m in _SKIP_RE.finditer(src):
        ups = list(_UPDATE_RE.finditer(src, 0, m.start()))
        if not ups or ups[-1].group(1).lower() not in ("dag_nodes", "d"):
            continue
        if m.start() - ups[-1].start() > 600:          # not this statement's SET list
            continue
        end = _END_RE.search(src, m.end())
        stmt = src[ups[-1].start(): end.start() if end else m.end() + 400]
        if "status_reason" not in stmt:
            bad.append(src.count("\n", 0, m.start()) + 1)
    return bad


def test_the_scanner_bites_on_a_reasonless_skip_and_passes_a_reasoned_one():
    reasonless = ('text("UPDATE dag_nodes SET status = \'skipped\', updated_at = NOW() '
                  'WHERE job_id = :jid AND node_key = :nk")')
    reasoned = ('text("UPDATE dag_nodes SET status = \'skipped\', updated_at = NOW(), status_reason = :why "\n'
                '     "WHERE job_id = :jid AND node_key = :nk")')
    a_step = "text(\"UPDATE assist_steps SET status = 'skipped', updated_at = NOW() WHERE id = :id\")"
    a_read = "rows = await db.execute(text(\"SELECT 1 FROM dag_nodes WHERE status = 'skipped' AND job_id = :j\"))"
    src = "\n".join([reasonless, reasoned, a_step, a_read, reasonless])
    assert skip_writes_without_reason(src) == [1, 6]


def test_every_dag_node_skip_in_the_engine_names_its_reason():
    offenders = []
    for p in sorted((ROOT / "app").rglob("*.py")):
        for line in skip_writes_without_reason(p.read_text(encoding="utf-8")):
            offenders.append(f"{p.relative_to(ROOT)}:{line}")
    assert offenders == [], (
        "a node moved to 'skipped' must say why in the same statement (status_reason = …): " + ", ".join(offenders))


def test_set_node_status_carries_a_reason_into_the_row():
    src = (ROOT / "app" / "modules" / "execution_agent.py").read_text(encoding="utf-8")
    body = src[src.index("async def _set_node_status("): src.index("async def _log_execution(")]
    assert "status_reason = COALESCE(:verification_reason" in " ".join(body.split())


async def test_transition_writes_its_reason_in_the_same_statement():
    from app.modules.job_state import transition

    class _DB:
        def __init__(self):
            self.calls = []

        async def execute(self, stmt, params=None):
            self.calls.append((" ".join(str(stmt).split()), dict(params or {})))

            class R:
                def first(self_inner):
                    return ("running", None)
            return R()

    db = _DB()
    await transition(db, "00000000-0000-0000-0000-0000000000aa", to="blocked", reason="usage_limit")
    await transition(db, "00000000-0000-0000-0000-0000000000aa", to="executing")
    (sql, params), (_, params2) = db.calls
    assert "status_reason = :status_reason" in sql and len(db.calls) == 2
    assert params["status_reason"] == "usage_limit" and params2["status_reason"] is None


def test_the_cancel_body_is_optional_and_bounded():
    from pydantic import ValidationError

    from app.schemas import CancelJobInput
    assert CancelJobInput().reason is None
    assert str(CancelJobInput(superseded_by="00000000-0000-0000-0000-0000000000ab").superseded_by).endswith("ab")
    with pytest.raises(ValidationError):
        CancelJobInput(reason="x" * 1001)
    with pytest.raises(ValidationError):
        CancelJobInput(superseded_by="not-a-job")
