"""workflow templates: a finished run saved as a reusable, versioned plan (§17.3050–3059)

Revision ID: 0023_t6_workflow_templates
Revises: 0022_t4_audit_quotas
Create Date: 2026-12-16

``workflow_templates`` is one named template (owner-scoped; ``shared`` lets every caller read and run it).
``workflow_template_versions`` is its immutable history: each version holds the DAG shape (nodes, edges, tools,
prompt templates), the brief, the declared parameters (typed, with defaults; a secret parameter is a NAME only) and
the provenance (source job, engine commit, model per role). A trigger refuses every UPDATE, so a version is never
rewritten -- a change is a new version. ``workflow_template_runs`` links each job a version started to that version
(the run history reads it with the job's status, duration and attributed LLM cost). Each statement is idempotent and
single.
"""
from __future__ import annotations

from alembic import op

revision = "0023_t6_workflow_templates"
down_revision = "0022_t4_audit_quotas"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS workflow_templates ("
        " id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
        " name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),"
        " description TEXT NOT NULL DEFAULT '',"
        " owner TEXT,"
        " shared BOOLEAN NOT NULL DEFAULT FALSE,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    op.execute("CREATE INDEX IF NOT EXISTS workflow_templates_owner_idx ON workflow_templates (owner, updated_at DESC)")
    op.execute(
        "CREATE TABLE IF NOT EXISTS workflow_template_versions ("
        " id UUID PRIMARY KEY DEFAULT gen_random_uuid(),"
        " template_id UUID NOT NULL REFERENCES workflow_templates(id) ON DELETE CASCADE,"
        " version INTEGER NOT NULL CHECK (version >= 1),"
        " input_text TEXT NOT NULL DEFAULT '',"
        " brief JSONB NOT NULL DEFAULT '{}'::jsonb,"
        " nodes JSONB NOT NULL DEFAULT '[]'::jsonb,"
        " parameters JSONB NOT NULL DEFAULT '[]'::jsonb,"
        " provenance JSONB NOT NULL DEFAULT '{}'::jsonb,"
        " note TEXT NOT NULL DEFAULT '',"
        " created_by TEXT,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
        " UNIQUE (template_id, version))"
    )
    op.execute(
        "CREATE OR REPLACE FUNCTION workflow_template_versions_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'workflow_template_versions is immutable (UPDATE refused): add a new version'; END $$"
    )
    op.execute("DROP TRIGGER IF EXISTS workflow_template_versions_immutable ON workflow_template_versions")
    op.execute(
        "CREATE TRIGGER workflow_template_versions_immutable BEFORE UPDATE ON workflow_template_versions "
        "FOR EACH ROW EXECUTE FUNCTION workflow_template_versions_immutable()"
    )
    op.execute(
        "CREATE TABLE IF NOT EXISTS workflow_template_runs ("
        " job_id UUID PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,"
        " template_id UUID NOT NULL REFERENCES workflow_templates(id) ON DELETE CASCADE,"
        " version_id UUID NOT NULL REFERENCES workflow_template_versions(id) ON DELETE CASCADE,"
        " params JSONB NOT NULL DEFAULT '{}'::jsonb,"
        " created_by TEXT,"
        " created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    op.execute("CREATE INDEX IF NOT EXISTS workflow_template_runs_version_idx "
               "ON workflow_template_runs (version_id, created_at DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS workflow_template_runs")
    op.execute("DROP TRIGGER IF EXISTS workflow_template_versions_immutable ON workflow_template_versions")
    op.execute("DROP FUNCTION IF EXISTS workflow_template_versions_immutable()")
    op.execute("DROP TABLE IF EXISTS workflow_template_versions")
    op.execute("DROP TABLE IF EXISTS workflow_templates")
