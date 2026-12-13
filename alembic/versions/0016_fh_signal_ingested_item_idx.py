"""paper lab: index signal(ingested_item_id) and ingested_item(published_ts) (§17.2706)

Revision ID: 0016_fh_signal_ingested_item_idx
Revises: 0015_ff_spec_confirmations
Create Date: 2026-12-12

The daily batch looked up ``signal`` by ``ingested_item_id`` once per item with only ``signal_pkey`` to use (live
2026-12-12: a sequential scan over ~125k rows, 24.8 ms each, ~50k a batch); it now reads every item's signals in one
set query, which still needs the index. ``ingested_item`` was read by ``published_ts`` range with no index on it.
Non-unique: live rows may already hold more than one signal per item. Each statement is single and idempotent.
"""
from __future__ import annotations

from alembic import op

revision = "0016_fh_signal_ingested_item_idx"
down_revision = "0015_ff_spec_confirmations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS ix_signal_ingested_item_id ON signal (ingested_item_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_ingested_item_published_ts ON ingested_item (published_ts)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_ingested_item_published_ts")
    op.execute("DROP INDEX IF EXISTS ix_signal_ingested_item_id")
