"""Add agent usage counters, the rollup queue, and ledger attribution columns.

Expand-only: adds nullable ``call_id``, ``root_session_id``, ``root_preset_id``,
``credential_id`` and ``reasoning_tokens`` columns and reporting/idempotency
indexes to ``agent_usage_event``; creates ``agent_usage_counter`` with
org-optional-workspace RLS and
``agent_usage_pending`` with bypass-only RLS; installs an ``AFTER INSERT``
trigger that queues each new ledger row in ``agent_usage_pending``; installs
``agent_session_usage_root``; and backfills counters from ledger rows written
before the trigger. The background worker rolls queued rows into the counters.

Lock profile per phase:
1. First DDL transaction (``lock_timeout = '10s'``):
   - ``ALTER TABLE agent_usage_event ADD COLUMN ...``: metadata-only ``ACCESS EXCLUSIVE``
     on ``agent_usage_event`` (no rewrite, nullable without default).
   - ``CREATE [UNIQUE] INDEX ... ON ONLY public.agent_usage_event``: metadata-only
     ``SHARE UPDATE EXCLUSIVE`` on parent.
2. Outside a transaction (``autocommit_block``):
   - Per-partition ``CREATE [UNIQUE] INDEX CONCURRENTLY`` + ``ALTER INDEX ... ATTACH PARTITION``:
     ``SHARE UPDATE EXCLUSIVE`` only; reads and writes continue unblocked.
   - ``CREATE TABLE agent_usage_pending`` and the queue trigger, each committed.
     ``CREATE TRIGGER`` takes ``SHARE ROW EXCLUSIVE`` on the ledger and its
     partitions, so it waits for in-flight inserts; every insert after it
     commits queues a pending row in the same transaction.
3. Final transaction (atomic with ``alembic_version`` update):
   - ``CREATE TABLE agent_usage_counter`` + indexes + RLS: locks only the
     newly created empty table.
   - One backfill ``INSERT ... SELECT`` of ledger rows that have no pending
     row (reads stay unblocked; ``ACCESS SHARE`` on ``agent_usage_event``).
     Old pods keep inserting meanwhile: their rows have pending rows and are
     left to the rollup. No rollup may drain the queue before this commits,
     which the pre-upgrade migration job guarantees: new workers start after it.

Revision ID: d7f3b8c2a194
Revises: 7e170362a768
Create Date: 2026-12-11 17:00:00.000000
"""

import hashlib
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_org_optional_workspace_table_rls,
    disable_rls_bypass_only_table_rls,
    enable_org_optional_workspace_table_rls,
    enable_rls_bypass_only_table_rls,
)

revision: str = "d7f3b8c2a194"
down_revision: str | None = "7e170362a768"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LEDGER_INDEXES: tuple[tuple[str, str, bool], ...] = (
    (
        "ix_agent_usage_event_org_workspace_created_at",
        "organization_id, workspace_id, created_at",
        False,
    ),
    (
        "ix_agent_usage_event_org_root_session",
        "organization_id, root_session_id",
        False,
    ),
    (
        "ix_agent_usage_event_org_session",
        "organization_id, session_id",
        False,
    ),
    (
        "uq_agent_usage_event_call_id_created_at",
        "call_id, created_at",
        True,
    ),
)

SESSION_ROOT_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.agent_session_usage_root(
    p_workspace_id uuid,
    p_session_id uuid
)
RETURNS TABLE (
    root_session_id uuid,
    root_preset_id uuid
)
LANGUAGE sql
STABLE
SET search_path = public, pg_temp
AS $$
    WITH RECURSIVE lineage AS (
        SELECT s.id, s.spawned_by_session_id, s.agent_preset_id
        FROM public.agent_session s
        WHERE s.id = p_session_id
          AND s.workspace_id = p_workspace_id
        UNION ALL
        SELECT parent.id, parent.spawned_by_session_id, parent.agent_preset_id
        FROM public.agent_session parent
        JOIN lineage child
          ON parent.id = child.spawned_by_session_id
         AND parent.workspace_id = p_workspace_id
    )
    SELECT l.id, l.agent_preset_id
    FROM lineage l
    WHERE l.spawned_by_session_id IS NULL
    LIMIT 1
