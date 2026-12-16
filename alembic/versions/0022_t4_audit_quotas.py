"""audit log + per-principal quotas: audit_events, quota_overrides, llm_call_logs.principal (§17.3030–3034)

Revision ID: 0022_t4_audit_quotas
Revises: 0021_t3_oidc_sso
Create Date: 2026-12-16

``audit_events`` is the one append-only record of who did what: every state-changing request (written by
``app.modules.audit.AuditedRoute``) and every domain event a route alone does not show (a key minted by keyctl, an
SSO login, a secret read for a run, a run decision). A trigger refuses every UPDATE, and every DELETE except the
retention sweep's, which sets ``scaffold.audit_sweep`` for its own transaction only (``SET LOCAL``).

``quota_overrides`` holds one principal's limits over the configured defaults (``make quota-set``).

``llm_call_logs.principal`` attributes each model call's cost to a principal: the job's owner when the call ran for a
job, else the caller whose request made it. The daily/monthly spend quotas sum it. Each statement is idempotent and
single.
"""
from __future__ import annotations

from alembic import op

revision = "0022_t4_audit_quotas"
down_revision = "0021_t3_oidc_sso"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS audit_events ("
        " id BIGSERIAL PRIMARY KEY,"
        " at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " action TEXT NOT NULL CHECK (char_length(action) BETWEEN 1 AND 200),"
        " outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'denied', 'refused', 'error')),"
        " actor TEXT,"
        " role TEXT,"
        " key_id INTEGER,"
        " via_service TEXT,"
        " session_ref TEXT,"
        " source_ip TEXT,"
        " method TEXT,"
        " route TEXT,"
        " status_code INTEGER,"
        " target_type TEXT,"
        " target_id TEXT,"
        " request_id TEXT,"
        " detail JSONB NOT NULL DEFAULT '{}'::jsonb)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS audit_events_at_idx ON audit_events (at DESC, id DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS audit_events_actor_idx ON audit_events (actor, at DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS audit_events_action_idx ON audit_events (action, at DESC)")
    op.execute("CREATE INDEX IF NOT EXISTS audit_events_target_idx ON audit_events (target_id) "
               "WHERE target_id IS NOT NULL")
    op.execute(
        "CREATE OR REPLACE FUNCTION audit_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN "
        "IF TG_OP = 'DELETE' AND current_setting('scaffold.audit_sweep', true) = 'on' THEN RETURN OLD; END IF; "
        "RAISE EXCEPTION 'audit_events is append-only (% refused)', TG_OP; "
        "END $$"
    )
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events")
    op.execute(
        "CREATE TRIGGER audit_events_append_only BEFORE UPDATE OR DELETE ON audit_events "
        "FOR EACH ROW EXECUTE FUNCTION audit_events_append_only()"
    )
    op.execute(
        "CREATE TABLE IF NOT EXISTS quota_overrides ("
        " identity TEXT PRIMARY KEY CHECK (char_length(identity) BETWEEN 1 AND 200),"
        " limits JSONB NOT NULL DEFAULT '{}'::jsonb,"
        " updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " updated_by TEXT)"
    )
    op.execute("ALTER TABLE llm_call_logs ADD COLUMN IF NOT EXISTS principal TEXT")
    op.execute("CREATE INDEX IF NOT EXISTS llm_call_logs_principal_idx ON llm_call_logs (principal, created_at) "
               "WHERE principal IS NOT NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS llm_call_logs_principal_idx")
    op.execute("ALTER TABLE llm_call_logs DROP COLUMN IF EXISTS principal")
    op.execute("DROP TABLE IF EXISTS quota_overrides")
    op.execute("DROP TRIGGER IF EXISTS audit_events_append_only ON audit_events")
    op.execute("DROP FUNCTION IF EXISTS audit_events_append_only()")
    op.execute("DROP TABLE IF EXISTS audit_events")
