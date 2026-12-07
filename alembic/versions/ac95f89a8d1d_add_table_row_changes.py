"""add table row changes

Revision ID: ac95f89a8d1d
Revises: ceeb41d6b3f8
Create Date: 2026-12-06 09:00:00.000000

Additive only. Creates ``table_row_change`` (the history of every workspace
table row write), a function that creates and drops its monthly partitions,
and the ``tables.audit_enabled`` column. Adding a NOT NULL column with a
constant default is a catalog-only change, so it does not rewrite ``tables``.
The previous app version reads none of it and keeps working: its row writes
simply record no history.

``table_row_change`` is partitioned by month on ``created_at``. This revision
creates a DEFAULT partition (a safety net that catches rows when no monthly
partition exists yet) and the partitions for the current month and the next
three. The background worker calls ``maintain_table_row_change_partitions``
once a day to stay three months ahead and to drop months past retention.

Partitions are tables of their own, and the app role holds DML on every table
in ``public``, so each partition gets the same workspace policy as the parent.
Without it, a query naming a partition directly would skip the parent's
policy.

``workspace_id`` references ``workspace`` with ON DELETE CASCADE, like the
other change line tables, so deleting a workspace deletes its row history.
The row lookup index leads with ``workspace_id`` so that cascade, and every
read (all filter by workspace), can use it.

The maintenance function is SECURITY DEFINER: creating or dropping a partition
needs to own the parent, which the app role does not where roles are split.
Only the owner keyring and the app role (granted by ``tracecat db roles``)
may execute it, since it can drop history.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "ac95f89a8d1d"
down_revision: str | None = "ceeb41d6b3f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# tests/conftest.py installs the SQL below on the test schema, so keep it
# standalone. The policy matches tenant_rls.enable_workspace_table_rls.
_POLICY_CHECK = (
    "current_setting('app.rls_bypass', true) = 'on' "
    "OR workspace_id = NULLIF(current_setting('app.current_workspace_id', true), '')::uuid"
)

PARTITION_FUNCTION_SQL = f"""
    CREATE OR REPLACE FUNCTION public.maintain_table_row_change_partitions(
        months_ahead integer,
        retention_days integer
    )
    RETURNS void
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
    BEGIN
        -- Guard the arguments: a bad retention would drop recent history.
        IF months_ahead IS NULL OR months_ahead < 0 OR months_ahead > 24 THEN
            RAISE EXCEPTION 'months_ahead must be between 0 and 24, got %', months_ahead;
        END IF;
        IF retention_days < 1 THEN
            RAISE EXCEPTION 'retention_days must be at least 1, got %', retention_days;
        END IF;

        -- One maintainer at a time; the next finds the work done.
        PERFORM pg_advisory_xact_lock(
            hashtextextended('tracecat.table_row_change_partitions', 0)
        );

        FOR i IN 0..months_ahead LOOP
            month_start := (this_month + make_interval(months => i))::date;
            partition_name := 'table_row_change_p' || to_char(month_start, 'YYYYMM');
            CONTINUE WHEN to_regclass('public.' || partition_name) IS NOT NULL;
            lower_bound := month_start::timestamp AT TIME ZONE 'UTC';
            upper_bound := (month_start + interval '1 month') AT TIME ZONE 'UTC';

            -- Rows the default partition caught for this month move into the
            -- new one, which is attached once the default holds none of them.
            -- The lock keeps new rows out of the default meanwhile.
            LOCK TABLE public.table_row_change_default IN ACCESS EXCLUSIVE MODE;
            EXECUTE format(
                'CREATE TABLE public.%I (LIKE public.table_row_change '
                'INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING COMPRESSION)',
                partition_name
            );
            EXECUTE format(
                'WITH moved AS (DELETE FROM public.table_row_change_default '
                'WHERE created_at >= $1 AND created_at < $2 RETURNING *) '
                'INSERT INTO public.%I SELECT * FROM moved',
                partition_name
            ) USING lower_bound, upper_bound;
            EXECUTE format(
                'ALTER TABLE public.table_row_change ATTACH PARTITION public.%I '
                'FOR VALUES FROM (%L) TO (%L)',
                partition_name, lower_bound, upper_bound
            );
            EXECUTE format(
                'ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', partition_name
            );
            EXECUTE format(
                'CREATE POLICY rls_policy_table_row_change ON public.%I '
                'FOR ALL USING (%s) WITH CHECK (%s)',
                partition_name, policy_check, policy_check
            );
        END LOOP;

        IF retention_days IS NULL THEN
            RETURN;
        END IF;
        cutoff := now() - make_interval(days => retention_days);
        -- Drop each month that ended before the cutoff. A busy partition is
        -- skipped quickly and dropped on a later run.
        PERFORM set_config('lock_timeout', '1s', true);
        FOR stale IN
            SELECT child.relname
            FROM pg_catalog.pg_inherits AS link
            JOIN pg_catalog.pg_class AS child ON child.oid = link.inhrelid
            WHERE link.inhparent = 'public.table_row_change'::regclass
              AND child.relname ~ '^table_row_change_p[0-9]{{6}}$'
              AND (to_date(right(child.relname, 6), 'YYYYMM') + interval '1 month')
                  AT TIME ZONE 'UTC' <= cutoff
        LOOP
            BEGIN
                EXECUTE format('DROP TABLE public.%I', stale);
            EXCEPTION WHEN lock_not_available THEN
                RAISE WARNING 'table_row_change: % is busy, dropping it next time', stale;
            END;
        END LOOP;
        DELETE FROM public.table_row_change_default WHERE created_at < cutoff;
    END;
    $$;
