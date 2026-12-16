"""§17.1075 — Alembic wiring: one head, the baseline is empty, the runner runs after the SQL runner."""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_script_directory_loads_with_one_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config(str(ROOT / "alembic.ini")); cfg.set_main_option("script_location", str(ROOT / "alembic"))
    sd = ScriptDirectory.from_config(cfg)
    heads = sd.get_heads()
    assert heads == ["0023_t6_workflow_templates"]    # §17.1463 — bump when a revision is added (0023: §17.3050)
    assert sd.get_revision("0023_t6_workflow_templates").down_revision == "0022_t4_audit_quotas"
    assert sd.get_revision("0022_t4_audit_quotas").down_revision == "0021_t3_oidc_sso"
    assert sd.get_revision("0020_g10_on_behalf_of").down_revision == "0019_g6_undo_model_change_sets"
    assert sd.get_revision("0019_g6_undo_model_change_sets").down_revision == "0018_g5_idem_idempotency_keys"
    assert sd.get_revision("0018_g5_idem_idempotency_keys").down_revision == "0017_g4_tls_runner_fingerprint"
    assert sd.get_revision("0017_g4_tls_runner_fingerprint").down_revision == "0016_fh_signal_ingested_item_idx"
    assert sd.get_revision("0016_fh_signal_ingested_item_idx").down_revision == "0015_ff_spec_confirmations"
    assert sd.get_revision("0015_ff_spec_confirmations").down_revision == "0014_llm_call_fields"
    assert sd.get_revision("0014_llm_call_fields").down_revision == "0013_job_events"
    assert sd.get_revision("0013_job_events").down_revision == "0012_assist_step_goal_ledger"
    assert sd.get_revision("0012_assist_step_goal_ledger").down_revision == "0011_one_running_turn"
    assert sd.get_revision("0011_one_running_turn").down_revision == "0010_paper_audit_trail"
    assert sd.get_revision("0010_paper_audit_trail").down_revision == "0009_runner_secrets_for_operator"
    assert sd.get_revision("0009_runner_secrets_for_operator").down_revision == "0008_refocus_step_sources"
    assert sd.get_revision("0008_refocus_step_sources").down_revision == "0007_assist_step_sources"
    assert sd.get_revision("0007_assist_step_sources").down_revision == "0006_runner_secrets"
    assert sd.get_revision("0002_turn_run_timings").down_revision == "0001_baseline"
    assert sd.get_revision("0003_turn_runs_session_fk").down_revision == "0002_turn_run_timings"
    assert sd.get_revision("0004_llm_call_logs_error").down_revision == "0003_turn_runs_session_fk"
    # alembic_version.version_num is VARCHAR(32): a longer id fails `alembic upgrade head` at startup
    assert all(len(r.revision) <= 32 for r in sd.walk_revisions()), [r.revision for r in sd.walk_revisions() if len(r.revision) > 32]
    base = sd.get_revision("0001_baseline")
    assert base.down_revision is None


def test_startup_runs_alembic_after_the_sql_runner_and_only_if_it_succeeded():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    i_sql = src.index("mig_result = await run_migrations()")
    i_al = src.index("run_alembic_upgrade()")
    assert i_sql < i_al
    assert "if _mig_failure is None:" in src[i_sql:i_al + 200]


def test_three_mount_lists_carry_alembic():
    import pytest
    # Repo-shape check: needs the Dockerfile, the dev compose and the CI workflow
    # all on disk. The container test lane mounts the Dockerfile but NOT the
    # compose files, so skip there — ci-tier-0's mount-parity test covers this.
    needed = [ROOT / "Dockerfile", ROOT / "docker-compose.dev.yml", ROOT / ".github" / "workflows" / "test.yml"]
    if not all(p.exists() for p in needed):
        pytest.skip("repo-shape check — runs where the repo tree is mounted (ci-tier-0's mount-parity test covers it)")
    assert "COPY --chown=root:root alembic/" in (ROOT / "Dockerfile").read_text()
    assert "./alembic:/code/alembic:ro" in (ROOT / "docker-compose.dev.yml").read_text()
    assert '"$PWD/alembic:/code/alembic:ro"' in (ROOT / ".github" / "workflows" / "test.yml").read_text()


def test_env_never_reconfigures_an_already_configured_logging_stack():
    """§17.1075b — fileConfig(alembic.ini) inside the orchestrator disabled every
    `scaffold.*` logger and replaced the JSON root handler: the live service
    logged nothing after startup. env.py must only apply the ini logging when
    no root handler exists (the CLI case)."""
    src = (ROOT / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "not logging.getLogger().handlers" in src
    assert src.index("not logging.getLogger().handlers") < src.index("fileConfig(config.config_file_name)")


def test_turn_runs_session_fk_revision_clears_orphans_then_cascades():
    """§17.1128 — the revision must delete orphans BEFORE adding the FK (or it
    fails on any deployment that already has them) and the FK must cascade."""
    from pathlib import Path
    src = Path("alembic/versions/0003_turn_runs_session_fk.py").read_text()
    assert src.index("DELETE FROM assist_turn_runs") < src.index("ADD CONSTRAINT")
    assert "REFERENCES assist_sessions(id) ON DELETE CASCADE" in src


def test_ci_db_lane_runs_alembic_head_after_the_sql_runner():
    """§17.1184 — the CI Postgres lane applied init.sql + the SQL runner and
    stopped; every Alembic revision was invisible to the DB-backed tests until
    0005 changed a CHECK constraint. The lane must upgrade to head the way the
    lifespan does, and assert the newest revision's effect so a silent skip
    cannot pass."""
    wf = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    i_sql = wf.index("python -m app.migrations && alembic upgrade head")
    i_lane = wf.index("Integration lane (tests/integration/*_db")
    assert i_sql < i_lane, "alembic upgrade head must run before the DB-backed lane"
    assert "LIKE '%awaiting_decision%'" in wf and "RAISE EXCEPTION" in wf
