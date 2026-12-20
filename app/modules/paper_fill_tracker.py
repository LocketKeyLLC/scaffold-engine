# app/modules/paper_fill_tracker.py
"""Websocket streaming of fractional-share paper order fills.

Tracks `trade_updates` events from the Alpaca paper stream, parses
`fill` and `partial_fill` envelopes, reconciles out-of-order fills by
`filled_ts`, and writes each fill to the audit trail via
`app.modules.paper_audit_trail_writer.write_fill`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import websockets
from sqlalchemy import text

from app.database import async_session
from app.modules.runner_secrets import values_for
from app.modules.paper_audit_trail_writer import write_fill

logger = logging.getLogger("scaffold")

PAPER_STREAM_URL: str = "wss://paper-api.alpaca.markets/stream"
ALPACA_API_KEY_ID_SECRET_NAME: str = "ALPACA_API_KEY_ID"  # noqa: S105 — the NAME of a secret, not its value
ALPACA_API_SECRET_KEY_SECRET_NAME: str = "ALPACA_API_SECRET_KEY"  # noqa: S105 — the NAME of a secret, not its value
TRADE_UPDATES_STREAM: str = "trade_updates"

MAX_BUFFERED_FILLS: int = 100


@dataclass(frozen=True)
class ParsedFill:
    """A single fill event, normalized for audit-trail writing."""

    execution_id: str
    order_id: str
    side: str
    symbol: str
    qty: Decimal
    price: Decimal
    timestamp: datetime
    filled_at: datetime | None
    #: §17.2166 — the order's cumulative filled quantity as of this event (``order.filled_qty``), when Alpaca sent it
    order_filled_qty: Decimal | None = None


class FillTrackerError(Exception):
    """Raised when the fill tracker cannot continue."""


class FillTrackerAuthError(FillTrackerError):
    """Raised when Alpaca stream credentials are missing or rejected."""


class FillTrackerSecretsMissing(FillTrackerAuthError):
    """§17.2042 — the Alpaca keys are not stored (the lab runs without them; the stream starts once they are)."""


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Unparseable datetime: %r", value)
        return None


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ValueError, TypeError):
        logger.warning("Unparseable decimal: %r", value)
        return None


def parse_envelope(raw: str | bytes) -> dict[str, Any]:
    """Parse a raw websocket message into a dict envelope.

    Raises `json.JSONDecodeError` for malformed messages.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def is_trade_update(envelope: dict[str, Any]) -> bool:
    """Return True if the envelope is a trade_updates stream message."""
    return envelope.get("stream") == TRADE_UPDATES_STREAM


def parse_fill_event(envelope: dict[str, Any]) -> ParsedFill | None:
    """Parse a trade_updates envelope into a ParsedFill.

    Returns None if the event is not a fill or partial_fill.
    Raises ValueError if a fill event is missing required fields.
    """
    data = envelope.get("data")
    if not isinstance(data, dict):
        return None

    event = data.get("event")
    if event not in ("fill", "partial_fill"):
        return None

    execution_id = data.get("execution_id")
    if not execution_id:
        raise ValueError("fill event missing execution_id")

    order = data.get("order")
    if not isinstance(order, dict):
        raise ValueError("fill event missing order dict")

    qty = _parse_decimal(data.get("qty"))
    if qty is None:
        raise ValueError("fill event missing or invalid qty")

    price = _parse_decimal(data.get("price"))
    if price is None:
        raise ValueError("fill event missing or invalid price")

    timestamp = _parse_datetime(data.get("timestamp"))
    if timestamp is None:
        raise ValueError("fill event missing or invalid timestamp")

    side = order.get("side")
    if not side:
        raise ValueError("fill event order missing side")

    symbol = order.get("symbol")
    if not symbol:
        raise ValueError("fill event order missing symbol")

    filled_at = _parse_datetime(order.get("filled_at"))

    return ParsedFill(
        execution_id=execution_id,
        order_id=order.get("id", ""),
        side=side,
        symbol=symbol,
        qty=qty,
        price=price,
        timestamp=timestamp,
        filled_at=filled_at,
        order_filled_qty=_parse_decimal(order.get("filled_qty")),
    )


async def _fill_exists(db: object, execution_id: str) -> bool:
    """Return True if a fill with this execution_id already exists."""
    result = await db.execute(
        text("SELECT 1 FROM fill WHERE fill_id = :execution_id"),
        {"execution_id": execution_id},
    )
    return result.scalar() is not None


