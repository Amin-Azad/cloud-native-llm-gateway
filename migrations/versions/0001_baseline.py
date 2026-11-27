"""Baseline: schema access for the runtime role. No tables yet.

The schema itself, the roles and database-level privileges are created by the bootstrap step
(local: docker/postgres/initdb/01-roles.sh). Everything the migration role can grant on
objects it owns lives in migrations, so it is identical in every environment.

Revision ID: 0001
Revises:
Create Date: 2026-11-26
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA llm_gateway TO llm_gateway_app")
    # Functions created later by the migration role are not executable by PUBLIC by default.
    op.execute(
        "ALTER DEFAULT PRIVILEGES FOR ROLE llm_gateway_migrator "
        "REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
    )


def downgrade() -> None:
    op.execute(
        "ALTER DEFAULT PRIVILEGES FOR ROLE llm_gateway_migrator "
        "GRANT EXECUTE ON FUNCTIONS TO PUBLIC"
    )
    op.execute("REVOKE USAGE ON SCHEMA llm_gateway FROM llm_gateway_app")
