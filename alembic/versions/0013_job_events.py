"""job_events: every job and node status change, with its reason (§17.2206–2209)

Revision ID: 0013_job_events
Revises: 0012_assist_step_goal_ledger
Create Date: 2026-12-06

A job's history was its log lines: `job_state.transition` logged from/to/reason and
persisted nothing, so "why did this job stop" was answerable only while the log
lasted (the 2026-12-05 research found job transitions unpersisted, and all 8
cancelled jobs on the laptop with no reason anywhere). 80 of 166 skipped nodes
carried no word on why.

* `jobs.status_reason` / `dag_nodes.status_reason` — why the row has its status, written
  by the same statement that moves it. `superseded_by` names what replaced it (a job
  id, or the node key(s) that took a node's place).
* A BEFORE trigger scopes both to the change that wrote them: a status change whose
  statement did not write a new reason gets NULL, never the reason of an earlier
  change. A node moved to `skipped` with no reason is labelled as such — the gap is
  visible in the row, not hidden (the code gate is tests/test_job_events_17_2206.py).
  A job moved to failed/blocked/cancelled by a raw writer that gave no reason takes
  its `error_summary` (§17.2108: for those statuses it IS the reason).
* An AFTER trigger appends one `job_events` row per change (job insert included),
  for EVERY writer — `transition()`, the raw sites the ratchet still allows, SQL by
  hand — because the record lives in the table, not in one caller.
* `dag_nodes.planned_outputs` — the planner's own `outputs` for the step, which were
  normalized and then dropped at insert (§17.2209).
"""
from __future__ import annotations

from alembic import op

revision = "0013_job_events"
down_revision = "0012_assist_step_goal_ledger"
branch_labels = None
depends_on = None

#: the label a node skipped without a reason carries (app.modules.job_state.UNRECORDED_SKIP_REASON)
UNRECORDED = "skipped with no reason recorded by the writer"


def upgrade() -> None:
    op.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS status_reason TEXT, "
               "ADD COLUMN IF NOT EXISTS superseded_by TEXT")
    op.execute("ALTER TABLE dag_nodes ADD COLUMN IF NOT EXISTS status_reason TEXT, "
               "ADD COLUMN IF NOT EXISTS superseded_by TEXT, ADD COLUMN IF NOT EXISTS planned_outputs JSONB")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS job_events (
            id            BIGSERIAL PRIMARY KEY,
            job_id        UUID NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            node_key      TEXT,
            from_status   TEXT,
            to_status     TEXT NOT NULL,
            reason        TEXT,
            superseded_by TEXT,
            at            TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_job_events_job_at ON job_events (job_id, at)")
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION scaffold_scope_status_reason() RETURNS trigger
        LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NEW.status_reason IS NOT DISTINCT FROM OLD.status_reason THEN
                NEW.status_reason := NULL;
            END IF;
            IF NEW.superseded_by IS NOT DISTINCT FROM OLD.superseded_by THEN
                NEW.superseded_by := NULL;
            END IF;
            IF TG_TABLE_NAME = 'dag_nodes' THEN
                IF NEW.status = 'skipped' AND COALESCE(NEW.status_reason, '') = '' THEN
                    NEW.status_reason := '{UNRECORDED}';
                END IF;
            ELSIF NEW.status_reason IS NULL AND NEW.status IN ('failed', 'blocked', 'cancelled') THEN
                -- §17.2108: for exactly these statuses error_summary IS the reason the job stands there
                NEW.status_reason := NEW.error_summary;
            END IF;
            RETURN NEW;
        END
        $fn$
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION scaffold_record_status_event() RETURNS trigger
        LANGUAGE plpgsql AS $fn$
        BEGIN
            IF TG_TABLE_NAME = 'jobs' AND TG_OP = 'INSERT' THEN
                INSERT INTO job_events (job_id, node_key, from_status, to_status, reason, superseded_by)
                VALUES (NEW.id, NULL, NULL, NEW.status, COALESCE(NEW.status_reason, 'created'), NEW.superseded_by);
            ELSIF TG_TABLE_NAME = 'jobs' THEN
                INSERT INTO job_events (job_id, node_key, from_status, to_status, reason, superseded_by)
                VALUES (NEW.id, NULL, OLD.status, NEW.status, NEW.status_reason, NEW.superseded_by);
            ELSE
                INSERT INTO job_events (job_id, node_key, from_status, to_status, reason, superseded_by)
                VALUES (NEW.job_id, NEW.node_key, OLD.status, NEW.status, NEW.status_reason, NEW.superseded_by);
            END IF;
            RETURN NULL;
        END
        $fn$
        """
    )
    for table in ("jobs", "dag_nodes"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_scope_status_reason ON {table}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_scope_status_reason BEFORE UPDATE OF status ON {table} "
            "FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) "
            "EXECUTE FUNCTION scaffold_scope_status_reason()"
        )
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_status_event ON {table}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_status_event AFTER UPDATE OF status ON {table} "
            "FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) "
            "EXECUTE FUNCTION scaffold_record_status_event()"
        )
    op.execute("DROP TRIGGER IF EXISTS trg_jobs_created_event ON jobs")
    op.execute("CREATE TRIGGER trg_jobs_created_event AFTER INSERT ON jobs "
               "FOR EACH ROW EXECUTE FUNCTION scaffold_record_status_event()")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_jobs_created_event ON jobs")
    for table in ("jobs", "dag_nodes"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_status_event ON {table}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_scope_status_reason ON {table}")
    op.execute("DROP FUNCTION IF EXISTS scaffold_record_status_event()")
    op.execute("DROP FUNCTION IF EXISTS scaffold_scope_status_reason()")
    op.execute("DROP TABLE IF EXISTS job_events")
    op.execute("ALTER TABLE dag_nodes DROP COLUMN IF EXISTS planned_outputs, DROP COLUMN IF EXISTS superseded_by, "
               "DROP COLUMN IF EXISTS status_reason")
    op.execute("ALTER TABLE jobs DROP COLUMN IF EXISTS superseded_by, DROP COLUMN IF EXISTS status_reason")
