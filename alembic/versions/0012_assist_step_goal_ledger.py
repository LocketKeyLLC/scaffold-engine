"""assist_steps.goal_ledger: what each paste proved on a multi-goal step (§17.2193)

Revision ID: 0012_assist_step_goal_ledger
Revises: 0011_one_running_turn
Create Date: 2026-12-05

A step with several goals was judged all-or-nothing on every paste, remembering
nothing (T37, 34 submits, 0 accepted). The ledger keeps the step's goals and
which of them a paste has proven, with the quoted proof. Its own column on
purpose: the reopen/unclaim paths reset `evidence_meta`, and a check reopened
after its repair steps must keep what it already proved.
"""
from __future__ import annotations

from alembic import op

revision = "0012_assist_step_goal_ledger"
down_revision = "0011_one_running_turn"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE assist_steps ADD COLUMN IF NOT EXISTS goal_ledger JSONB NOT NULL DEFAULT '{}'::jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE assist_steps DROP COLUMN IF EXISTS goal_ledger")
