"""§17.2080 — the weekly strategy question says why it asks.

Live (job 4bde9ae0, 2026-11-28 12:00 UTC): the Alpaca keys were not stored, so `run_backtest` raised before any
backtest ran; `re_evaluate_strategy` returned ``paused`` like a losing verdict and `settle_strategy` asked "The weekly
backtest loses money: resume trading or keep the strategy paused?" -- the true cause sat only in the question's
detail, and the operator answered "Keep paused" on a false premise.

These drive the production `re_evaluate_strategy` (only `run_backtest` stubbed: to raise the lab's own missing-keys
error, another error, to return no metrics, a losing and a winning result) into the production `settle_strategy`
and `strategy_pause` against the real test database (the jobs/dag_nodes the question lives in, the `system_flags`
row the blocked state lives in)."""
from __future__ import annotations

import asyncio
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


async def _drop_state() -> None:
    """The strategy questions (engine jobs) and the blocked flag; on its own connection (a fixture runs outside the
    test's event loop)."""
    import asyncpg

    from app.config import settings
    conn = await asyncpg.connect(settings.database_url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        await conn.execute("DELETE FROM jobs WHERE metadata->>'on_answer' = $1", pls.STRATEGY_HANDLER)
        await conn.execute("DELETE FROM system_flags WHERE key = $1",
                           getattr(pls, "STRATEGY_BLOCKED_FLAG", "paper_strategy_blocked_on_keys"))
    finally:
        await conn.close()


@pytest.fixture
def clean_state():
    asyncio.run(_drop_state())
    yield
    asyncio.run(_drop_state())


@pytest.fixture
def ask_without_running(monkeypatch):
    """open_decision_job as is, without starting the executor on the new job."""
    real = operator_ask.open_decision_job

    async def _open(db, **kw):
        kw["start"] = False
        return await real(db, **kw)
    monkeypatch.setattr(pls, "open_decision_job", _open)


async def _the_labs_missing_keys_error() -> Exception:
    """The error the lab itself raises with no keys stored: `_get_credentials` over an empty secret store."""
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


def _backtest(monkeypatch, *, returns=None, raises=None) -> None:
    monkeypatch.setattr(rev, "run_backtest", AsyncMock(return_value=returns, side_effect=raises))


async def _weekly(monkeypatch, **kw) -> tuple[dict, dict]:
    _backtest(monkeypatch, **kw)
    verdict = await rev.re_evaluate_strategy()
    return verdict, await pls.settle_strategy(verdict)


async def _question(job_id: str) -> tuple[str, list[str]]:
    async with async_session() as db:
        row = (await db.execute(text(
            "SELECT title, tool_config FROM dag_nodes WHERE job_id = :j AND node_key = :k"),
            {"j": job_id, "k": pls.STRATEGY_DECISION_KEY})).mappings().one()
    return row["title"], list(row["tool_config"]["decision"]["options"])


async def _strategy_jobs() -> int:
    async with async_session() as db:
        return (await db.execute(text("SELECT count(*) FROM jobs WHERE metadata->>'on_answer' = :h"),
                                 {"h": pls.STRATEGY_HANDLER})).scalar_one()


async def _answer(job_id: str, choice: str) -> None:
    async with async_session() as db:
        await db.execute(text(
            "UPDATE dag_nodes SET status = 'done', output_text = :o WHERE job_id = :j AND node_key = :k"),
            {"o": f"Decision (operator): {choice}", "j": job_id, "k": pls.STRATEGY_DECISION_KEY})
        await db.commit()


async def _kept_paused_on_the_false_premise(monkeypatch) -> str:
    """4bde9ae0's state: a strategy question answered "Keep paused"."""
    _, out = await _weekly(monkeypatch, returns={"total_return": -0.05, "trade_count": 5})
    await _answer(out["asked"], pls.KEEP_PAUSED)
    return out["asked"]


@pytest.mark.asyncio
async def test_a_losing_backtest_asks_with_its_figure(monkeypatch, clean_state, ask_without_running):
    verdict, out = await _weekly(monkeypatch, returns={"total_return": -0.042, "trade_count": 5})

    assert verdict["cause"] == "losing" and verdict["total_return"] == pytest.approx(-0.042)
    question, options = await _question(out["asked"])
    assert "loses money" in question
    assert "-4.2%" in question
    assert f"{verdict['start_date'].date().isoformat()}..{verdict['end_date'].date().isoformat()}" in question
    assert set(options) == {pls.RESUME, pls.KEEP_PAUSED}
    assert (await pls.strategy_pause())["job_id"] == out["asked"]


@pytest.mark.asyncio
async def test_missing_keys_ask_nothing_record_the_block_once_and_never_re_ask(
        monkeypatch, clean_state, ask_without_running, caplog):
    error = await _the_labs_missing_keys_error()
    caplog.set_level(logging.INFO, logger="scaffold")

    verdict, out = await _weekly(monkeypatch, raises=error)

    assert verdict["cause"] == "secrets_missing" and verdict["missing_secrets"] == KEYS
    assert out["asked"] is None and out["blocked"] == KEYS
    assert await _strategy_jobs() == 0                                # no strategy question at all
    paused = await pls.strategy_pause()                               # trading stays paused (safe) ...
    assert paused is not None and paused["blocked_on"] == KEYS
    assert all(k in paused["reason"] for k in KEYS) and "loses money" not in paused["reason"]

    _, again = await _weekly(monkeypatch, raises=error)               # ... and next Saturday asks nothing either
    assert again["asked"] is None and await _strategy_jobs() == 0
    blocked_logs = [r for r in caplog.records if 'event="paper_strategy_blocked"' in r.getMessage()]
    assert len(blocked_logs) == 1 and blocked_logs[0].levelno == logging.WARNING
    async with async_session() as db:
        rows = (await db.execute(text("SELECT count(*) FROM system_flags WHERE key = :k"),
                                 {"k": pls.STRATEGY_BLOCKED_FLAG})).scalar_one()
    assert rows == 1


@pytest.mark.asyncio
async def test_another_backtest_failure_asks_about_the_failure_never_that_it_loses(
        monkeypatch, clean_state, ask_without_running):
    leaked = "sk-" + "Zq7" * 10   # an invented credential-shaped token inside the error text
    verdict, out = await _weekly(monkeypatch, raises=RuntimeError(
        f"market data endpoint answered HTTP 503 (token {leaked})"))

    assert verdict["cause"] == "backtest_failed"
    question, options = await _question(out["asked"])
    assert "could not run" in question and "HTTP 503" in question
    assert "loses money" not in question and "not judged" in question
    assert leaked not in question and leaked not in verdict["reason"]
    assert options[0] == pls.KEEP_PAUSED and pls.RESUME in options
    assert (await pls.strategy_pause())["job_id"] == out["asked"]      # paused while it is open


@pytest.mark.asyncio
async def test_a_result_without_metrics_asks_about_that_never_that_it_loses(
        monkeypatch, clean_state, ask_without_running):
    verdict, out = await _weekly(monkeypatch, returns={"trade_count": 5})

    assert verdict["cause"] == "no_metrics"
    question, _ = await _question(out["asked"])
    assert "no return figure" in question and "not judged" in question
    assert "loses money" not in question


@pytest.mark.asyncio
async def test_kept_paused_then_a_winning_backtest_asks_to_resume(monkeypatch, clean_state, ask_without_running):
    first = await _kept_paused_on_the_false_premise(monkeypatch)

    verdict, out = await _weekly(monkeypatch, returns={"total_return": 0.031, "trade_count": 5})

    assert verdict["cause"] == "positive"
    assert out["asked"] and out["asked"] != first
    question, _ = await _question(out["asked"])
    assert "positive again" in question and "resume trading?" in question and "+3.1%" in question


@pytest.mark.asyncio
async def test_kept_paused_with_keys_still_missing_asks_nothing_until_they_are_stored(
        monkeypatch, clean_state, ask_without_running):
    first = await _kept_paused_on_the_false_premise(monkeypatch)
    error = await _the_labs_missing_keys_error()

    for _ in range(2):
        _, out = await _weekly(monkeypatch, raises=error)
        assert out["asked"] is None and out["blocked"] == KEYS       # blocked on the keys, not a strategy verdict
    assert await _strategy_jobs() == 1
    paused = await pls.strategy_pause()                               # still paused, and says why
    assert paused is not None and paused["blocked_on"] == KEYS

    _, out = await _weekly(monkeypatch, returns={"total_return": 0.02, "trade_count": 5})  # keys stored, the backtest wins
    assert out["asked"] and out["asked"] != first
    assert "positive again" in (await _question(out["asked"]))[0]
    assert (await pls.strategy_pause())["job_id"] == out["asked"]     # nothing resumed without the operator
    await _answer(out["asked"], pls.RESUME)
    assert await pls.strategy_pause() is None


@pytest.mark.asyncio
async def test_the_weekly_run_reports_the_re_evaluation_unavailable_naming_the_keys(
        monkeypatch, clean_state, ask_without_running):
    monkeypatch.setattr(pls, "_sec_contact_email", AsyncMock(return_value=None))
    monkeypatch.setattr(pls, "ingest_finra_ats_weekly", AsyncMock(return_value={"ingested_items": 0, "signals": 0}))
    _backtest(monkeypatch, raises=await _the_labs_missing_keys_error())

    report = await pls.run_weekly()

    assert report["re_evaluation"]["status"] == "unavailable"
    assert report["re_evaluation"]["detail"]["blocked"] == KEYS
    assert await _strategy_jobs() == 0
