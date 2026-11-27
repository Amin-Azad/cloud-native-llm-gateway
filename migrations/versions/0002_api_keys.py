"""API keys: one row per application credential. Stores a hash, never the key.

The runtime role gets SELECT only. The migration role owns the table and is the only role
that can INSERT (the admin script connects as the migration role). `key_id` is the primary key
so the request ledger can reference it later (ADR 0002).

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-27
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE llm_gateway.api_keys (
            key_id      text        PRIMARY KEY,
            app_id      text        NOT NULL,
            tenant_id   text        NOT NULL,
            secret_hash text        NOT NULL,
            created_at  timestamptz NOT NULL DEFAULT now(),
            revoked_at  timestamptz,
            -- 16 characters of unpadded lowercase base32: contains no '_', so the key
            -- format lgw_<key_id>_<secret> splits unambiguously.
            CONSTRAINT api_keys_key_id_format CHECK (key_id ~ '^[a-z2-7]{16}$'),
            CONSTRAINT api_keys_app_id_format CHECK (app_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
            CONSTRAINT api_keys_tenant_id_format CHECK (tenant_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
            -- Only Argon2id PHC strings; guards against storing a raw secret by mistake.
            CONSTRAINT api_keys_hash_format CHECK (secret_hash LIKE '$argon2id$%')
        )
        """
    )
    op.execute("GRANT SELECT ON llm_gateway.api_keys TO llm_gateway_app")


def downgrade() -> None:
    op.execute("DROP TABLE llm_gateway.api_keys")
