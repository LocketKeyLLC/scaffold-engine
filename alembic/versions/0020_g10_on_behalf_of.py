"""on-behalf-of: a service key may act for its front door's users; who they are (§17.2960)

Revision ID: 0020_g10_on_behalf_of
Revises: 0019_g6_undo_model_change_sets
Create Date: 2026-12-14

``api_keys.acts_for_users`` marks a SERVICE key (the Open WebUI pipelines' key): only such a key's
``X-Scaffold-On-Behalf-Of`` header is honoured (app/modules/on_behalf_of.py). Off for every existing key.

``on_behalf_of_principals`` is the per-front-door user table: one row per (service, external_id) — the service is the
key's owner tag (else ``key:<id>``), the external id the front door's stable user id. A row is written the first time a
user is seen, with role ``user`` and no identity override (the principal is then ``<service>/<external_id>``); only an
operator's explicit row edit (``make key-delegate-map``) gives a user another identity or the admin role. The front
door's own role claim is never read. Each statement is idempotent.
"""
from __future__ import annotations

from alembic import op

revision = "0020_g10_on_behalf_of"
down_revision = "0019_g6_undo_model_change_sets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS acts_for_users BOOLEAN NOT NULL DEFAULT false")
    op.execute(
        "CREATE TABLE IF NOT EXISTS on_behalf_of_principals ("
        " service TEXT NOT NULL CHECK (char_length(service) BETWEEN 1 AND 100),"
        " external_id TEXT NOT NULL CHECK (char_length(external_id) BETWEEN 1 AND 128),"
        " identity TEXT CHECK (identity IS NULL OR char_length(identity) BETWEEN 1 AND 200),"
        " role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),"
        " first_key_id BIGINT,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " mapped_at TIMESTAMPTZ,"
        " PRIMARY KEY (service, external_id))"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS on_behalf_of_principals")
    op.execute("ALTER TABLE api_keys DROP COLUMN IF EXISTS acts_for_users")
