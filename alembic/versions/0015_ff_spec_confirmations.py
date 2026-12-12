"""spec_confirmations: who confirmed or unconfirmed a spec, and when (§17.2608)

Revision ID: 0015_ff_spec_confirmations
Revises: 0014_llm_call_fields
Create Date: 2026-12-12

``specs.confirmed_by`` held the literal ``'api_key'`` for every principal and a re-confirm overwrote it, so the
attestation gate a design is built on could not say which operator approved the spec. Each confirm / unconfirm
now appends a row here (in the same statement as the ``specs`` update) with the principal's identity and the
``spec_sha256`` that was attested; ``specs.confirmed_by`` keeps the latest confirmer.
"""
from __future__ import annotations

from alembic import op

revision = "0015_ff_spec_confirmations"
down_revision = "0014_llm_call_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS spec_confirmations ("
        " id BIGSERIAL PRIMARY KEY,"
        " spec_id UUID NOT NULL REFERENCES specs(id) ON DELETE CASCADE,"
        " action TEXT NOT NULL CHECK (action IN ('confirmed', 'unconfirmed')),"
        " by_identity TEXT NOT NULL,"
        " spec_sha256 TEXT,"
        " at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_spec_confirmations_spec_at ON spec_confirmations (spec_id, at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_spec_confirmations_spec_at")
    op.execute("DROP TABLE IF EXISTS spec_confirmations")
