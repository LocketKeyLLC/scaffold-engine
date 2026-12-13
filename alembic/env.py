"""§17.1075 — Alembic environment: async engine from settings.database_url.

No autogenerate target metadata (the schema is SQL-first; revisions are
hand-written `op.execute` / `op.create_table` calls). Offline mode renders
SQL to stdout for review.
"""
from __future__ import annotations

import asyncio
import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.config import settings

config = context.config
# The ini's [loggers] block is for the CLI only. Inside the orchestrator the
# unified logging stack (app/logging_config.py) already owns the root handler;
# fileConfig() would disable every existing logger and replace the JSON
# formatter — the live orchestrator logged NOTHING after startup when this ran
# unconditionally (§17.1075b). Apply it only when nothing is configured yet.
if config.config_file_name is not None and not logging.getLogger().handlers:
    fileConfig(config.config_file_name)
config.set_main_option("sqlalchemy.url", settings.database_url)
target_metadata = None


def run_migrations_offline() -> None:
    context.configure(url=settings.database_url, target_metadata=target_metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection) -> None:
    from sqlalchemy import text

    from app.migrations import migration_session_settings
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        for stmt in migration_session_settings():     # §17.2602 — bounded lock wait, unbounded statement time
            connection.execute(text(stmt))
        context.run_migrations()


async def _run_async() -> None:
    connectable = async_engine_from_config(config.get_section(config.config_ini_section, {}),
                                           prefix="sqlalchemy.", poolclass=pool.NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(_run_async())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
