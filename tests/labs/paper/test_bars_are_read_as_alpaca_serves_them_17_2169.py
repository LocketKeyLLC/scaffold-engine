"""§17.2169 — daily bars are asked of Alpaca's multi-symbol endpoint the way it is documented (``symbols``, ``bars``
keyed by symbol, ``next_page_token`` -> ``page_token``), and an empty bar list is no SPY benchmark, not a 0.0 return.

Before: `get_bars` sent ``symbol=`` to ``/v2/stocks/bars`` (which takes ``symbols``) and read ``bars`` as a list, so
the SPY benchmark could never see a bar; `get_spy_benchmark` then reported ``buy_and_hold_return`` 0.0 -- a flat SPY
-- and the metrics row stored 0. The HTTP layer is a stand-in (no network)."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.modules.paper_alpaca_paper_client import PAPER_DATA_URL, AlpacaPaperClient


def _bar(day: int, close: float) -> dict:
    return {"t": f"2026-01-{day:02d}T05:00:00Z", "o": close - 1, "c": close}


@pytest.mark.asyncio
async def test_get_bars_asks_with_symbols_reads_the_symbols_bars_and_every_page():
    client = AlpacaPaperClient()
    pages = [
        {"bars": {"SPY": [_bar(5, 600.0), _bar(6, 601.0)]}, "next_page_token": "p2", "currency": "USD"},
        {"bars": {"SPY": [_bar(7, 603.0)]}, "next_page_token": None, "currency": "USD"},
    ]
    client._request = AsyncMock(side_effect=pages)
    got = await client.get_bars("SPY", start=datetime(2026, 1, 5, tzinfo=timezone.utc))
    assert [b["c"] for b in got] == [600.0, 601.0, 603.0]
    first, second = client._request.await_args_list
    assert first.args == ("GET", "/v2/stocks/bars") and first.kwargs["base"] == PAPER_DATA_URL
    assert first.kwargs["params"]["symbols"] == "SPY" and "symbol" not in first.kwargs["params"]
    assert "page_token" not in first.kwargs["params"] and second.kwargs["params"]["page_token"] == "p2"


@pytest.mark.asyncio
async def test_an_empty_bar_list_is_no_benchmark():
    from app.modules.paper_spy_benchmark_tracker import get_spy_benchmark
    fake = AsyncMock()
    fake.get_bars = AsyncMock(return_value=[])
    with patch("app.modules.paper_spy_benchmark_tracker.AlpacaPaperClient", return_value=fake):
        out = await get_spy_benchmark(datetime(2026, 1, 5, tzinfo=timezone.utc),
                                      datetime(2026, 1, 9, tzinfo=timezone.utc))
    assert out["buy_and_hold_return"] is None and out["sharpe_ratio"] is None and out["num_prices"] == 0
    assert "no price bars" in out["no_data"]


@pytest.mark.asyncio
async def test_bars_reach_the_benchmark():
    from app.modules.paper_spy_benchmark_tracker import get_spy_benchmark
    client = AlpacaPaperClient()
    client._request = AsyncMock(return_value={"bars": {"SPY": [_bar(5, 600.0), _bar(6, 660.0)]},
                                              "next_page_token": None})
    with patch("app.modules.paper_spy_benchmark_tracker.AlpacaPaperClient", return_value=client):
        out = await get_spy_benchmark(datetime(2026, 1, 5, tzinfo=timezone.utc),
                                      datetime(2026, 1, 9, tzinfo=timezone.utc))
    assert out["num_prices"] == 2 and out["buy_and_hold_return"] == pytest.approx(0.1 - 0.0002)