"""

PARTITION_FUNCTION_PRIVILEGES_SQL = """
    REVOKE ALL ON FUNCTION public.maintain_table_row_change_partitions(integer, integer)
        FROM PUBLIC;
    COMMENT ON FUNCTION public.maintain_table_row_change_partitions(integer, integer) IS
        'Runs as its owner to add and drop table_row_change partitions. Keep '
        'the body limited to that.';
"""

DEFAULT_PARTITION_SQL = f"""
    CREATE TABLE IF NOT EXISTS public.table_row_change_default
        PARTITION OF public.table_row_change DEFAULT;
    ALTER TABLE public.table_row_change_default ENABLE ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS rls_policy_table_row_change
        ON public.table_row_change_default;
    CREATE POLICY rls_policy_table_row_change ON public.table_row_change_default
        FOR ALL USING ({_POLICY_CHECK}) WITH CHECK ({_POLICY_CHECK});
"""

CREATE_PARTITIONS_SQL = "SELECT public.maintain_table_row_change_partitions(3, NULL)"

# lz4 needs PostgreSQL 14 built with it; elsewhere the values keep the default.
_COMPRESSION_SQL = """
    DO $$
    BEGIN
        EXECUTE 'ALTER TABLE public.table_row_change '
            'ALTER COLUMN old SET COMPRESSION lz4, '
            'ALTER COLUMN new SET COMPRESSION lz4';
    EXCEPTION WHEN feature_not_supported OR syntax_error THEN
        RAISE NOTICE 'lz4 is unavailable; table_row_change uses the default compression';
    END $$;
"""


def upgrade() -> None:
    op.add_column(
        "tables",
        sa.Column(
            "audit_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.create_table(
        "table_row_change",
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
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("table_id", sa.UUID(), nullable=False),
        sa.Column("row_id", sa.UUID(), nullable=False),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("old", postgresql.JSONB(), nullable=True),
        sa.Column("new", postgresql.JSONB(), nullable=True),
        sa.Column("change_set_id", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "operation IN ('insert', 'update', 'delete')",
            name=op.f("ck_table_row_change_operation"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_table_row_change_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", "created_at", name=op.f("pk_table_row_change")),
        postgresql_partition_by="RANGE (created_at)",
    )
    op.create_index(
        "ix_table_row_change_row",
        "table_row_change",
        ["workspace_id", "table_id", "row_id", "created_at"],
    )
    op.create_index(
        "ix_table_row_change_created_at_brin",
        "table_row_change",
        ["created_at"],
        postgresql_using="brin",
    )
    op.execute(_COMPRESSION_SQL)
    op.execute(enable_workspace_table_rls("table_row_change"))
    op.execute(DEFAULT_PARTITION_SQL)
    op.execute(PARTITION_FUNCTION_SQL)
    op.execute(PARTITION_FUNCTION_PRIVILEGES_SQL)
    op.execute(CREATE_PARTITIONS_SQL)


def downgrade() -> None:
    # Destructive: deletes every table's row history, which no later
    # upgrade can bring back. Back up the database first; restoring that
    # backup is the only way to recover the history.
    op.execute(
        "DROP FUNCTION IF EXISTS "
        "public.maintain_table_row_change_partitions(integer, integer)"
    )
    op.execute(disable_workspace_table_rls("table_row_change"))
    # Drops every partition with it.
    op.drop_table("table_row_change")
    op.drop_column("tables", "audit_enabled")
