"""model_change_sets: who changed which model roles, with each key's before and after (§17.2920)

Revision ID: 0019_g6_undo_model_change_sets
Revises: 0018_g5_idem_idempotency_keys
Create Date: 2026-12-14

Every write to the per-role model overrides (``model_overrides``: a role's model and provider pin) goes through
``app.modules.model_overrides.apply_model_changes``, which records one row here per change: the principal, the
scope (role / roles-reset / proposal / profile / profile-off / undo) and, for each role it changed, the row before
and after (``null`` = no override). ``POST /models/undo`` restores a change-set's "before" values only while the
current values still equal its "after" values, and records the undo as a change-set of its own (``undo_of``).
Each statement is idempotent.
"""
from __future__ import annotations

from alembic import op

revision = "0019_g6_undo_model_change_sets"
down_revision = "0018_g5_idem_idempotency_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS model_change_sets ("
        " id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),"
        " actor TEXT NOT NULL CHECK (char_length(actor) BETWEEN 1 AND 200),"
        " scope TEXT NOT NULL CHECK (char_length(scope) BETWEEN 1 AND 100),"
        " changes JSONB NOT NULL,"
        " undo_of UUID REFERENCES model_change_sets(id) ON DELETE SET NULL)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_model_change_sets_actor_created "
               "ON model_change_sets (actor, created_at DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_model_change_sets_created ON model_change_sets (created_at DESC)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_model_change_sets_created")
    op.execute("DROP INDEX IF EXISTS ix_model_change_sets_actor_created")
    op.execute("DROP TABLE IF EXISTS model_change_sets")
