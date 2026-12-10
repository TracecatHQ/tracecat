"""Add running LLM usage totals to agent sessions, catalog pricing and the usage ledger.

Expand-only: new NOT NULL columns on ``agent_session`` carry a server default of
0, and ``agent_catalog_pricing``, ``agent_usage`` and
``agent_usage_rollup_cursor`` are new tables, so the previous app version keeps
reading and writing existing tables unchanged.

``agent_usage`` holds one row per completed LLM call. It is partitioned by
month on ``created_at``, like ``table_row_change``: this revision creates a
DEFAULT partition and the partitions for the current month and the next three,
and the background worker calls ``maintain_agent_usage_partitions`` once a day
to stay ahead and to drop months past retention. Each partition gets the
parent's org-with-optional-workspace policy, so a query naming a partition
directly cannot read around it. The only foreign key is to ``organization``
with ON DELETE CASCADE; session, user and preset identifiers are copied without
one so usage outlives their deletes. The background worker adds each row to
its session's running totals once, tracking how far it got
in the one-row ``agent_usage_rollup_cursor``.

The maintenance function is SECURITY DEFINER because creating or dropping a
partition needs to own the parent. Only the owner keyring and the app role
(granted by ``tracecat db roles``) may execute it, since it drops usage.

Revision ID: c4e7a2d91b05
Revises: cf7e138f8f96
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_agent_catalog_pricing_table_rls,
    disable_org_optional_workspace_table_rls,
    enable_agent_catalog_pricing_table_rls,
    enable_org_optional_workspace_table_rls,
)

revision: str = "c4e7a2d91b05"
down_revision: str | None = "cf7e138f8f96"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COUNT_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "unpriced_call_count",
)


# tests/conftest.py installs the SQL below on the test schema, so keep it
# standalone. The policy matches tenant_rls.enable_org_optional_workspace_table_rls.
_POLICY_CHECK = (
    "current_setting('app.rls_bypass', true) = 'on' OR ("
    "organization_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid "
    "AND (workspace_id IS NULL "
    "OR workspace_id = NULLIF(current_setting('app.current_workspace_id', true), '')::uuid "
    "OR NULLIF(current_setting('app.current_workspace_id', true), '')::uuid IS NULL))"
)

PARTITION_FUNCTION_SQL = f"""
    CREATE OR REPLACE FUNCTION public.maintain_agent_usage_partitions(
        months_ahead integer,
        retention_days integer
    )
    RETURNS text[]
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '5s'
    AS $$
    DECLARE
        policy_check constant text := $check${_POLICY_CHECK}$check$;
        this_month constant date := date_trunc('month', now() AT TIME ZONE 'UTC')::date;
        month_start date;
        lower_bound timestamptz;
        upper_bound timestamptz;
        partition_name text;
        cutoff timestamptz;
        stale text;
        rolled_up_seq bigint;
        pending boolean;
        kept text[] := '{{}}';
    BEGIN
        -- Guard the arguments: a bad retention would drop recent usage.
        IF months_ahead IS NULL OR months_ahead < 0 OR months_ahead > 24 THEN
            RAISE EXCEPTION 'months_ahead must be between 0 and 24, got %', months_ahead;
        END IF;
        IF retention_days < 1 THEN
            RAISE EXCEPTION 'retention_days must be at least 1, got %', retention_days;
        END IF;

        -- One maintainer at a time; the next finds the work done.
        PERFORM pg_advisory_xact_lock(
            hashtextextended('tracecat.agent_usage_partitions', 0)
        );

        FOR i IN 0..months_ahead LOOP
            month_start := (this_month + make_interval(months => i))::date;
            partition_name := 'agent_usage_p' || to_char(month_start, 'YYYYMM');
            CONTINUE WHEN to_regclass('public.' || partition_name) IS NOT NULL;
            lower_bound := month_start::timestamp AT TIME ZONE 'UTC';
            upper_bound := (month_start + interval '1 month') AT TIME ZONE 'UTC';

            -- Rows the default partition caught for this month move into the
            -- new one, which is attached once the default holds none of them.
            -- The lock keeps new rows out of the default meanwhile.
            LOCK TABLE public.agent_usage_default IN ACCESS EXCLUSIVE MODE;
            EXECUTE format(
                'CREATE TABLE public.%I (LIKE public.agent_usage '
                'INCLUDING DEFAULTS INCLUDING CONSTRAINTS)',
                partition_name
            );
            EXECUTE format(
                'WITH moved AS (DELETE FROM public.agent_usage_default '
                'WHERE created_at >= $1 AND created_at < $2 RETURNING *) '
                'INSERT INTO public.%I SELECT * FROM moved',
                partition_name
            ) USING lower_bound, upper_bound;
            EXECUTE format(
                'ALTER TABLE public.agent_usage ATTACH PARTITION public.%I '
                'FOR VALUES FROM (%L) TO (%L)',
                partition_name, lower_bound, upper_bound
            );
            EXECUTE format(
                'ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', partition_name
            );
            EXECUTE format(
                'CREATE POLICY rls_policy_agent_usage ON public.%I '
                'FOR ALL USING (%s) WITH CHECK (%s)',
                partition_name, policy_check, policy_check
            );
        END LOOP;

        IF retention_days IS NULL THEN
            RETURN kept;
        END IF;
        cutoff := now() - make_interval(days => retention_days);
        -- Usage not yet added to session totals stays until the rollup adds it.
        SELECT coalesce(max(rollup.last_seq), 0) INTO rolled_up_seq
        FROM public.agent_usage_rollup_cursor AS rollup;
        -- Drop each month that ended before the cutoff. A busy partition is
        -- skipped quickly and dropped on a later run.
        PERFORM set_config('lock_timeout', '1s', true);
        FOR stale IN
            SELECT child.relname
            FROM pg_catalog.pg_inherits AS link
            JOIN pg_catalog.pg_class AS child ON child.oid = link.inhrelid
            WHERE link.inhparent = 'public.agent_usage'::regclass
              AND child.relname ~ '^agent_usage_p[0-9]{{6}}$'
              AND (to_date(right(child.relname, 6), 'YYYYMM') + interval '1 month')
                  AT TIME ZONE 'UTC' <= cutoff
        LOOP
            EXECUTE format(
                'SELECT EXISTS (SELECT 1 FROM public.%I WHERE seq > $1)', stale
            ) INTO pending USING rolled_up_seq;
            IF pending THEN
                kept := kept || stale;
                CONTINUE;
            END IF;
            BEGIN
                EXECUTE format('DROP TABLE public.%I', stale);
            EXCEPTION WHEN lock_not_available THEN
                RAISE WARNING 'agent_usage: % is busy, dropping it next time', stale;
            END;
        END LOOP;
        DELETE FROM public.agent_usage_default
        WHERE created_at < cutoff AND seq <= rolled_up_seq;
        RETURN kept;
    END;
    $$;
