"""Idempotency: requests.idempotency_key and requests.payload_hash (ADR 0002).

A key is unique per tenant (not per period). `payload_hash` is the SHA-256 (64 lowercase hex
characters) of the validated request; it is stored instead of the request itself. Both columns
are set together or both are NULL, and NULL keys never conflict.

Grants: none needed. The runtime role already has table-level SELECT and INSERT, which cover
new columns, and UPDATE is granted per column in 0003, so it has NO UPDATE on these two.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-28
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE llm_gateway.requests
            ADD COLUMN idempotency_key text,
            ADD COLUMN payload_hash    text,
            -- printable ASCII without spaces, 1-128 characters (docs/api/v1.md)
            ADD CONSTRAINT requests_idempotency_key_format
                CHECK (idempotency_key ~ '^[!-~]{1,128}$'),
            ADD CONSTRAINT requests_payload_hash_format
                CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
            -- a key without a hash (or a hash without a key) is meaningless
            ADD CONSTRAINT requests_idempotency_pair
                CHECK ((idempotency_key IS NULL) = (payload_hash IS NULL)),
            ADD CONSTRAINT requests_tenant_idempotency_key
                UNIQUE (tenant_id, idempotency_key)
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE llm_gateway.requests
            DROP CONSTRAINT requests_tenant_idempotency_key,
            DROP CONSTRAINT requests_idempotency_pair,
            DROP CONSTRAINT requests_payload_hash_format,
            DROP CONSTRAINT requests_idempotency_key_format,
            DROP COLUMN payload_hash,
            DROP COLUMN idempotency_key
        """
    )
