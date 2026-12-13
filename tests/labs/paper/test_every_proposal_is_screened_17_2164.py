"""§17.2164 — every proposal of the daily batch and of the approval path goes through the deterministic risk screen,
with the live account, a running order count and the batch cap; only an allowed one is written, with its real verdict.

Live (2026-12-04 audit): the batch wrote ``passed=True`` "Passed deterministic risk controls" for every proposal
without calling a check (GME, off the allow-list, recorded as passed; equity passed as the day-start equity so the
daily-loss check could never fail; MAX_PROPOSALS_PER_BATCH never applied), and POST /approval crashed whenever a
signal existed (``propose_trades(equity=None)``; ``evaluate_proposal(symbol=…)``; ``proposal.get("id")``).

These run the production proposer, screen and audit-trail writes on the test database; only the model call, the
paper account read (Alpaca) and the decision-job opener are stood in for."""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_daily_signal_proposal_batch import run_daily_batch
from app.modules.paper_day_start_equity_recording import record_day_start_equity

TS = datetime(2026, 1, 5, 14, 0, tzinfo=timezone.utc)
BATCH = "app.modules.paper_daily_signal_proposal_batch"
PRICES = {"GME": Decimal("25"), "SPY": Decimal("600"), "AAPL": Decimal("200"), "MSFT": Decimal("400"),
          "NVDA": Decimal("140"), "JPM": Decimal("230")}


async def _congress_item(db, ticker: str, tx: str = "P") -> None:
    await db.execute(text(
        "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
        "VALUES ('congress', :e, :p, CAST(:j AS json))"),
        {"e": uuid4().hex, "p": TS - timedelta(hours=20),
         "j": json.dumps({"ticker": ticker, "transaction_type": tx, "member_name": "Rep. Test"})})


async def _setup(tickers: list[tuple[str, str]], day_start: Decimal = Decimal("100000")) -> None:
    async with async_session() as db:
        for ticker, tx in tickers:
            await _congress_item(db, ticker, tx)
        await db.commit()
        await record_day_start_equity(db=db, equity=day_start,
                                      as_of_ts=datetime.combine(TS.date(), time(13, 0), tzinfo=timezone.utc))


def _account(equity: str = "100000", positions: dict | None = None) -> dict:
    positions = positions or {}
    return {"equity": Decimal(equity), "positions": {k: Decimal(v) for k, v in positions.items()},
            "position_values": {k: Decimal(v) * PRICES[k] for k, v in positions.items()}}


async def _run(account: dict, orders_today: int = 0) -> dict:
    model = AsyncMock(side_effect=RuntimeError("model down"))   # the deterministic fallback sizes every proposal
    context = AsyncMock(return_value=None)

    async def _ctx(**kw):
        async with async_session() as db:
            from app.modules.paper_day_start_equity_recording import get_day_start_equity
            return {"day_start_equity": await get_day_start_equity(db=db, trading_day=kw["trading_day"]),
                    "orders_today": orders_today}
    context.side_effect = _ctx
    with patch("app.modules.paper_trade_proposer.generate_json", new=model), \
         patch(f"{BATCH}.load_account_state", new=AsyncMock(return_value=account), create=True), \
         patch(f"{BATCH}.load_prices", new=AsyncMock(return_value=dict(PRICES)), create=True), \
         patch(f"{BATCH}.load_batch_context", new=context), \
         patch("app.modules.paper_operator_approval_gate.open_decision_job", new=AsyncMock(return_value="job-x")):
        return await run_daily_batch(timestamp=TS)


async def _written() -> tuple[list, list]:
    async with async_session() as db:
        proposals = (await db.execute(text("SELECT id, ticker, side, quantity FROM proposal ORDER BY id"))).fetchall()
        checks = (await db.execute(text("SELECT proposal_id, passed, reason, metrics FROM risk_check ORDER BY id"))
                  ).fetchall()
    return proposals, checks


@pytest.mark.asyncio
async def test_off_list_names_and_the_batch_cap_are_refused_and_only_allowed_ones_written():
    await _setup([("GME", "P"), ("SPY", "P"), ("AAPL", "P"), ("MSFT", "P"), ("NVDA", "P")])
    out = await _run(_account())
    proposals, checks = await _written()
    assert [p.ticker for p in proposals] == ["SPY", "AAPL", "MSFT"]          # GME refused; NVDA past the cap of 3
    assert {r["ticker"]: r["reason"] for r in out["rejected"]} == {
        "GME": "GME is not on the allow-list", "NVDA": "batch limit reached (3/3 proposals)"}
    assert len(checks) == 3 and all(c.passed for c in checks)
    metrics = json.loads(checks[0].metrics) if isinstance(checks[0].metrics, str) else checks[0].metrics
    assert metrics["equity"] == "100000" and metrics["price"] == "600"       # the verdict read real figures
    # each buy is about the operator's $100, at the market price -- not 100 shares at a $1 limit
    assert Decimal(str(proposals[0].quantity)) * PRICES["SPY"] == pytest.approx(Decimal("100"), abs=Decimal("0.01"))