$$
"""


# tests/conftest.py installs these on the test schema, so keep them standalone.
# SECURITY DEFINER: agent_usage_pending denies every tenant session, including
# the app role writing the ledger row.
PENDING_TRIGGER_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.queue_agent_usage_rollup()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO public.agent_usage_pending (seq, created_at)
    VALUES (NEW.seq, NEW.created_at);
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION public.queue_agent_usage_rollup() FROM PUBLIC;
COMMENT ON FUNCTION public.queue_agent_usage_rollup() IS
    'Runs as its owner to queue ledger rows past tenant RLS. Keep the body '
    'insert-only and limited to NEW.seq and NEW.created_at.';
"""

# On the partitioned parent, so existing, default and later-attached
# partitions all get it. Moving rows into a new partition before ATTACH does
# not fire it, and ON CONFLICT DO NOTHING skips it for duplicate calls.
PENDING_TRIGGER_SQL = """
DROP TRIGGER IF EXISTS trg_agent_usage_event_queue_rollup
    ON public.agent_usage_event;
CREATE TRIGGER trg_agent_usage_event_queue_rollup
    AFTER INSERT ON public.agent_usage_event
    FOR EACH ROW EXECUTE FUNCTION public.queue_agent_usage_rollup();
"""


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _partition_index_name(parent_index: str, partition_name: str) -> str:
    candidate = f"{parent_index}_{partition_name}"
    if len(candidate) <= 63:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:10]
    return f"{parent_index[:52]}_{digest}"


def _expand_agent_usage_event_columns() -> None:
    # Metadata-only ACCESS EXCLUSIVE on agent_usage_event (nullable, no default).
    op.execute(
        """
        ALTER TABLE public.agent_usage_event
            ADD COLUMN IF NOT EXISTS call_id uuid,
            ADD COLUMN IF NOT EXISTS root_session_id uuid,
            ADD COLUMN IF NOT EXISTS root_preset_id uuid,
            ADD COLUMN IF NOT EXISTS credential_id uuid,
            ADD COLUMN IF NOT EXISTS reasoning_tokens bigint
        """
    )
    # Metadata-only SHARE UPDATE EXCLUSIVE on parent; partitions are indexed
    # concurrently outside the transaction and attached individually.
    for index_name, columns, unique in _LEDGER_INDEXES:
        unique_kw = "UNIQUE " if unique else ""
        op.execute(
            f"CREATE {unique_kw}INDEX IF NOT EXISTS {_quote_ident(index_name)} "
            f"ON ONLY public.agent_usage_event ({columns})"
        )


def _build_partitioned_indexes_concurrently() -> None:
    """Build each child partition index concurrently and attach it to the parent.

    Every statement runs in autocommit mode and takes only SHARE UPDATE EXCLUSIVE,
    so concurrent reads and writes on ``agent_usage_event`` are never blocked.
    """
    bind = op.get_bind()
    partitions = list(
        bind.scalars(
            sa.text(
                """
                SELECT child.relname
                FROM pg_inherits i
                JOIN pg_class parent ON parent.oid = i.inhparent
                JOIN pg_namespace parent_ns ON parent_ns.oid = parent.relnamespace
                JOIN pg_class child ON child.oid = i.inhrelid
                WHERE parent_ns.nspname = 'public'
                  AND parent.relname = 'agent_usage_event'
                ORDER BY child.relname
                """
            )
        ).all()
    )
    for parent_index, columns, unique in _LEDGER_INDEXES:
        unique_kw = "UNIQUE " if unique else ""
        attached_tables = set(
            bind.scalars(
                sa.text(
                    """
                    SELECT tbl.relname
                    FROM pg_inherits i
                    JOIN pg_class p_idx ON p_idx.oid = i.inhparent
                    JOIN pg_namespace p_ns ON p_ns.oid = p_idx.relnamespace
                    JOIN pg_index c_pgi ON c_pgi.indexrelid = i.inhrelid
                    JOIN pg_class tbl ON tbl.oid = c_pgi.indrelid
                    WHERE p_ns.nspname = 'public'
                      AND p_idx.relname = :parent_index
                      AND c_pgi.indisvalid
                    """
                ),
                {"parent_index": parent_index},
            ).all()
        )
        for part_name in partitions:
            if part_name in attached_tables:
                continue
            child_index = _partition_index_name(parent_index, part_name)
            invalid = bind.scalar(
                sa.text(
                    """
                    SELECT NOT idx.indisvalid
                    FROM pg_class c
                    JOIN pg_namespace ns ON ns.oid = c.relnamespace
                    JOIN pg_index idx ON idx.indexrelid = c.oid
                    WHERE ns.nspname = 'public'
                      AND c.relname = :child_index
                    """
                ),
                {"child_index": child_index},
            )
            if invalid:
                op.execute(
                    f"DROP INDEX CONCURRENTLY IF EXISTS public.{_quote_ident(child_index)}"
                )
            op.execute(
                f"CREATE {unique_kw}INDEX CONCURRENTLY IF NOT EXISTS {_quote_ident(child_index)} "
                f"ON public.{_quote_ident(part_name)} ({columns})"
            )
            op.execute(
                f"ALTER INDEX public.{_quote_ident(parent_index)} "
                f"ATTACH PARTITION public.{_quote_ident(child_index)}"
            )


