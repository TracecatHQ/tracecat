"""Add trigger_receipt, a bounded replacement for trigger_emission_receipt.

Expand-only. ``trigger_emission_receipt`` grows without bound: it holds one
row per delivered event queue emission and nothing prunes it. This revision
adds ``trigger_receipt`` beside it and changes nothing the previous app
version reads or writes. The event queue relay moves to the new table in a
later release, first writing both tables and then only the new one; the old
table is dropped once no relay version reads it.

``trigger_receipt`` is partitioned by day on ``emitted_at``: when the event
queue wrote the emission, which every retry, takeover and redrive of that
emission carries unchanged. Postgres puts the partition key in the primary
key, so ``(trigger_id, emission_key, emitted_at)`` makes every repeat of an
emission land in the same partition and conflict there, even when it arrives
after midnight. Partitioning on the receipt's own ``created_at`` would put a
retry that crossed midnight in the next day's partition, where it would not
conflict.

There is no DEFAULT partition. A row whose day has no partition fails its
insert instead of being admitted where its earlier receipt cannot be seen.
The background worker calls ``maintain_trigger_receipt_partitions`` once a
day to keep seven days of partitions ahead and to drop days older than the
retention, which the function refuses to set below eight days: the relay
rejects emissions older than seven days, so a dropped day can never hold a
receipt that a delivery still needs.

The row keeps only what dedupe and RLS need, plus ``created_at`` for relay
latency. The composite foreign key to ``trigger`` keeps the workspace
consistent and deletes receipts with their trigger; the primary key leads
with ``trigger_id`` so that cascade uses it. There is no direct foreign key to
``workspace``: workspace deletes already cascade through ``trigger``, and a
second one would need its own index on every partition.

Partitions are tables of their own, and the app role holds DML on every table
in ``public``, so each partition gets the parent's workspace policy. The
maintenance function is SECURITY DEFINER because creating or dropping a
partition needs to own the parent. Only the owner keyring and the app role
(granted by ``tracecat db roles``) may execute it.

Revision ID: ad0bdfe0d0e8
Revises: c4e7a2d91b05
Create Date: 2026-12-14 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

revision: str = "ad0bdfe0d0e8"
down_revision: str | None = "c4e7a2d91b05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# tests/conftest.py installs the SQL below on the test schema, so keep it
# standalone. The policy matches tenant_rls.enable_workspace_table_rls.
_POLICY_CHECK = (
    "current_setting('app.rls_bypass', true) = 'on' "
    "OR workspace_id = NULLIF(current_setting('app.current_workspace_id', true), '')::uuid"
)

PARTITION_FUNCTION_SQL = f"""
    CREATE OR REPLACE FUNCTION public.maintain_trigger_receipt_partitions(
        days_ahead integer,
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
        today constant date := (now() AT TIME ZONE 'UTC')::date;
        day date;
        lower_bound timestamptz;
        upper_bound timestamptz;
        partition_name text;
        cutoff timestamptz;
        stale text;
    BEGIN
        -- Guard the arguments: the relay admits emissions up to seven days
        -- old, so a shorter retention would drop receipts it still needs.
        IF days_ahead IS NULL OR days_ahead < 0 OR days_ahead > 31 THEN
            RAISE EXCEPTION 'days_ahead must be between 0 and 31, got %', days_ahead;
        END IF;
        IF retention_days < 8 THEN
            RAISE EXCEPTION 'retention_days must be at least 8, got %', retention_days;
        END IF;

        -- One maintainer at a time; the next finds the work done.
        PERFORM pg_advisory_xact_lock(
            hashtextextended('tracecat.trigger_receipt_partitions', 0)
        );

        FOR i IN 0..days_ahead LOOP
            day := today + i;
            partition_name := 'trigger_receipt_p' || to_char(day, 'YYYYMMDD');
            CONTINUE WHEN to_regclass('public.' || partition_name) IS NOT NULL;
            lower_bound := day::timestamp AT TIME ZONE 'UTC';
            upper_bound := (day + 1)::timestamp AT TIME ZONE 'UTC';
            -- Create, then attach: ATTACH locks the parent in SHARE UPDATE
            -- EXCLUSIVE mode, so relay inserts keep going meanwhile.
            EXECUTE format(
                'CREATE TABLE public.%I (LIKE public.trigger_receipt '
                'INCLUDING DEFAULTS INCLUDING CONSTRAINTS)',
                partition_name
            );
            EXECUTE format(
                'ALTER TABLE public.trigger_receipt ATTACH PARTITION public.%I '
                'FOR VALUES FROM (%L) TO (%L)',
                partition_name, lower_bound, upper_bound
            );
            EXECUTE format(
                'ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', partition_name
            );
            EXECUTE format(
                'CREATE POLICY rls_policy_trigger_receipt ON public.%I '
                'FOR ALL USING (%s) WITH CHECK (%s)',
                partition_name, policy_check, policy_check
            );
        END LOOP;

        IF retention_days IS NULL THEN
            RETURN;
        END IF;
        cutoff := now() - make_interval(days => retention_days);
        -- Drop each day that ended before the cutoff. A busy partition is
        -- skipped quickly and dropped on a later run.
        PERFORM set_config('lock_timeout', '1s', true);
        FOR stale IN
            SELECT child.relname
            FROM pg_catalog.pg_inherits AS link
            JOIN pg_catalog.pg_class AS child ON child.oid = link.inhrelid
            WHERE link.inhparent = 'public.trigger_receipt'::regclass
              AND child.relname ~ '^trigger_receipt_p[0-9]{{8}}$'
              AND (to_date(right(child.relname, 8), 'YYYYMMDD') + 1)::timestamp
                  AT TIME ZONE 'UTC' <= cutoff
        LOOP
            BEGIN
                EXECUTE format('DROP TABLE public.%I', stale);
            EXCEPTION WHEN lock_not_available THEN
                RAISE WARNING 'trigger_receipt: % is busy, dropping it next time',
                    stale;
            END;
        END LOOP;
    END;
    $$;
"""

PARTITION_FUNCTION_PRIVILEGES_SQL = """
    REVOKE ALL ON FUNCTION
        public.maintain_trigger_receipt_partitions(integer, integer) FROM PUBLIC;
    COMMENT ON FUNCTION
        public.maintain_trigger_receipt_partitions(integer, integer) IS
        'Runs as its owner to add and drop trigger_receipt partitions. Keep the '
        'body limited to that.';
"""

# The partitions for the next seven days, as the background worker keeps them.
# Emissions written before this revision are still deduped by
# trigger_emission_receipt, which the relay keeps reading until they expire.
CREATE_PARTITIONS_SQL = "SELECT public.maintain_trigger_receipt_partitions(7, NULL)"


def upgrade() -> None:
    # The foreign key locks trigger; fail fast rather than queue behind a long
    # transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "trigger_receipt",
        sa.Column("trigger_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("emitted_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("emission_key", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            name=op.f("fk_trigger_receipt_trigger_id_workspace_id_trigger"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "trigger_id",
            "emission_key",
            "emitted_at",
            name=op.f("pk_trigger_receipt"),
        ),
        postgresql_partition_by="RANGE (emitted_at)",
    )
    op.execute(enable_workspace_table_rls("trigger_receipt"))
    op.execute(PARTITION_FUNCTION_SQL)
    op.execute(PARTITION_FUNCTION_PRIVILEGES_SQL)
    op.execute(CREATE_PARTITIONS_SQL)


def downgrade() -> None:
    # Nothing reads trigger_receipt before the relay moves to it. Once it has,
    # downgrade only after rolling the relay back to a version that still
    # writes trigger_emission_receipt.
    op.execute(
        "DROP FUNCTION IF EXISTS "
        "public.maintain_trigger_receipt_partitions(integer, integer)"
    )
    op.execute(disable_workspace_table_rls("trigger_receipt"))
    # Drops every partition with it.
    op.drop_table("trigger_receipt")
