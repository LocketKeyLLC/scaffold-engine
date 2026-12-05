"""§17.2107 — a weekly strategy question opened before §17.2080 on a backtest that never ran is withdrawn by the engine.

Live (server job d5c2fe09, 2026-11-28 12:00 UTC, opened before §17.2080 deployed): "The weekly backtest loses money:
resume trading or keep the strategy paused?" -- the Alpaca keys were not stored, so no backtest ran; its payload is the
pre-§17.2080 shape (``total_return: None``, no ``cause``). On §17.2080's code the next weekly run (keys still missing)
records the block and returns the old question as ``open``: it stayed open forever, and the daily batch proposed nothing
"while it is open" for a reason that was never true.

These open the question exactly as the old code did (the production `open_decision_job`, the old payload and wording,
parked the way the executor parks it) in the real test database, then drive the production startup pass and the
production `settle_strategy` / `re_evaluate_strategy` (only `run_backtest` and the secret-store name read stubbed)."""
from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules import operator_ask
from app.modules import paper_alpaca_paper_client as alpaca
from app.modules import paper_lab_schedule as pls
from app.modules import paper_weekly_strategy_re_evaluation as rev

KEYS = ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"]
OLD_QUESTION = "The weekly backtest loses money: resume trading or keep the strategy paused?"