@pytest.mark.asyncio
async def test_the_order_count_runs_from_the_days_orders():
    await _setup([("SPY", "P"), ("AAPL", "P")])
    out = await _run(_account(), orders_today=2)
    proposals, _ = await _written()
    assert [p.ticker for p in proposals] == ["SPY"]
    assert out["rejected"] == [{"ticker": "AAPL", "side": "buy", "quantity": out["rejected"][0]["quantity"],
                                "reason": "daily order limit reached (3/3)"}]


@pytest.mark.asyncio
async def test_a_three_percent_loss_since_the_open_halts_new_orders():
    await _setup([("SPY", "P"), ("AAPL", "P")])
    out = await _run(_account(equity="96500"))
    proposals, checks = await _written()
    assert proposals == [] and checks == []
    assert len(out["rejected"]) == 2 and all("daily loss" in r["reason"] for r in out["rejected"])


@pytest.mark.asyncio
async def test_a_flat_signal_sells_what_is_held_and_proposes_nothing_without_a_position():
    await _setup([("AAPL", "S"), ("MSFT", "S")])
    out = await _run(_account(positions={"MSFT": "3"}))
    proposals, checks = await _written()
    assert [(p.ticker, p.side, Decimal(str(p.quantity))) for p in proposals] == [("MSFT", "sell", Decimal("3"))]
    assert out["rejected"] == [] and len(checks) == 1                        # AAPL: no position, no proposal


@pytest.mark.asyncio
async def test_the_screen_refuses_the_audits_own_pair():
    from app.modules.paper_risk_control_module import screen_proposals
    got = screen_proposals(
        [{"ticker": "GME", "side": "buy", "quantity": "4", "limit_price": "25"},
         {"ticker": "AAPL", "side": "sell", "quantity": "100", "limit_price": "1"},
         {"ticker": "SPY", "side": "buy", "quantity": "100", "limit_price": "1"}],
        equity=Decimal("100000"), day_start_equity=Decimal("100000"), orders_today=0,
        positions={}, prices={"GME": Decimal("25"), "AAPL": Decimal("200"), "SPY": Decimal("600")})
    assert [(g.proposal["ticker"], g.decision.allowed) for g in got] == [("GME", False), ("AAPL", False),
                                                                         ("SPY", False)]
    assert "shorting" in got[1].decision.reason
    assert "exceeds 5%" in got[2].decision.reason                            # 100 x $600, not 100 x $1


@pytest.mark.asyncio
async def test_the_batch_runs_the_real_proposer_and_screen_and_asks_per_written_proposal():
    """§17.2677 -- the batch itself asks (POST /approval no longer re-runs it)."""
    from app.modules.paper_daily_signal_proposal_batch import run_on_demand_batch
    await _setup([("GME", "P"), ("SPY", "P")])
    opened = AsyncMock(return_value="job-1")
    model = AsyncMock(side_effect=RuntimeError("model down"))
    with patch("app.modules.paper_trade_proposer.generate_json", new=model), \
         patch(f"{BATCH}.load_account_state", new=AsyncMock(return_value=_account()), create=True), \
         patch(f"{BATCH}.load_prices", new=AsyncMock(return_value=dict(PRICES)), create=True), \
         patch("app.modules.paper_operator_approval_gate.open_decision_job", new=opened):
        out = await run_on_demand_batch(timestamp=TS)
    proposals, checks = await _written()
    assert [p.ticker for p in proposals] == ["SPY"] and [c.passed for c in checks] == [True]
    assert opened.await_count == 1
    payload = opened.await_args.kwargs["decisions"][0]["payload"]
    assert payload["proposal_id"] == proposals[0].id                         # a real, written proposal id
    assert "Symbol: SPY" in opened.await_args.kwargs["decisions"][0]["detail"]
    async with async_session() as db:
        assert (await db.execute(text("SELECT COUNT(*) FROM approval"))).scalar_one() == 0   # asked, not answered
    assert [(r["ticker"], r["job_id"]) for r in out["results"]] == [("SPY", "job-1")]
    assert [r["ticker"] for r in out["rejected"]] == ["GME"] and out["approvals_requested"] == 1
