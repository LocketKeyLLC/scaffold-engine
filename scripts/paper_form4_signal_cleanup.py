"""scripts/paper_form4_signal_cleanup.py — report (and, with --apply, retire) the ``form4_purchase`` signals the paper
lab wrote for Form 4s that were NOT open-market purchases, and anything proposed from them.

§17.2674 — the signal generator turned every ``sec_edgar`` item (sales, awards, tax withholding, 13F holdings)
into a ``form4_purchase``/long signal without reading ``payload["transaction"]`` (live 2026-12-12: ~305 such rows).
The generator no longer does, and it skips those items, so no NEW proposal comes from them. This finds what is
already recorded: each wrong signal (the item's parsed transaction is not ``is_purchase`` with code ``P``), every
proposal written from one, and whether an order was sent.

The paper audit-trail tables are append-only (a trigger refuses UPDATE and DELETE), so nothing is deleted.
``--apply`` writes, for each proposal from a wrong signal that has no broker order yet, one ``risk_check`` row of
type ``pre_send`` with ``passed = false`` -- the order executor reads that as a terminal refusal and never sends
it (§17.2680). Signal rows stay as the record of what happened. An order already SENT is only reported: closing a
position is the operator's call.

Usage (inside the orchestrator container):
    docker exec -w /code scaffold-orchestrator python scripts/paper_form4_signal_cleanup.py            # dry run
    docker exec -w /code scaffold-orchestrator python scripts/paper_form4_signal_cleanup.py --apply

Exit codes:
  0  nothing to retire, OR --apply wrote the refusals
  1  dry run found proposals to retire (or wrong signals to report)
  3  database error (nothing written)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

SAMPLE = 15
REFUSAL_REASON = ("retired by scripts/paper_form4_signal_cleanup.py (§17.2674): its Form 4 was not an open-market "
                  "purchase (transaction code P)")

#: a form4_purchase signal whose ingested item does not report a code-P purchase (the generator's own rule,
#: paper_signal_generator.form4_purchase, in SQL)
WRONG_SIGNALS_SQL = """
SELECT s.id AS signal_id, s.ticker, i.external_id AS accession,
       i.payload->'transaction'->>'transaction_code' AS code, i.payload->>'form' AS form
FROM signal s JOIN ingested_item i ON i.id = s.ingested_item_id
WHERE s.signal_type = 'form4_purchase'
  AND NOT (COALESCE(i.payload->'transaction'->>'is_purchase', 'false') = 'true'
           AND COALESCE(i.payload->'transaction'->>'transaction_code', '') = 'P'
           AND upper(COALESCE(i.payload->>'form', '')) NOT LIKE '13F%')
ORDER BY s.id
"""

PROPOSALS_SQL = """
SELECT p.id AS proposal_id, p.signal_id, p.ticker, p.side, p.quantity,
       EXISTS (SELECT 1 FROM broker_order_id b WHERE b.proposal_id = p.id) AS sent,
       EXISTS (SELECT 1 FROM risk_check rc WHERE rc.proposal_id = p.id AND rc.check_type = 'pre_send'
               AND NOT rc.passed) AS already_refused
FROM proposal p
WHERE p.signal_id = ANY(:ids)
ORDER BY p.id
"""


def plan(signals: list[dict[str, Any]], proposals: list[dict[str, Any]]) -> dict[str, Any]:
    """What a run finds and what --apply would write (pure: the tests read it)."""
    retire = [p for p in proposals if not p["sent"] and not p["already_refused"]]
    return {
        "wrong_signals": len(signals),
        "by_code": _count(s.get("code") or "none" for s in signals),
        "proposals": len(proposals),
        "sent": [p["proposal_id"] for p in proposals if p["sent"]],
        "retire": [p["proposal_id"] for p in retire],
        "sample": signals[:SAMPLE],
    }


def _count(values) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return out


async def run(apply: bool) -> int:
    from sqlalchemy import text

    from app.database import async_session

    try:
        async with async_session() as db:
            signals = [dict(r) for r in (await db.execute(text(WRONG_SIGNALS_SQL))).mappings().all()]
            ids = [int(s["signal_id"]) for s in signals]
            proposals = ([dict(r) for r in (await db.execute(text(PROPOSALS_SQL), {"ids": ids})).mappings().all()]
                         if ids else [])
            found = plan(signals, proposals)
            print(json.dumps({k: v for k, v in found.items()}, default=str, indent=2))
            if not apply:
                print(f"DRY RUN: {found['wrong_signals']} wrong form4_purchase signals; "
                      f"{len(found['retire'])} unsent proposals would get a pre_send refusal; "
                      f"{len(found['sent'])} already had an order sent (reported only). Re-run with --apply.")
                return 1 if (found["wrong_signals"] or found["retire"]) else 0
            for pid in found["retire"]:
                await db.execute(text(
                    "INSERT INTO risk_check (proposal_id, check_type, passed, reason, metrics) "
                    "VALUES (:p, 'pre_send', false, :r, CAST(:m AS json))"),
                    {"p": pid, "r": REFUSAL_REASON, "m": json.dumps({"cleanup": "paper_form4_signal_cleanup"})})
            await db.commit()
            print(f"APPLIED: {len(found['retire'])} proposals retired with a pre_send refusal.")
            return 0
    except Exception as exc:  # noqa: BLE001 - one line for the operator
        print(f"ERROR: {exc!r} (nothing written)", file=sys.stderr)
        return 3


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write the pre_send refusals (default: dry run)")
    return asyncio.run(run(parser.parse_args().apply))


if __name__ == "__main__":
    sys.exit(main())