def _create_agent_usage_counter() -> None:
    op.create_table(
        "agent_usage_counter",
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("scope_type", sa.String(length=32), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "cache_read_tokens", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.Column(
            "cache_write_tokens", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=20, scale=10),
            server_default="0",
            nullable=False,
        ),
        sa.Column("call_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "unpriced_call_count", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_usage_counter_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "organization_id",
            "scope_type",
            "scope_id",
            "period_start",
            name=op.f("pk_agent_usage_counter"),
        ),
    )
    op.execute("ALTER TABLE agent_usage_counter SET (fillfactor = 80)")
    op.create_index(
        "ix_agent_usage_counter_org_period_scope",
        "agent_usage_counter",
        ["organization_id", "period_start", "scope_type"],
        postgresql_where=sa.text("scope_type != 'session'"),
    )
    op.create_index(
        "ix_agent_usage_counter_org_workspace_period",
        "agent_usage_counter",
        ["organization_id", "workspace_id", "period_start"],
        postgresql_where=sa.text("scope_type != 'session'"),
    )
    op.execute(enable_org_optional_workspace_table_rls("agent_usage_counter"))


def _create_agent_usage_pending() -> None:
    # Idempotent: runs outside the final transaction, so a failed upgrade reruns it.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.agent_usage_pending (
            seq bigint NOT NULL,
            created_at timestamptz NOT NULL,
            enqueued_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT pk_agent_usage_pending PRIMARY KEY (seq, created_at)
        );
        -- Every row is deleted within seconds; vacuum the queue often.
        ALTER TABLE public.agent_usage_pending
            SET (autovacuum_vacuum_scale_factor = 0.01);
        DROP POLICY IF EXISTS rls_policy_agent_usage_pending
            ON public.agent_usage_pending;
        """
    )
    op.execute(enable_rls_bypass_only_table_rls("agent_usage_pending"))
    op.execute(PENDING_TRIGGER_FUNCTION_SQL)
    op.execute(PENDING_TRIGGER_SQL)


# Counts ledger rows written before the queue trigger; rows with a pending row
# are left to the rollup. Grouping first resolves lineage once per (session, month).
BACKFILL_LEDGER_COUNTERS_SQL = """
WITH grouped AS (
    SELECT
        organization_id,
        workspace_id,
        session_id,
        root_session_id,
        agent_preset_id,
        root_preset_id,
        credential_id,
        date_trunc('month', created_at AT TIME ZONE 'UTC')::date AS period_start,
        SUM(input_tokens) AS input_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(cache_read_tokens) AS cache_read_tokens,
        SUM(cache_write_tokens) AS cache_write_tokens,
        SUM(COALESCE(cost_usd, 0)) AS cost_usd,
        COUNT(*) AS call_count,
        SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced
    FROM public.agent_usage_event e
    WHERE NOT EXISTS (
        SELECT 1
        FROM public.agent_usage_pending p
        WHERE p.seq = e.seq AND p.created_at = e.created_at
    )
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
),
resolved AS (
    SELECT
        g.organization_id,
        g.workspace_id,
        CASE
            WHEN g.root_session_id IS NOT NULL THEN g.root_session_id
            ELSE COALESCE(r.root_session_id, g.session_id)
        END AS resolved_root_session_id,
        CASE
            WHEN g.root_session_id IS NOT NULL THEN g.root_preset_id
            WHEN r.root_session_id IS NOT NULL THEN r.root_preset_id
            ELSE g.agent_preset_id
        END AS resolved_root_preset_id,
        g.credential_id,
        g.period_start,
        g.input_tokens,
        g.output_tokens,
        g.cache_read_tokens,
        g.cache_write_tokens,
        g.cost_usd,
        g.call_count,
        g.unpriced
    FROM grouped g
    LEFT JOIN LATERAL (
        SELECT root.root_session_id, root.root_preset_id
        FROM public.agent_session_usage_root(g.workspace_id, g.session_id) AS root
        WHERE g.root_session_id IS NULL
    ) AS r ON true
),
scoped AS (
    SELECT
        r.organization_id,
        s.scope_type,
        s.scope_id,
        s.scope_workspace_id AS workspace_id,
        r.period_start,
        r.input_tokens,
        r.output_tokens,
        r.cache_read_tokens,
        r.cache_write_tokens,
        r.cost_usd,
        r.call_count,
        r.unpriced
    FROM resolved r
    CROSS JOIN LATERAL (
        VALUES
            ('organization'::varchar(32), r.organization_id, NULL::uuid),
            ('workspace'::varchar(32), r.workspace_id, r.workspace_id),
            ('session'::varchar(32), r.resolved_root_session_id, r.workspace_id),
            ('agent_preset'::varchar(32), r.resolved_root_preset_id, r.workspace_id),
            ('credential'::varchar(32), r.credential_id, NULL::uuid)
    ) AS s(scope_type, scope_id, scope_workspace_id)
    WHERE s.scope_id IS NOT NULL
)
INSERT INTO public.agent_usage_counter (
    organization_id,
    scope_type,
    scope_id,
    period_start,
    workspace_id,
    input_tokens,
    output_tokens,
    cache_read_tokens,
    cache_write_tokens,
    cost_usd,
    call_count,
    unpriced_call_count
)
SELECT
    organization_id,
    scope_type,
    scope_id,
    period_start,
    (ARRAY_AGG(workspace_id) FILTER (WHERE workspace_id IS NOT NULL))[1],
    LEAST(SUM(input_tokens), 9223372036854775807),
    LEAST(SUM(output_tokens), 9223372036854775807),
    LEAST(SUM(cache_read_tokens), 9223372036854775807),
    LEAST(SUM(cache_write_tokens), 9223372036854775807),
    LEAST(SUM(cost_usd), 9999999999.9999999999),
    SUM(call_count),
    SUM(unpriced)