async def _drop_state() -> None:
    import asyncpg

    from app.config import settings
    conn = await asyncpg.connect(settings.database_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        await conn.execute("DELETE FROM jobs WHERE metadata->>'on_answer' = $1", pls.STRATEGY_HANDLER)
        await conn.execute("DELETE FROM system_flags WHERE key = $1", pls.STRATEGY_BLOCKED_FLAG)
    finally:
        await conn.close()


@pytest.fixture
def clean_state():
    asyncio.run(_drop_state())
    yield
    asyncio.run(_drop_state())


@pytest.fixture
def ask_without_running(monkeypatch):
    real = operator_ask.open_decision_job

    async def _open(db, **kw):
        kw["start"] = False
        return await real(db, **kw)
    monkeypatch.setattr(pls, "open_decision_job", _open)


def _keys_stored(monkeypatch, stored: bool) -> None:
    async def _names(db, wanted):
        return set(wanted) if stored else set()
    monkeypatch.setattr(pls, "stored_names", _names)


async def _parked_question(question: str, payload: dict) -> str:
    """A strategy question as the old code opened it, parked on its node the way the executor parks it."""
    async with async_session() as db:
        job_id = await operator_ask.open_decision_job(
            db, title="Paper lab: weekly strategy re-evaluation",
            decisions=[operator_ask.decision(pls.STRATEGY_DECISION_KEY, question,
                                             "Backtest error: Missing Alpaca paper trading secrets",
                                             options=[pls.RESUME, pls.KEEP_PAUSED], payload=payload)],
            owner="operator", on_answer=pls.STRATEGY_HANDLER, start=False)
        frame = {"node_key": pls.STRATEGY_DECISION_KEY, "frame_id": "f-old", "question": question,
                 "asked_at": "2026-11-28T12:00:05+00:00"}
        await db.execute(text(
            "UPDATE jobs SET status = 'awaiting_decision', metadata = metadata || CAST(:m AS jsonb) WHERE id = :j"),
            {"j": job_id, "m": json.dumps({"awaiting_decision": frame})})
        await db.commit()
    return job_id


async def _d5c2fe09_shaped() -> str:
    return await _parked_question(OLD_QUESTION, {"total_return": None, "decision": "pause"})


async def _job(job_id: str) -> dict:
    async with async_session() as db:
        row = (await db.execute(text(
            "SELECT j.status, j.metadata, j.error_summary, n.status AS node_status, n.output_text FROM jobs j "
            "JOIN dag_nodes n ON n.job_id = j.id AND n.node_key = :k WHERE j.id = :j"),
            {"j": job_id, "k": pls.STRATEGY_DECISION_KEY})).mappings().one()
    return dict(row)


async def _answer_of(job_id: str):
    async with async_session() as db:
        return await operator_ask.answer_of(db, job_id, pls.STRATEGY_DECISION_KEY)


async def _answer(job_id: str, choice: str) -> None:
    async with async_session() as db:
        await db.execute(text(
            "UPDATE dag_nodes SET status = 'done', output_text = :o WHERE job_id = :j AND node_key = :k"),
            {"o": f"Decision (operator): {choice}", "j": job_id, "k": pls.STRATEGY_DECISION_KEY})
        await db.execute(text("UPDATE jobs SET status = 'completed', metadata = metadata - 'awaiting_decision' "
                              "WHERE id = :j"), {"j": job_id})
        await db.commit()


async def _strategy_jobs() -> int:
    async with async_session() as db:
        return (await db.execute(text("SELECT count(*) FROM jobs WHERE metadata->>'on_answer' = :h"),
                                 {"h": pls.STRATEGY_HANDLER})).scalar_one()


async def _missing_keys_error() -> Exception:
    real = alpaca.values_for

    async def _none(db, names):
        return {}
    alpaca.values_for = _none
    try:
        await alpaca._get_credentials(object())
    except alpaca.AlpacaSecretsMissingError as exc:
        return exc
    finally:
        alpaca.values_for = real
    raise AssertionError("the lab raised nothing without its keys")


async def _weekly(monkeypatch, *, returns=None, raises=None) -> dict:
    monkeypatch.setattr(rev, "run_backtest", AsyncMock(return_value=returns, side_effect=raises))
    return await pls.settle_strategy(await rev.re_evaluate_strategy())


def _withdrawn_logs(caplog) -> list:
    return [r for r in caplog.records if 'event="paper_strategy_question_withdrawn"' in r.getMessage()]


@pytest.mark.asyncio
async def test_a_d5c2fe09_shaped_question_is_withdrawn_at_startup_with_its_reason(
        monkeypatch, clean_state, caplog):
    job_id = await _d5c2fe09_shaped()
    _keys_stored(monkeypatch, False)
    caplog.set_level(logging.INFO, logger="scaffold")

    assert await pls.withdraw_false_premise_questions_on_startup() == [job_id]

    row = await _job(job_id)
    meta = row["metadata"]
    assert row["status"] == "cancelled" and row["node_status"] == "skipped"
    assert "awaiting_decision" not in meta
    mark = meta[pls.STRATEGY_WITHDRAWN_MARK]
    assert mark["reason"].startswith("asked before §17.2080 on a backtest that never ran")
    assert "superseded by" in mark["reason"] and all(k in mark["superseded_by"] for k in KEYS)
    assert mark["was"] == "awaiting_decision"
    assert meta["decisions_withdrawn"][-1]["node_key"] == pls.STRATEGY_DECISION_KEY
    assert meta["decisions_withdrawn"][-1]["frame_id"] == "f-old"
    assert "never ran" in row["error_summary"] and "never ran" in row["output_text"]
    # no answer was invented: the operator's history shows no choice, never "Keep paused"
    answer = await _answer_of(job_id)
    assert answer is not None and answer["choice"] is None
    assert pls.KEEP_PAUSED not in (row["output_text"] or "")
    # trading stays paused, for the true reason
    paused = await pls.strategy_pause()
    assert paused is not None and paused["blocked_on"] == KEYS and "loses money" not in paused["reason"]
    assert len(_withdrawn_logs(caplog)) == 1 and _withdrawn_logs(caplog)[0].levelno == logging.INFO

    # idempotent: a second boot withdraws nothing and logs nothing
    assert await pls.withdraw_false_premise_questions_on_startup() == []
    assert len(_withdrawn_logs(caplog)) == 1


@pytest.mark.asyncio
async def test_a_question_with_a_real_losing_figure_is_untouched(monkeypatch, clean_state):
    job_id = await _parked_question(
        "The weekly backtest loses money: it returned -4.2% over 2024-11-28..2026-11-28. Resume trading or keep the "
        "strategy paused?", {"total_return": -0.042, "decision": "pause", "cause": "losing", "error": None})
    _keys_stored(monkeypatch, False)

    assert await pls.withdraw_false_premise_questions_on_startup() == []

    row = await _job(job_id)
    assert row["status"] == "awaiting_decision" and row["node_status"] == "pending"
    assert pls.STRATEGY_WITHDRAWN_MARK not in row["metadata"]
    assert await _answer_of(job_id) is None


@pytest.mark.asyncio
async def test_an_honest_could_not_run_question_is_untouched(
        monkeypatch, clean_state):
    job_id = await _parked_question(
        "The weekly backtest could not run (HTTP 503), so the strategy was not judged. Keep trading paused until the "
        "backtest runs, or resume trading without a backtest?",
        {"total_return": None, "decision": "pause", "cause": "backtest_failed", "error": "HTTP 503"})
    _keys_stored(monkeypatch, False)

    assert await pls.withdraw_false_premise_questions_on_startup() == []
    assert (await _job(job_id))["node_status"] == "pending"


@pytest.mark.asyncio
async def test_an_answered_old_question_is_untouched(monkeypatch, clean_state):
    job_id = await _d5c2fe09_shaped()
    await _answer(job_id, pls.KEEP_PAUSED)            # 4bde9ae0: answered by hand
    _keys_stored(monkeypatch, False)

    assert await pls.withdraw_false_premise_questions_on_startup() == []

    row = await _job(job_id)
    assert row["status"] == "completed" and row["node_status"] == "done"
    assert pls.STRATEGY_WITHDRAWN_MARK not in row["metadata"]
    assert (await _answer_of(job_id))["choice"] == pls.KEEP_PAUSED


@pytest.mark.asyncio
async def test_with_the_keys_stored_boot_leaves_it_for_the_weekly_backtest(
        monkeypatch, clean_state, ask_without_running):
    job_id = await _d5c2fe09_shaped()
    _keys_stored(monkeypatch, True)

    assert await pls.withdraw_false_premise_questions_on_startup() == []
    assert (await _job(job_id))["status"] == "awaiting_decision"

    out = await _weekly(monkeypatch, returns={"total_return": -0.03, "trade_count": 5})   # the backtest now runs, and loses
    assert (await _job(job_id))["status"] == "cancelled"
    assert out["asked"] and out["asked"] != job_id
    async with async_session() as db:
        title = (await db.execute(text("SELECT title FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
                                  {"j": out["asked"], "k": pls.STRATEGY_DECISION_KEY})).scalar_one()
    assert "-3.0%" in title


@pytest.mark.asyncio
async def test_the_weekly_run_with_keys_missing_withdraws_it_and_leaves_nothing_open(
        monkeypatch, clean_state, ask_without_running, caplog):
    job_id = await _d5c2fe09_shaped()
    error = await _missing_keys_error()
    caplog.set_level(logging.INFO, logger="scaffold")

    out = await _weekly(monkeypatch, raises=error)

    assert out["asked"] is None and out["blocked"] == KEYS and "open" not in out
    row = await _job(job_id)
    assert row["status"] == "cancelled" and "never ran" in row["metadata"][pls.STRATEGY_WITHDRAWN_MARK]["reason"]
    assert await _strategy_jobs() == 1                                   # nothing new asked
    assert (await pls.strategy_pause())["blocked_on"] == KEYS
    assert len(_withdrawn_logs(caplog)) == 1


@pytest.mark.asyncio
async def test_after_the_boot_settlement_the_weekly_run_blocks_and_asks_nothing(
        monkeypatch, clean_state, ask_without_running):
    job_id = await _d5c2fe09_shaped()
    _keys_stored(monkeypatch, False)
    assert await pls.withdraw_false_premise_questions_on_startup() == [job_id]

    for _ in range(2):
        out = await _weekly(monkeypatch, raises=await _missing_keys_error())
        assert out == {"asked": None, "blocked": KEYS}
    assert await _strategy_jobs() == 1


def test_premise_never_ran_reads_the_payload():
    assert pls.premise_never_ran(OLD_QUESTION, {"total_return": None, "decision": "pause"})
    assert pls.premise_never_ran(OLD_QUESTION, {"total_return": None, "cause": "secrets_missing"})
    assert pls.premise_never_ran("The weekly backtest loses money. Resume?", {"total_return": None, "cause": "losing"})
    assert not pls.premise_never_ran(OLD_QUESTION, {"total_return": -0.01})
    assert not pls.premise_never_ran("… ran but its result has no return figure …",
                                     {"total_return": None, "cause": "no_metrics"})
    assert not pls.premise_never_ran("… positive again: resume trading?", {"total_return": None, "cause": "positive"})