async def _broker_order_id_for_execution(
    db: object, order_id: str
) -> int | None:
    """Return the broker_order_id.id for a given Alpaca order id, or None."""
    result = await db.execute(
        text("SELECT id FROM broker_order_id WHERE broker_order_id = :order_id"),
        {"order_id": order_id},
    )
    row = result.first()
    return row.id if row else None


async def _write_fill(db: object, fill: ParsedFill) -> int:
    """Persist a single fill to the audit trail.

    Resolves the broker_order_id.id via the Alpaca order id, then calls
    the upstream `write_fill`. Returns the new fill row id.
    """
    broker_order_id = await _broker_order_id_for_execution(db, fill.order_id)
    if broker_order_id is None:
        raise FillTrackerError(
            f"No broker_order_id row for Alpaca order {fill.order_id}"
        )

    fill_id = await write_fill(
        broker_order_id=broker_order_id,
        fill_id=fill.execution_id,
        side=fill.side,
        quantity=str(fill.qty),
        price=str(fill.price),
        commission="0",
        filled_ts=fill.filled_at or fill.timestamp,
    )
    return fill_id


async def _recorded_for_order(db: object, broker_order_row_id: int) -> tuple[Decimal, Decimal]:
    """(shares, shares x price) already recorded for one broker order."""
    result = await db.execute(
        text("SELECT COALESCE(SUM(quantity), 0), COALESCE(SUM(quantity * price), 0) FROM fill "
             "WHERE broker_order_id = :id"),
        {"id": broker_order_row_id},
    )
    row = result.first()
    return (Decimal(str(row[0])), Decimal(str(row[1]))) if row else (Decimal("0"), Decimal("0"))


async def _flush_buffered(
    db: object,
    buffered: list[ParsedFill],
    seen: set[str],
    last_flushed_ts: datetime | None,
) -> tuple[list[ParsedFill], set[str], datetime | None]:
    """Flush buffered fills in `filled_ts` order; keep the ones that cannot be written yet.

    Returns the remaining (pending) buffer, the updated seen set, and the
    latest `filled_ts` written.

    §17.2166 -- a fill is deduplicated on its own id (``fill_id`` = Alpaca's
    ``execution_id``), never on time. It was dropped as "late" whenever its
    `filled_ts` was at or before the last one written -- and a fill whose
    order row was not committed yet (`write_order` runs after `submit_order`
    returns, so the stream can win) failed to write, stayed buffered, and was
    dropped forever once a later fill moved the watermark. Now a fill that
    cannot be written stays pending and is retried; the watermark only reports
    what was written. A fill already covered by a REST reconciliation (the
    shares recorded for its order reach the order's cumulative ``filled_qty``
    this event reports) is not written twice.
    """
    if not buffered:
        return buffered, seen, last_flushed_ts

    def sort_key(f: ParsedFill) -> datetime:
        return f.filled_at or f.timestamp

    buffered.sort(key=sort_key)

    remaining: list[ParsedFill] = []
    for fill in buffered:
        if fill.execution_id in seen:
            continue
        eff_ts = fill.filled_at or fill.timestamp
        if await _fill_exists(db, fill.execution_id):
            seen.add(fill.execution_id)
            continue
        if fill.order_filled_qty is not None:
            row_id = await _broker_order_id_for_execution(db, fill.order_id)
            if row_id is not None:
                recorded, _ = await _recorded_for_order(db, row_id)
                if recorded >= fill.order_filled_qty:
                    logger.info("Fill %s already covered by the reconciled fills of order %s",
                                fill.execution_id, fill.order_id)
                    seen.add(fill.execution_id)
                    continue
        try:
            await _write_fill(db, fill)
            await db.commit()
            seen.add(fill.execution_id)
            if last_flushed_ts is None or eff_ts > last_flushed_ts:
                last_flushed_ts = eff_ts
        except FillTrackerError as exc:
            logger.info("Fill %s pending (retried): %s", fill.execution_id, exc)
            remaining.append(fill)
    if len(remaining) > MAX_BUFFERED_FILLS:
        dropped = remaining[:-MAX_BUFFERED_FILLS]
        logger.error("paper_fill_tracker: %d pending fills dropped (no order row appeared): %s; the next "
                     "reconnect's REST reconciliation records them", len(dropped),
                     ",".join(f.execution_id for f in dropped))
        remaining = remaining[-MAX_BUFFERED_FILLS:]
    return remaining, seen, last_flushed_ts


#: §17.2166 — how often a pending fill is retried while the stream is quiet, and how far back a reconnect reconciles
RETRY_PENDING_SECONDS: float = 2.0
RECONCILE_LOOKBACK_DAYS: int = 7