"""

PARTITION_FUNCTION_PRIVILEGES_SQL = """
    REVOKE ALL ON FUNCTION public.maintain_agent_usage_partitions(integer, integer)
        FROM PUBLIC;
    COMMENT ON FUNCTION public.maintain_agent_usage_partitions(integer, integer) IS
        'Runs as its owner to add and drop agent_usage partitions. Keep the '
        'body limited to that.';
"""

DEFAULT_PARTITION_SQL = f"""
    CREATE TABLE IF NOT EXISTS public.agent_usage_default
        PARTITION OF public.agent_usage DEFAULT;
    ALTER TABLE public.agent_usage_default ENABLE ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS rls_policy_agent_usage ON public.agent_usage_default;
    CREATE POLICY rls_policy_agent_usage ON public.agent_usage_default
        FOR ALL USING ({_POLICY_CHECK}) WITH CHECK ({_POLICY_CHECK});
"""

CREATE_PARTITIONS_SQL = "SELECT public.maintain_agent_usage_partitions(3, NULL)"


def _create_agent_usage() -> None:
    op.create_table(
        "agent_usage",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "seq",
            sa.BigInteger(),
            sa.Identity(always=True),
            nullable=False,
        ),
        sa.Column(
            "kind", sa.String(length=32), server_default="llm_call", nullable=False
        ),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("agent_preset_id", sa.UUID(), nullable=True),
        sa.Column("agent_preset_version_id", sa.UUID(), nullable=True),
        sa.Column("entity_type", sa.String(), nullable=True),
        sa.Column("entity_id", sa.UUID(), nullable=True),
        sa.Column("model_provider", sa.String(), nullable=False),
        sa.Column("model_name", sa.String(), nullable=False),
        sa.Column("catalog_id", sa.UUID(), nullable=True),
        sa.Column("service_id", sa.String(length=64), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cache_read_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cache_write_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(precision=20, scale=10), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_usage_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", "created_at", name=op.f("pk_agent_usage")),
        postgresql_partition_by="RANGE (created_at)",
    )
    op.create_index(
        "ix_agent_usage_organization_id_created_at",
        "agent_usage",
        ["organization_id", "created_at"],
    )
    op.create_index("ix_agent_usage_seq", "agent_usage", ["seq"])
    op.execute(enable_org_optional_workspace_table_rls("agent_usage"))
    op.execute(DEFAULT_PARTITION_SQL)
    op.execute(PARTITION_FUNCTION_SQL)
    op.execute(PARTITION_FUNCTION_PRIVILEGES_SQL)
    op.execute(CREATE_PARTITIONS_SQL)
    op.create_table(
        "agent_usage_rollup_cursor",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "id = 1", name=op.f("ck_agent_usage_rollup_cursor_single_row")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_usage_rollup_cursor")),
    )
    op.execute("INSERT INTO agent_usage_rollup_cursor (id) VALUES (1)")


def upgrade() -> None:
    # Each ADD COLUMN takes a brief ACCESS EXCLUSIVE lock; fail fast rather
    # than queue session reads behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for name in _COUNT_COLUMNS:
        op.add_column(
            "agent_session",
            sa.Column(name, sa.BigInteger(), server_default="0", nullable=False),
        )
    op.add_column(
        "agent_session",
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=20, scale=10),
            server_default="0",
            nullable=False,
        ),
    )
    op.create_table(
        "agent_catalog_pricing",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=True),
        sa.Column("catalog_id", sa.UUID(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column(
            "input_cost_per_token",
            sa.Numeric(precision=20, scale=12),
            nullable=False,
        ),
        sa.Column(
            "output_cost_per_token",
            sa.Numeric(precision=20, scale=12),
            nullable=False,
        ),
        sa.Column(
            "cache_read_input_token_cost",
            sa.Numeric(precision=20, scale=12),
            nullable=True,
        ),
        sa.Column(
            "cache_creation_input_token_cost",
            sa.Numeric(precision=20, scale=12),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source = 'list' OR organization_id IS NOT NULL",
            name=op.f("ck_agent_catalog_pricing_customer_requires_org"),
        ),
        sa.CheckConstraint(
            "input_cost_per_token >= 0 AND input_cost_per_token <= 1",
            name=op.f("ck_agent_catalog_pricing_input_range"),
        ),
        sa.CheckConstraint(
            "output_cost_per_token >= 0 AND output_cost_per_token <= 1",
            name=op.f("ck_agent_catalog_pricing_output_range"),
        ),
        sa.CheckConstraint(
            "cache_read_input_token_cost IS NULL OR "
            "(cache_read_input_token_cost >= 0 AND cache_read_input_token_cost <= 1)",
            name=op.f("ck_agent_catalog_pricing_cache_read_range"),
        ),
        sa.CheckConstraint(
            "cache_creation_input_token_cost IS NULL OR "
            "(cache_creation_input_token_cost >= 0 AND cache_creation_input_token_cost <= 1)",
            name=op.f("ck_agent_catalog_pricing_cache_creation_range"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_catalog_pricing_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["catalog_id"],
            ["agent_catalog.id"],
            name=op.f("fk_agent_catalog_pricing_catalog_id_agent_catalog"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_catalog_pricing")),
    )
    op.create_index(
        "uq_agent_catalog_pricing_catalog_org_source",
        "agent_catalog_pricing",
        ["catalog_id", "organization_id", "source"],
        unique=True,
        postgresql_nulls_not_distinct=True,
    )
    op.create_index(
        "ix_agent_catalog_pricing_organization_id_catalog_id",
        "agent_catalog_pricing",
        ["organization_id", "catalog_id"],
        unique=False,
    )
    op.execute(enable_agent_catalog_pricing_table_rls())
    _create_agent_usage()


def downgrade() -> None:
    # Destructive: deletes all recorded usage. Restore a backup to recover it.
    op.drop_table("agent_usage_rollup_cursor")
    op.execute(
        "DROP FUNCTION IF EXISTS public.maintain_agent_usage_partitions(integer, integer)"
    )
    op.execute(disable_org_optional_workspace_table_rls("agent_usage"))
    # Drops every partition with it.
    op.drop_table("agent_usage")
    op.execute(disable_agent_catalog_pricing_table_rls())
    op.drop_index(
        "ix_agent_catalog_pricing_organization_id_catalog_id",
        table_name="agent_catalog_pricing",
    )
    op.drop_index(
        "uq_agent_catalog_pricing_catalog_org_source",
        table_name="agent_catalog_pricing",
    )
    op.drop_table("agent_catalog_pricing")
    op.drop_column("agent_session", "cost_usd")
    for name in reversed(_COUNT_COLUMNS):
        op.drop_column("agent_session", name)
