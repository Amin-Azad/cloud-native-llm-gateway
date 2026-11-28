"""Spend ledger: budget_periods (one lock row per tenant and month) and requests.

ADR 0002. Money is integer micro-USD in bigint. The runtime role gets SELECT and INSERT, plus
UPDATE on the mutable columns ONLY: it cannot change a request's tenant, prices or estimate,
or a period's limit, and it has no DELETE, TRUNCATE or DDL.

Idempotency columns (idempotency_key, payload_hash and their constraint) are added by the
idempotency migration, not here.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_ID = "'^[a-z0-9][a-z0-9-]{0,62}$'"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE llm_gateway.budget_periods (
            tenant_id              text        NOT NULL,
            period_start           date        NOT NULL,
            budget_limit_micro_usd bigint      NOT NULL,
            reserved_micro_usd     bigint      NOT NULL DEFAULT 0,
            settled_micro_usd      bigint      NOT NULL DEFAULT 0,
            uncertain_micro_usd    bigint      NOT NULL DEFAULT 0,
            created_at             timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, period_start),
            CONSTRAINT budget_periods_tenant_format CHECK (tenant_id ~ {_ID}),
            CONSTRAINT budget_periods_first_of_month CHECK (EXTRACT(day FROM period_start) = 1),
            CONSTRAINT budget_periods_limit_nonneg CHECK (budget_limit_micro_usd >= 0),
            CONSTRAINT budget_periods_reserved_nonneg CHECK (reserved_micro_usd >= 0),
            CONSTRAINT budget_periods_settled_nonneg CHECK (settled_micro_usd >= 0),
            CONSTRAINT budget_periods_uncertain_nonneg CHECK (uncertain_micro_usd >= 0)
            -- No "reserved + settled + uncertain <= limit": over-bound usage may legitimately
            -- push the counters past the limit (ADR 0002), and the write that records it
            -- must not be rejected.
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE llm_gateway.requests (
            id                           uuid        PRIMARY KEY,
            tenant_id                    text        NOT NULL,
            app_id                       text        NOT NULL,
            key_id                       text        NOT NULL REFERENCES llm_gateway.api_keys (key_id),
            model                        text        NOT NULL,
            provider                     text        NOT NULL,
            pricing_version              text        NOT NULL,
            input_price_micro_usd_per_1k bigint      NOT NULL,
            output_price_micro_usd_per_1k bigint     NOT NULL,
            budget_period                date        NOT NULL,
            max_output_tokens            integer     NOT NULL,
            input_bytes                  bigint      NOT NULL,
            state                        text        NOT NULL,
            estimated_micro_usd          bigint      NOT NULL,
            -- Only on 'settled': the real cost, and the usage it was computed from.
            settled_micro_usd            bigint,
            input_tokens                 bigint,
            output_tokens                bigint,
            -- Only on 'unknown': what was booked into the uncertain counter.
            uncertain_micro_usd          bigint,
            -- Over-bound usage reported by the provider (untrusted). A count is NULL if it
            -- does not fit bigint; reported_cost is NULL if it cannot be computed in bigint.
            reported_input_tokens        bigint,
            reported_output_tokens       bigint,
            reported_cost_micro_usd      bigint,
            usage_breach                 text,
            cost_anomaly                 boolean     NOT NULL DEFAULT false,
            worker_id                    text        NOT NULL,
            error_code                   text,
            created_at                   timestamptz NOT NULL DEFAULT now(),
            finished_at                  timestamptz,
            FOREIGN KEY (tenant_id, budget_period)
                REFERENCES llm_gateway.budget_periods (tenant_id, period_start),
            CONSTRAINT requests_tenant_format CHECK (tenant_id ~ {_ID}),
            CONSTRAINT requests_app_format CHECK (app_id ~ {_ID}),
            CONSTRAINT requests_state_valid
                CHECK (state IN ('reserved', 'settled', 'released', 'unknown')),
            CONSTRAINT requests_first_of_month CHECK (EXTRACT(day FROM budget_period) = 1),
            CONSTRAINT requests_amounts_nonneg CHECK (
                input_price_micro_usd_per_1k >= 0 AND output_price_micro_usd_per_1k >= 0
                AND max_output_tokens >= 1 AND input_bytes >= 0 AND estimated_micro_usd >= 0
                AND settled_micro_usd >= 0 AND input_tokens >= 0 AND output_tokens >= 0
                AND uncertain_micro_usd >= 0 AND reported_input_tokens >= 0
                AND reported_output_tokens >= 0 AND reported_cost_micro_usd >= 0
            ),
            CONSTRAINT requests_usage_breach_valid
                CHECK (usage_breach IN ('output_cap', 'input_bound', 'both', 'estimate_exceeded')),
            CONSTRAINT requests_error_code_format CHECK (error_code ~ '^[a-z_]{{1,64}}$'),
            -- Reported usage exists only together with a recorded breach, only on 'unknown'.
            CONSTRAINT requests_reported_needs_breach CHECK (
                (reported_input_tokens IS NULL AND reported_output_tokens IS NULL
                 AND reported_cost_micro_usd IS NULL)
                OR usage_breach IS NOT NULL
            ),
            -- Per-state shape: a state transition cannot leave a half-filled row.
            CONSTRAINT requests_state_shape CHECK (
                CASE state
                  WHEN 'reserved' THEN
                    settled_micro_usd IS NULL AND uncertain_micro_usd IS NULL
                    AND input_tokens IS NULL AND output_tokens IS NULL
                    AND usage_breach IS NULL AND NOT cost_anomaly
                    AND error_code IS NULL AND finished_at IS NULL
                  WHEN 'settled' THEN
                    settled_micro_usd IS NOT NULL AND input_tokens IS NOT NULL
                    AND output_tokens IS NOT NULL AND uncertain_micro_usd IS NULL
                    AND usage_breach IS NULL AND NOT cost_anomaly
                    AND finished_at IS NOT NULL
                  WHEN 'released' THEN
                    settled_micro_usd IS NULL AND uncertain_micro_usd IS NULL
                    AND input_tokens IS NULL AND output_tokens IS NULL
                    AND usage_breach IS NULL AND NOT cost_anomaly
                    AND finished_at IS NOT NULL
                  WHEN 'unknown' THEN
                    settled_micro_usd IS NULL AND input_tokens IS NULL
                    AND output_tokens IS NULL AND uncertain_micro_usd IS NOT NULL
                    AND uncertain_micro_usd >= estimated_micro_usd
                    AND finished_at IS NOT NULL
                END
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX requests_tenant_period_state "
        "ON llm_gateway.requests (tenant_id, budget_period, state)"
    )
    # Unaccounted over-bound spend: the reported cost is unknown or exceeds what was booked.
    # Reserve refuses new requests for such a tenant and period (fail closed).
    op.execute(
        "CREATE INDEX requests_unaccounted_usage ON llm_gateway.requests "
        "(tenant_id, budget_period) WHERE state = 'unknown' AND usage_breach IS NOT NULL "
        "AND (reported_cost_micro_usd IS NULL OR reported_cost_micro_usd > uncertain_micro_usd)"
    )

    op.execute("GRANT SELECT, INSERT ON llm_gateway.budget_periods TO llm_gateway_app")
    op.execute("GRANT SELECT, INSERT ON llm_gateway.requests TO llm_gateway_app")
    op.execute(
        "GRANT UPDATE (reserved_micro_usd, settled_micro_usd, uncertain_micro_usd) "
        "ON llm_gateway.budget_periods TO llm_gateway_app"
    )
    op.execute(
        "GRANT UPDATE (state, settled_micro_usd, input_tokens, output_tokens, "
        "uncertain_micro_usd, reported_input_tokens, reported_output_tokens, "
        "reported_cost_micro_usd, usage_breach, cost_anomaly, error_code, finished_at) "
        "ON llm_gateway.requests TO llm_gateway_app"
    )


def downgrade() -> None:
    op.execute("DROP TABLE llm_gateway.requests")
    op.execute("DROP TABLE llm_gateway.budget_periods")