async def reconcile_fills(client: Any = None) -> int:
    """§17.2166 — on (re)connect: what each recent order filled, per Alpaca's REST order, against what the fill table
    holds. Alpaca's stream does not replay what was sent while the tracker was away, so a gap is written as one fill
    (``fill_id`` ``rest:<order id>:<cumulative filled qty>``, at the price that makes the order's recorded average
    Alpaca's ``filled_avg_price``). Returns the number of fills written."""
    from app.modules.paper_alpaca_paper_client import AlpacaPaperClient

    async with async_session() as db:
        rows = (await db.execute(text(
            "SELECT id, broker_order_id FROM broker_order_id "
            "WHERE submitted_ts >= now() - make_interval(days => :d)"),
            {"d": RECONCILE_LOOKBACK_DAYS})).fetchall()
    if not rows:
        return 0
    own = client is None
    client = client or AlpacaPaperClient()
    written = 0
    try:
        for row_id, alpaca_id in rows:
            order = await client.get_order(alpaca_id)
            filled = Decimal(str(order.filled_qty or 0))
            if filled <= 0 or order.filled_avg_price is None:
                continue
            async with async_session() as db:
                recorded_qty, recorded_value = await _recorded_for_order(db, row_id)
                gap = filled - recorded_qty
                if gap <= 0:
                    continue
                fill_id = f"rest:{alpaca_id}:{filled}"
                if await _fill_exists(db, fill_id):
                    continue
            price = (Decimal(str(order.filled_avg_price)) * filled - recorded_value) / gap
            await write_fill(
                broker_order_id=row_id, fill_id=fill_id, side=order.side, quantity=str(gap),
                price=str(price.quantize(Decimal("0.000001"))), commission="0",
                filled_ts=order.filled_at or datetime.now(timezone.utc))
            written += 1
            logger.info('event="paper_fill_reconciled" order=%s shares=%s', alpaca_id, gap)
    finally:
        if own:
            await client.close()
    return written


async def _reconcile_quietly() -> None:
    try:
        await reconcile_fills()
    except Exception as exc:  # noqa: BLE001 - reconciliation never stops the stream
        logger.warning("paper_fill_tracker: REST reconciliation failed: %s: %s", type(exc).__name__, exc)


