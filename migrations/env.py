"""Alembic environment. Migrations are raw SQL and run only as the migration role.

URL source, in order: `config.attributes["url"]` (tests), then LLMGW_MIGRATION_DATABASE_URL.
The URL is never logged or included in error messages.
"""

from __future__ import annotations

import logging
import os

from alembic import context
from sqlalchemy import create_engine, pool, text

SCHEMA = "llm_gateway"
MIGRATION_ROLE = "llm_gateway_migrator"

if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")


def _url() -> str:
    url = context.config.attributes.get("url") or os.environ.get("LLMGW_MIGRATION_DATABASE_URL")
    if not url:
        raise RuntimeError("LLMGW_MIGRATION_DATABASE_URL is not set")
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    raise RuntimeError("LLMGW_MIGRATION_DATABASE_URL must be a postgresql:// URL")


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool, connect_args={"connect_timeout": 5})
    with engine.connect() as connection:
        # Checked first: nothing else runs on a connection with the wrong identity.
        if connection.execute(text("SELECT current_user")).scalar_one() != MIGRATION_ROLE:
            raise RuntimeError(f"migrations must run as {MIGRATION_ROLE}")
        is_superuser = connection.execute(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        ).scalar_one()
        if is_superuser:
            # Objects must be owned by the migration role, never by a superuser.
            raise RuntimeError("refusing to run migrations as a superuser")
        connection.execute(text("SET lock_timeout = '5s'"))
        connection.execute(text(f"SET search_path = {SCHEMA}"))
        connection.commit()
        context.configure(
            connection=connection,
            version_table_schema=SCHEMA,
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("offline (SQL script) mode is not supported")
run_migrations_online()
