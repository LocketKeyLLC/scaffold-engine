"""Open WebUI's own engine key in shared mode: a second engine-managed key kind, ``owui-shared`` (§17.3230)

Revision ID: 0025_owui_shared_key
Revises: 0024_ux_identity
Create Date: 2026-12-19

Before, the Open WebUI pipelines reached the engine with the MASTER key (SCAFFOLD_API_KEY in the pipelines container
and in every pipelines/<name>/valves.json) whenever per-person workspaces were off. Now the engine mints the pipelines
their own revocable key for shared mode too and hands it out from ``GET /frontdoor/owui/credential``, the same way it
hands out the per-user key (app/modules/frontdoor.py). This widens ``api_keys.managed`` to the new kind and makes the
database itself refuse a shared key that may act for users (only the per-user key ever does). The partial unique
index from 0024 already keeps one live key per kind. Each statement is idempotent and single.
"""
from __future__ import annotations

from alembic import op

revision = "0025_owui_shared_key"
down_revision = "0024_ux_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_managed_check")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_managed_check"
        " CHECK (managed IS NULL OR managed IN ('owui-frontdoor', 'owui-shared'))"
    )
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_owui_shared_never_acts_for_users")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_owui_shared_never_acts_for_users"
        " CHECK (managed IS DISTINCT FROM 'owui-shared' OR NOT acts_for_users)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_owui_shared_never_acts_for_users")
    op.execute("DELETE FROM api_keys WHERE managed = 'owui-shared'")
    op.execute("ALTER TABLE api_keys DROP CONSTRAINT IF EXISTS api_keys_managed_check")
    op.execute(
        "ALTER TABLE api_keys ADD CONSTRAINT api_keys_managed_check"
        " CHECK (managed IS NULL OR managed IN ('owui-frontdoor'))"
    )