async def track_fills() -> None:
    """Connect to the Alpaca paper stream and track trade_updates fills.

    Authenticates using secrets stored by the operator, subscribes to
    `trade_updates`, parses fill and partial_fill events, dedupes by
    execution_id, buffers out-of-order fills, and writes each fill to
    the audit trail with a commit after every insert.

    Runs until the websocket closes or an unrecoverable error occurs.
    """
    async with async_session() as db:
        secrets = await values_for(
            db,
            [ALPACA_API_KEY_ID_SECRET_NAME, ALPACA_API_SECRET_KEY_SECRET_NAME],
        )
        api_key_id = secrets.get(ALPACA_API_KEY_ID_SECRET_NAME)
        secret_key = secrets.get(ALPACA_API_SECRET_KEY_SECRET_NAME)
        if not api_key_id or not secret_key:
            raise FillTrackerSecretsMissing(
                "Alpaca stream secrets not configured; store "
                "ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY"
            )

    auth_payload = json.dumps(
        {
            "action": "auth",
            "key": api_key_id,
            "secret": secret_key,
        }
    )
    listen_payload = json.dumps(
        {"action": "listen", "data": {"streams": [TRADE_UPDATES_STREAM]}}
    )

    buffered: list[ParsedFill] = []
    seen: set[str] = set()
    last_flushed_ts: datetime | None = None
    next_message: asyncio.Future | None = None

    try:
        async with websockets.connect(PAPER_STREAM_URL) as ws:
            await ws.send(auth_payload)
            auth_response = await ws.recv()
            auth_env = parse_envelope(auth_response)
            if auth_env.get("stream") != "authorization":
                raise FillTrackerAuthError(
                    f"Unexpected auth response: {auth_response[:200]}"
                )
            if auth_env.get("data", {}).get("status") != "authorized":
                raise FillTrackerAuthError(
                    f"Alpaca stream auth failed: {auth_response[:200]}"
                )

            await ws.send(listen_payload)
            # Alpaca sends a listening confirmation; consume it.
            try:
                listen_response = await asyncio.wait_for(ws.recv(), timeout=10)
                listen_env = parse_envelope(listen_response)
                if listen_env.get("stream") != "listening":
                    logger.warning(
                        "Unexpected listening response: %s",
                        listen_response[:200],
                    )
            except asyncio.TimeoutError:
                logger.warning("No listening confirmation within 10s")

            # §17.2166 -- what filled while the stream was away is read over REST, once per connection
            await _reconcile_quietly()

            # §17.2166 -- while a fill is pending (its order row not committed yet), it is retried every
            # RETRY_PENDING_SECONDS even if the stream stays quiet. The wait never cancels the read in flight.
            messages = ws.__aiter__()
            while True:
                if next_message is None:
                    next_message = asyncio.ensure_future(messages.__anext__())
                done, _ = await asyncio.wait({next_message}, timeout=RETRY_PENDING_SECONDS if buffered else None)
                if not done:
                    async with async_session() as db:
                        buffered, seen, last_flushed_ts = await _flush_buffered(
                            db, buffered, seen, last_flushed_ts
                        )
                    continue
                try:
                    raw_message = next_message.result()
                except StopAsyncIteration:
                    break
                finally:
                    next_message = None
                try:
                    envelope = parse_envelope(raw_message)
                except json.JSONDecodeError:
                    logger.warning("Malformed websocket message: %r", raw_message)
                    continue

                if not is_trade_update(envelope):
                    continue

                try:
                    fill = parse_fill_event(envelope)
                except ValueError as exc:
                    logger.warning("Skipping malformed fill event: %s", exc)
                    continue

                if fill is None:
                    continue

                if fill.execution_id in seen:
                    logger.debug(
                        "Duplicate fill %s ignored", fill.execution_id
                    )
                    continue

                buffered.append(fill)

                if len(buffered) >= MAX_BUFFERED_FILLS:
                    async with async_session() as db:
                        buffered, seen, last_flushed_ts = await _flush_buffered(
                            db, buffered, seen, last_flushed_ts
                        )
                    continue

                async with async_session() as db:
                    buffered, seen, last_flushed_ts = await _flush_buffered(
                        db, buffered, seen, last_flushed_ts
                    )
    except websockets.ConnectionClosed:
        logger.info("Alpaca paper stream connection closed")
    except FillTrackerAuthError:
        raise
    except Exception:
        logger.exception("Unexpected error in fill tracker")
        raise
    finally:
        if next_message is not None and not next_message.done():
            next_message.cancel()
        if buffered:
            async with async_session() as db:
                buffered, seen, last_flushed_ts = await _flush_buffered(
                    db, buffered, seen, last_flushed_ts
                )


#: §17.2042 — how often the supervisor re-reads the stored keys while they are missing, and the ceiling of its backoff
#: after a rejected key or an unexpected error. A stream that closed normally is reconnected after RECONNECT_SECONDS.
SECRETS_POLL_SECONDS: float = 300.0
MAX_BACKOFF_SECONDS: float = 300.0
RECONNECT_SECONDS: float = 5.0


async def run_fill_tracker() -> None:
    """§17.2042 — keep `track_fills` running for the life of the engine; never let it die unobserved.

    The lab's entry starts this as a background task nobody awaits. Started on `track_fills` itself, a lab without
    Alpaca keys raised `FillTrackerAuthError` at once ("Task exception was never retrieved" in the log) and the
    stream stayed dead after the operator stored the keys, until the engine restarted. Here: missing keys are logged
    once and re-read every SECRETS_POLL_SECONDS, so storing them starts the stream; a rejected key or any other error
    is logged and retried with a backoff; a stream that closed is reconnected. Cancellation ends it.
    """
    backoff = RECONNECT_SECONDS
    missing_logged = False
    while True:
        try:
            await track_fills()
        except FillTrackerSecretsMissing:
            if not missing_logged:
                logger.warning("paper_fill_tracker_unavailable: %s and %s are not stored; the fill stream starts "
                               "when they are (re-read every %ss)", ALPACA_API_KEY_ID_SECRET_NAME,
                               ALPACA_API_SECRET_KEY_SECRET_NAME, int(SECRETS_POLL_SECONDS))
                missing_logged = True
            await asyncio.sleep(SECRETS_POLL_SECONDS)
            continue
        except FillTrackerAuthError as exc:
            logger.error("paper_fill_tracker_auth_failed: %s (retry in %ss)", exc, int(backoff))
        except Exception as exc:
            logger.error("paper_fill_tracker_failed: %r (retry in %ss)", exc, int(backoff))
        else:
            missing_logged = False
            backoff = RECONNECT_SECONDS
            logger.info("paper_fill_tracker_reconnecting in %ss", int(RECONNECT_SECONDS))
            await asyncio.sleep(RECONNECT_SECONDS)
            continue
        missing_logged = False
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
