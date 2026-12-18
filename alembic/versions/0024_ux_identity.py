"""Open WebUI per-user identity from the console: an engine-managed front-door key; front-door users' names (§17.3180)

Revision ID: 0024_ux_identity
Revises: 0023_t6_workflow_templates
Create Date: 2026-12-18

``api_keys.managed`` marks a key the ENGINE mints, rotates and hands out itself (today only ``owui-frontdoor``: the
service key the Open WebUI pipelines collect from ``GET /frontdoor/owui/credential``, app/modules/frontdoor.py).
``api_keys.secret_enc`` holds that one key's raw value encrypted with the engine's secret (app/utils/secrets.py), so
the engine can give it to the pipelines again after a restart; every other key keeps only its hash, as before. At most
one live key per ``managed`` kind (the partial unique index), so a double click cannot leave two.

``on_behalf_of_principals.display_name`` / ``last_seen_at``: the name Open WebUI shows for a user (display only, never
used to decide who someone is) and when they were last seen, so the console's People list can say who is who and the
operator can pick their own account ("This is me"). Each statement is idempotent and single.
"""
from __future__ import annotations

from alembic import op

revision = "0024_ux_identity"
down_revision = "0023_t6_workflow_templates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE api_keys"
        " ADD COLUMN IF NOT EXISTS managed TEXT CHECK (managed IS NULL OR managed IN ('owui-frontdoor')),"
        " ADD COLUMN IF NOT EXISTS secret_enc TEXT"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_api_keys_live_managed ON api_keys (managed)"
        " WHERE managed IS NOT NULL AND revoked_at IS NULL"
    )
    op.execute(
        "ALTER TABLE on_behalf_of_principals"
        " ADD COLUMN IF NOT EXISTS display_name TEXT"
        " CHECK (display_name IS NULL OR char_length(display_name) BETWEEN 1 AND 200),"
        " ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE on_behalf_of_principals DROP COLUMN IF EXISTS last_seen_at, DROP COLUMN IF EXISTS display_name")
    op.execute("DROP INDEX IF EXISTS uq_api_keys_live_managed")
    op.execute("ALTER TABLE api_keys DROP COLUMN IF EXISTS secret_enc, DROP COLUMN IF EXISTS managed")
