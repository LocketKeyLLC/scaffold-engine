"""assist_turn_runs: at most ONE running turn per session (§17.2145)

Revision ID: 0011_one_running_turn_per_session
Revises: 0010_paper_audit_trail
Create Date: 2026-12-04

Nothing stopped two turn runs on one session: Stop only detaches the tail,
/run could start a turn while /message's was live, and the SPA and the OWUI
pipeline can both drive one session. `start_turn_run` now refuses a second
start; this partial unique index makes that refusal atomic when two starts
race past the check. Duplicates already 'running' are closed first (all but
the newest per session, the same 'error' + frames shape the zombie sweep
writes) so the index can be built on any deployment.
"""
from __future__ import annotations

from alembic import op

revision = "0011_one_running_turn_per_session"
down_revision = "0010_paper_audit_trail"
branch_labels = None
depends_on = None

INDEX = "uq_assist_turn_runs_one_running"


def upgrade() -> None:
    op.execute(
        """
        UPDATE assist_turn_runs r
           SET status = 'error', finished_at = now(),
               frames = r.frames || '[{"e": "error", "d": {"detail": "Another turn was running on this session; this one was closed."}}, {"e": "assist_turn_done", "d": {"handled": "died"}}]'::jsonb
         WHERE r.status = 'running'
           AND EXISTS (SELECT 1 FROM assist_turn_runs n
                        WHERE n.session_id = r.session_id AND n.status = 'running'
                          AND (n.created_at, n.id::text) > (r.created_at, r.id::text))
        """
    )
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX} "
        "ON assist_turn_runs (session_id) WHERE status = 'running'"
    )


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {INDEX}")
