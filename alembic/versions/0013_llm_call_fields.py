"""llm_call_logs + llm_traces: why a reply stopped, starved draws, role/retries/fallback/ttft, unknown cost (§17.2236–2240)

Revision ID: 0013_llm_call_fields
Revises: 0012_assist_step_goal_ledger
Create Date: 2026-12-06

* ``llm_call_logs.done_reason`` / ``starved`` — the provider's stop reason and whether the draw spent its whole
  budget with nothing usable. The think-off / cut-budget policy (app/utils/think_policy.py) reads its window back
  from them after a restart, per call site; before, it lived in process memory and was forgotten on every deploy.
* ``llm_call_logs.cost_usd`` drops NOT NULL: a hosted model with no known rate records NULL (unknown), not $0.
* ``llm_traces.role / retries / fallback_used / done_reason / ttft_ms`` — a trace did not say which role asked,
  whether it was retried or answered by the fallback, why it stopped, or how long the first token took.
"""
from __future__ import annotations

from alembic import op

revision = "0013_llm_call_fields"
down_revision = "0012_assist_step_goal_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE llm_call_logs ADD COLUMN IF NOT EXISTS done_reason TEXT")
    op.execute("ALTER TABLE llm_call_logs ADD COLUMN IF NOT EXISTS starved BOOLEAN NOT NULL DEFAULT false")
    op.execute("ALTER TABLE llm_call_logs ALTER COLUMN cost_usd DROP NOT NULL")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_llm_call_logs_cut_draws ON llm_call_logs (created_at) "
        "WHERE starved OR done_reason IN ('length', 'max_tokens')"
    )
    op.execute("ALTER TABLE llm_traces ADD COLUMN IF NOT EXISTS role TEXT")
    op.execute("ALTER TABLE llm_traces ADD COLUMN IF NOT EXISTS retries INTEGER")
    op.execute("ALTER TABLE llm_traces ADD COLUMN IF NOT EXISTS fallback_used BOOLEAN")
    op.execute("ALTER TABLE llm_traces ADD COLUMN IF NOT EXISTS done_reason TEXT")
    op.execute("ALTER TABLE llm_traces ADD COLUMN IF NOT EXISTS ttft_ms INTEGER")


def downgrade() -> None:
    for col in ("ttft_ms", "done_reason", "fallback_used", "retries", "role"):
        op.execute(f"ALTER TABLE llm_traces DROP COLUMN IF EXISTS {col}")
    op.execute("DROP INDEX IF EXISTS ix_llm_call_logs_cut_draws")
    op.execute("UPDATE llm_call_logs SET cost_usd = 0 WHERE cost_usd IS NULL")
    op.execute("ALTER TABLE llm_call_logs ALTER COLUMN cost_usd SET NOT NULL")
    op.execute("ALTER TABLE llm_call_logs DROP COLUMN IF EXISTS starved")
    op.execute("ALTER TABLE llm_call_logs DROP COLUMN IF EXISTS done_reason")
