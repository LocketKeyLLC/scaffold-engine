"""§17.2674 — scripts/paper_form4_signal_cleanup.py: a dry run reports the form4_purchase signals written for
non-purchase Form 4s and writes nothing; --apply retires each unsent proposal from one with a pre_send refusal
(the tables are append-only), which the order executor honours. Test database only; payloads in the shape
paper_edgar_form_4_ingestion writes."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import async_session

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "paper_form4_signal_cleanup.py"
spec = importlib.util.spec_from_file_location("paper_form4_signal_cleanup", SCRIPT)
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)


def _payload(code: str) -> dict:
    purchase = code == "P"
    return {"form": "4", "accessionNumber": uuid4().hex, "filingDate": "2026-12-01", "ticker": "AAPL",
            "transaction": {"ticker": "AAPL", "is_purchase": purchase, "shares": "5" if purchase else None,
                            "price": "200" if purchase else None, "transaction_code": "P" if purchase else None}}


async def _seed() -> dict[str, int]:
    ids: dict[str, int] = {}
    async with async_session() as db:
        for code in ("P", "S", "F"):
            item = (await db.execute(text(
                "INSERT INTO ingested_item (source, external_id, published_ts, payload) "
                "VALUES ('sec_edgar', :e, now(), CAST(:j AS json)) RETURNING id"),
                {"e": uuid4().hex, "j": json.dumps(_payload(code))})).scalar_one()
            ids[f"signal_{code}"] = (await db.execute(text(
                "INSERT INTO signal (ingested_item_id, ticker, signal_type, direction, rationale) "
                "VALUES (:i, 'AAPL', 'form4_purchase', 'long', 'old') RETURNING id"), {"i": item})).scalar_one()
        for code in ("P", "S"):
            ids[f"proposal_{code}"] = (await db.execute(text(
                "INSERT INTO proposal (signal_id, ticker, side, quantity, order_type, rationale) "
                "VALUES (:s, 'AAPL', 'buy', 1, 'market', 'r') RETURNING id"), {"s": ids[f"signal_{code}"]})).scalar_one()
        await db.commit()
    return ids


async def _refusals() -> list:
    async with async_session() as db:
        return (await db.execute(text("SELECT proposal_id FROM risk_check WHERE check_type = 'pre_send'"))).all()


@pytest.mark.asyncio
async def test_a_dry_run_writes_nothing_and_apply_retires_only_the_wrong_signals_proposals(capsys):
    ids = await _seed()
    assert await cleanup.run(apply=False) == 1
    out = capsys.readouterr().out
    assert '"wrong_signals": 2' in out and "DRY RUN" in out
    assert await _refusals() == []
    assert await cleanup.run(apply=True) == 0
    assert [r.proposal_id for r in await _refusals()] == [ids["proposal_S"]]
    assert await cleanup.run(apply=False) == 1          # the wrong signals are still reported; nothing left to retire
    assert '"retire": []' in capsys.readouterr().out
