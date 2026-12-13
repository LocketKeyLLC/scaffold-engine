"""§17.2676–§17.2683 — an approved proposal becomes an order in one place, `submit_approved`, at most once, and only
if the strategy is not paused, the proposal is from today and the risk screen still passes at send time; every
written proposal is put to the operator, and an approval whose first send failed is sent by POST /execution.

Before: no client_order_id and no lock (two /execution calls, or the answer handler racing one, sent twice; a failed
record after a send resent it); risk limits were checked only when proposing, days before an approval sent it; the
pause stopped only the scheduled batch; the scheduled batch's proposals were never asked about; and the approval
recorded operator_id='Approve', which POST /execution (filtering on the caller's identity) never matched.

Real test database, the production executor, screen, batch and writers; only Alpaca (account, prices, orders),
the model call and the decision-job opener are stood in for."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session
from app.modules.paper_alpaca_paper_client import AlpacaPaperClientError
from app.modules.paper_audit_trail_writer import write_approval, write_proposal, write_signal
from app.modules.paper_day_start_equity_recording import record_day_start_equity
from app.modules.paper_execution_entry_point import run_execution_entry_point
from app.modules.paper_operator_approval_gate import handle_approval_answer
from app.modules.paper_order_executor import client_order_id_for, submit_approved

EXEC = "app.modules.paper_order_executor"


class FakeAlpaca:
    """Alpaca's order book as the executor sees it: orders by client_order_id."""
    orders: dict[str, SimpleNamespace] = {}
    submits: list[dict] = []
    mode = "ok"            # ok | lost_answer (accepted, then the answer is lost) | down (nothing accepted)

    async def get_order_by_client_order_id(self, coid):
        return FakeAlpaca.orders.get(coid)

    async def submit_order(self, **kw):
        await asyncio.sleep(0.05)
        FakeAlpaca.submits.append(kw)
        if FakeAlpaca.mode == "down":
            raise AlpacaPaperClientError("Alpaca API error 503", status_code=503)
        order = SimpleNamespace(id=f"broker-{len(FakeAlpaca.orders) + 1}", client_order_id=kw["client_order_id"])
        FakeAlpaca.orders[kw["client_order_id"]] = order
        if FakeAlpaca.mode == "lost_answer":
            raise AlpacaPaperClientError("Alpaca request failed: read timeout")
        return order

    async def close(self):
        return None


def _account(equity="100000"):
    return {"equity": Decimal(equity), "positions": {}, "position_values": {}, "prices": {"AAPL": Decimal("200"),
                                                                                       "MSFT": Decimal("400")}}


@pytest.fixture(autouse=True)
def _alpaca():
    FakeAlpaca.orders, FakeAlpaca.submits, FakeAlpaca.mode = {}, [], "ok"
    with patch(f"{EXEC}.AlpacaPaperClient", FakeAlpaca), \
         patch(f"{EXEC}.load_account_state", new=AsyncMock(return_value=_account())):
        yield


async def _day_start(equity="100000"):
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        await record_day_start_equity(db=db, equity=Decimal(equity),
                                      as_of_ts=datetime.combine(now.date(), time(0, 1), tzinfo=timezone.utc))


async def _proposal(ticker="AAPL", qty="1") -> int:
    async with async_session() as db:
        item = (await db.execute(text(
            "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
            "VALUES ('congress', :e, now(), CAST(:j AS json)) RETURNING id"),
            {"e": uuid4().hex, "j": json.dumps({"ticker": ticker, "transaction_type": "P"})})).scalar_one()
        await db.commit()
    sid = await write_signal(ingested_item_id=item, ticker=ticker, signal_type="congress_trade", direction="long",
                             rationale="t")
    return await write_proposal(signal_id=sid, ticker=ticker, side="buy", quantity=qty, order_type="market",
                                limit_price=None, rationale="t")


async def _approved(ticker="AAPL", qty="1") -> int:
    pid = await _proposal(ticker, qty)
    return await write_approval(proposal_id=pid, operator_id="operator", decision="approved", reason=None)


