"""single sign-on: who an OIDC login is, its browser sessions, its in-flight logins (§17.3020)

Revision ID: 0021_t3_oidc_sso
Revises: 0020_g10_on_behalf_of
Create Date: 2026-12-15

``sso_principals`` maps an OpenID Connect subject — the (issuer, subject) pair, never the e-mail — to an engine
principal. A row is written at the first login with role ``user`` and no identity override (the principal is then the
derived ``sso:…`` identity, app/modules/sso.py); only an operator's mapping (``make sso-map``, which stamps
``mapped_at``) gives a subject another identity or the admin role.

``sso_sessions`` is the SPA's server-side session: the cookie carries a random token and the row only its SHA-256
(``token_hash``), with the SHA-256 of the session's CSRF token, an absolute expiry, the last request time (idle
timeout) and ``revoked_at`` (logout, ``make sso-revoke``). ``claim_admin`` records whether the SIGNED id_token met the
operator's optional admin allow-list at login.

``sso_login_states`` holds a started login until its callback: the SHA-256 of ``state``, the ``nonce`` and the PKCE
verifier. The callback consumes its row (DELETE … RETURNING), so a replayed state finds nothing. Each statement is
idempotent and single.
"""
from __future__ import annotations

from alembic import op

revision = "0021_t3_oidc_sso"
down_revision = "0020_g10_on_behalf_of"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS sso_principals ("
        " issuer TEXT NOT NULL CHECK (char_length(issuer) BETWEEN 1 AND 500),"
        " subject TEXT NOT NULL CHECK (char_length(subject) BETWEEN 1 AND 255),"
        " identity TEXT CHECK (identity IS NULL OR char_length(identity) BETWEEN 1 AND 200),"
        " role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),"
        " display_name TEXT,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " last_login_at TIMESTAMPTZ,"
        " mapped_at TIMESTAMPTZ,"
        " PRIMARY KEY (issuer, subject))"
    )
    op.execute(
        "CREATE TABLE IF NOT EXISTS sso_sessions ("
        " token_hash TEXT PRIMARY KEY,"
        " csrf_hash TEXT NOT NULL,"
        " issuer TEXT NOT NULL,"
        " subject TEXT NOT NULL,"
        " claim_admin BOOLEAN NOT NULL DEFAULT false,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " expires_at TIMESTAMPTZ NOT NULL,"
        " revoked_at TIMESTAMPTZ)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS sso_sessions_subject_idx ON sso_sessions (issuer, subject)")
    op.execute(
        "CREATE TABLE IF NOT EXISTS sso_login_states ("
        " state_hash TEXT PRIMARY KEY,"
        " nonce TEXT NOT NULL,"
        " code_verifier TEXT NOT NULL,"
        " return_to TEXT NOT NULL DEFAULT '/ui/',"
        " expires_at TIMESTAMPTZ NOT NULL)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS sso_login_states")
    op.execute("DROP INDEX IF EXISTS sso_sessions_subject_idx")
    op.execute("DROP TABLE IF EXISTS sso_sessions")
    op.execute("DROP TABLE IF EXISTS sso_principals")
