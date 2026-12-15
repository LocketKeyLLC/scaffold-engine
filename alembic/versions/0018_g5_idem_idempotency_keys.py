"""idempotency_keys: stored responses for the Idempotency-Key header (§17.2910)

Revision ID: 0018_g5_idem_idempotency_keys
Revises: 0017_g4_tls_runner_fingerprint
Create Date: 2026-12-14

POST /ideate, /ideate/start and /assist/{session_id}/submit honour an optional ``Idempotency-Key`` header
(app/modules/idempotency.py). The primary key is the atomic claim (``INSERT … ON CONFLICT``); ``status_code`` is
NULL while the first request runs; ``claim_id`` lets only the claimant finalize or release its claim. Rows older
than 24 h are swept by the reaper. Each statement is idempotent.
"""
from __future__ import annotations

from alembic import op

revision = "0018_g5_idem_idempotency_keys"
down_revision = "0017_g4_tls_runner_fingerprint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS idempotency_keys ("
        " principal TEXT NOT NULL,"
        " route TEXT NOT NULL,"
        " idem_key TEXT NOT NULL CHECK (char_length(idem_key) BETWEEN 1 AND 255),"
        " request_hash TEXT NOT NULL,"
        " claim_id TEXT NOT NULL,"
        " status_code INTEGER,"
        " response_body TEXT,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
        " completed_at TIMESTAMPTZ,"
        " PRIMARY KEY (principal, route, idem_key))"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_idempotency_keys_created_at ON idempotency_keys (created_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_idempotency_keys_created_at")
    op.execute("DROP TABLE IF EXISTS idempotency_keys")