async def _broker_rows() -> list:
    async with async_session() as db:
        return (await db.execute(text("SELECT approval_id, broker_order_id FROM broker_order_id ORDER BY id"))).all()


@pytest.mark.asyncio
async def test_two_concurrent_sends_of_one_approval_place_one_order() -> None:
    await _day_start()
    aid = await _approved()
    first, second = await asyncio.gather(submit_approved(aid), submit_approved(aid))
    assert sorted([first["status"], second["status"]]) == ["already_sent", "submitted"]
    assert len(FakeAlpaca.submits) == 1
    assert FakeAlpaca.submits[0]["client_order_id"] == client_order_id_for(aid) == f"scaffold-approval-{aid}"
    assert [tuple(r) for r in await _broker_rows()] == [(aid, "broker-1")]


@pytest.mark.asyncio
async def test_a_send_whose_answer_was_lost_is_recorded_not_resent() -> None:
    await _day_start()
    aid = await _approved()
    FakeAlpaca.mode = "lost_answer"
    assert (await submit_approved(aid))["status"] == "submitted"      # asked Alpaca by the id after the error
    assert len(FakeAlpaca.submits) == 1 and [tuple(r) for r in await _broker_rows()] == [(aid, "broker-1")]

    aid2 = await _approved("MSFT")                                     # Alpaca already holds it: the record was lost
    FakeAlpaca.mode = "ok"
    FakeAlpaca.orders[client_order_id_for(aid2)] = SimpleNamespace(id="broker-earlier", client_order_id="x")
    assert (await submit_approved(aid2))["status"] == "recorded"
    assert len(FakeAlpaca.submits) == 1
    assert (aid2, "broker-earlier") in [tuple(r) for r in await _broker_rows()]


@pytest.mark.asyncio
async def test_the_risk_screen_and_expiry_run_again_at_send_time() -> None:
    await _day_start()
    sent = [await _approved() for _ in range(3)]
    for aid in sent:
        assert (await submit_approved(aid))["status"] == "submitted"
    fourth = await _approved("MSFT")
    refused = await submit_approved(fourth)                 # 3 orders today: the 4th is refused at send time
    assert refused["status"] == "refused" and "daily order limit reached (3/3)" in refused["reason"]

    stale = await _approved()
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)    # the send runs on the next trading day
    expired = await submit_approved(stale, now=tomorrow)
    assert expired["status"] == "refused" and expired["reason"].startswith("expired: proposed on")
    assert len(FakeAlpaca.submits) == 3
    async with async_session() as db:
        checks = (await db.execute(text(
            "SELECT passed, reason FROM risk_check WHERE check_type = 'pre_send' ORDER BY id"))).all()
    assert [c.passed for c in checks] == [True, True, True, False, False]
    # a refusal ends the approval: /execution does not try it again
    async with async_session() as db:
        again = await run_execution_entry_point(db=db, timestamp=datetime.now(timezone.utc))
    assert again["proposals"] == 0 and len(FakeAlpaca.submits) == 3


@pytest.mark.asyncio
async def test_a_day_down_more_than_three_percent_refuses_the_send() -> None:
    await _day_start("100000")
    aid = await _approved()
    with patch(f"{EXEC}.load_account_state", new=AsyncMock(return_value=_account("96000"))):
        refused = await submit_approved(aid)
    assert refused["status"] == "refused" and "daily loss" in refused["reason"]
    assert FakeAlpaca.submits == []