FROM scoped
GROUP BY organization_id, scope_type, scope_id, period_start
ORDER BY organization_id, scope_type, scope_id::text, period_start
"""


def _backfill_ledger_counters() -> None:
    op.execute(BACKFILL_LEDGER_COUNTERS_SQL)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _expand_agent_usage_event_columns()

    # Commit column/parent-index expansion before building child partition
    # indexes concurrently so no table-level exclusive lock is held.
    with op.get_context().autocommit_block():
        _build_partitioned_indexes_concurrently()
        # Committed before the backfill so in-flight inserts drain first.
        op.execute("SET lock_timeout = '10s'")
        _create_agent_usage_pending()
        op.execute("RESET lock_timeout")

    # Final transaction (atomic with alembic_version update): create the counter
    # table, install the session-root helper, and backfill.
    op.execute("SET LOCAL lock_timeout = '10s'")
    _create_agent_usage_counter()
    op.execute(SESSION_ROOT_FUNCTION_SQL)
    _backfill_ledger_counters()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_agent_usage_event_queue_rollup "
        "ON public.agent_usage_event"
    )
    op.execute("DROP FUNCTION IF EXISTS public.queue_agent_usage_rollup()")
    op.execute("DROP FUNCTION IF EXISTS public.agent_session_usage_root(uuid, uuid)")
    op.execute(disable_rls_bypass_only_table_rls("agent_usage_pending"))
    op.drop_table("agent_usage_pending")

    op.execute(disable_org_optional_workspace_table_rls("agent_usage_counter"))
    op.drop_index(
        "ix_agent_usage_counter_org_workspace_period",
        table_name="agent_usage_counter",
    )
    op.drop_index(
        "ix_agent_usage_counter_org_period_scope",
        table_name="agent_usage_counter",
    )
    op.drop_table("agent_usage_counter")

    for index_name, _, _ in reversed(_LEDGER_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS public.{_quote_ident(index_name)}")
    op.drop_column("agent_usage_event", "reasoning_tokens")
    op.drop_column("agent_usage_event", "credential_id")
    op.drop_column("agent_usage_event", "root_preset_id")
    op.drop_column("agent_usage_event", "root_session_id")
    op.drop_column("agent_usage_event", "call_id")
