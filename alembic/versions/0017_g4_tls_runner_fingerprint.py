"""mcp_servers.tls_fingerprint: the runner's pinned TLS certificate fingerprint (§17.2900)

Revision ID: 0017_g4_tls_runner_fingerprint
Revises: 0016_fh_signal_ingested_item_idx
Create Date: 2026-12-14

The host runner helper (v27) serves HTTPS with a self-signed certificate (`--install --tls`) and prints its SHA-256
fingerprint. The engine pins that fingerprint per registry row (64 lower-case hex, NULL = no pin) and refuses an
https:// runner without one. Not a secret. One idempotent statement.
"""
from __future__ import annotations

from alembic import op

revision = "0017_g4_tls_runner_fingerprint"
down_revision = "0016_fh_signal_ingested_item_idx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE mcp_servers ADD COLUMN IF NOT EXISTS tls_fingerprint TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE mcp_servers DROP COLUMN IF EXISTS tls_fingerprint")