@pytest.mark.asyncio
async def test_a_paused_strategy_sends_nothing_and_proposes_nothing() -> None:
    from app.modules.paper_daily_signal_proposal_batch import run_on_demand_batch
    from app.modules.paper_lab_schedule import STRATEGY_BLOCKED_FLAG
    await _day_start()
    aid = await _approved()
    async with async_session() as db:
        await db.execute(text("INSERT INTO system_flags (key, value, updated_at) VALUES (:k, CAST(:v AS jsonb), now()) "
                              "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"),
                         {"k": STRATEGY_BLOCKED_FLAG, "v": json.dumps({"missing": ["X"], "reason": "keys not stored"})})
        await db.commit()
    try:
        refused = await submit_approved(aid)
        batch = await run_on_demand_batch()
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM system_flags WHERE key = :k"), {"k": STRATEGY_BLOCKED_FLAG})
            await db.commit()
    assert refused["status"] == "refused" and "paused" in refused["reason"] and FakeAlpaca.submits == []
    assert batch["paused"] is True and batch["proposals_written"] == 0


@pytest.mark.asyncio
async def test_an_approval_whose_first_send_failed_is_sent_by_execution() -> None:
    await _day_start()
    pid = await _proposal()
    FakeAlpaca.mode = "down"
    await handle_approval_answer(str(uuid4()), f"approve_proposal_{pid}", {"approved": True, "choice": "Approve"},
                                 {"proposal_id": pid, "proposal": {"proposal_id": pid}})
    async with async_session() as db:
        operator_id = (await db.execute(text("SELECT operator_id FROM approval WHERE proposal_id = :p"),
                                        {"p": pid})).scalar_one()
    assert operator_id != "Approve" and await _broker_rows() == []
    FakeAlpaca.mode = "ok"
    async with async_session() as db:
        result = await run_execution_entry_point(db=db, timestamp=datetime.now(timezone.utc))
    assert result["orders"] == 1 and [r["status"] for r in result["results"]] == ["sent"]
    assert len(await _broker_rows()) == 1


@pytest.mark.asyncio
async def test_every_written_proposal_is_put_to_the_operator_and_approval_asks_only_the_unasked() -> None:
    from app.modules.paper_daily_signal_proposal_batch import run_daily_batch
    from app.modules.paper_entry_approval import run_approval_entry_point
    now = datetime.now(timezone.utc)
    async with async_session() as db:
        for ticker in ("AAPL", "MSFT"):
            await db.execute(text(
                "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
                "VALUES ('congress', :e, :p, CAST(:j AS json))"),
                {"e": uuid4().hex, "p": now - timedelta(hours=2),
                 "j": json.dumps({"ticker": ticker, "transaction_type": "P"})})
        await db.commit()
    asked = AsyncMock(side_effect=[{"job_id": "j-aapl"}, RuntimeError("could not open the job")])
    context = AsyncMock(return_value={"day_start_equity": Decimal("100000"), "orders_today": 0})
    batch_mod = "app.modules.paper_daily_signal_proposal_batch"
    with patch("app.modules.paper_trade_proposer.generate_json", new=AsyncMock(side_effect=RuntimeError("down"))), \
         patch(f"{batch_mod}.load_account_state", new=AsyncMock(return_value=_account())), \
         patch(f"{batch_mod}.load_batch_context", new=context), patch(f"{batch_mod}.request_approval", new=asked):
        batch = await run_daily_batch(timestamp=now)
    assert [(r["ticker"], r["job_id"]) for r in batch["results"]] == [("AAPL", "j-aapl"), ("MSFT", None)]
    assert batch["approvals_requested"] == 1
    # the AAPL question was never opened as a real job here, so /approval sees both as unasked; open one for real
    async with async_session() as db:
        await db.execute(text(
            "INSERT INTO jobs (title, input_text, status, owner, metadata) VALUES (:t, :t, 'awaiting_decision', "
            "'operator', CAST(:m AS jsonb))"),
            {"t": f"Paper proposal {batch['results'][0]['proposal_id']}",
             "m": json.dumps({"on_answer": "app.modules.paper_operator_approval_gate:handle_approval_answer"})})
        await db.commit()
    second = AsyncMock(return_value={"job_id": "j-msft"})
    with patch("app.modules.paper_entry_approval.request_approval", new=second):
        result = await run_approval_entry_point(timestamp=now)
    assert [r["ticker"] for r in result["results"]] == ["MSFT"] and second.await_count == 1
