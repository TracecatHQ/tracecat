"""Add agent budgets, usage outbox, usage counters, and ledger attribution columns.

Expand-only: adds nullable ``call_id``, ``root_session_id``, ``root_preset_id``,
and ``credential_id`` columns and reporting/idempotency indexes to
``agent_usage_event``; creates ``agent_budget``, ``agent_usage_counter``, and
``agent_usage_outbox`` with org-optional-workspace RLS; installs
``agent_session_usage_root``; and backfills historical counters from existing
ledger rows. Ongoing counter totals are rolled up asynchronously from
``agent_usage_outbox`` by the background worker rather than via a trigger.

Lock profile per phase:
1. First DDL transaction (``lock_timeout = '10s'``):
   - ``ALTER TABLE agent_usage_event ADD COLUMN ...``: metadata-only ``ACCESS EXCLUSIVE``
     on ``agent_usage_event`` (no rewrite, nullable without default).
   - ``CREATE [UNIQUE] INDEX ... ON ONLY public.agent_usage_event``: metadata-only
     ``SHARE UPDATE EXCLUSIVE`` on parent.
2. Outside a transaction (``autocommit_block``):
   - Per-partition ``CREATE [UNIQUE] INDEX CONCURRENTLY`` + ``ALTER INDEX ... ATTACH PARTITION``:
     ``SHARE UPDATE EXCLUSIVE`` only; reads and writes continue unblocked.
3. Final transaction (atomic with ``alembic_version`` update):
   - ``CREATE TABLE agent_budget / agent_usage_counter / agent_usage_outbox`` + indexes + RLS:
     locks only the newly created empty tables.
   - Pre-grouped backfill ``INSERT ... SELECT`` from ``agent_usage_event`` into
     ``agent_usage_counter`` (reads stay unblocked; takes only ``ACCESS SHARE``
     on ``agent_usage_event``).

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
    enable_org_optional_workspace_table_rls,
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
            ADD COLUMN IF NOT EXISTS credential_id uuid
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


def _create_agent_budget() -> None:
    op.create_table(
        "agent_budget",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column("scope_type", sa.String(length=32), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("period", sa.String(length=32), nullable=False),
        sa.Column("author_level", sa.String(length=32), nullable=False),
        sa.Column("cap_usd", sa.Numeric(precision=20, scale=10), nullable=True),
        sa.Column("cap_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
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
            "cap_usd IS NOT NULL OR cap_tokens IS NOT NULL",
            name=op.f("ck_agent_budget_has_cap"),
        ),
        sa.CheckConstraint(
            "cap_usd IS NULL OR cap_usd > 0",
            name=op.f("ck_agent_budget_cap_usd_positive"),
        ),
        sa.CheckConstraint(
            "cap_tokens IS NULL OR cap_tokens > 0",
            name=op.f("ck_agent_budget_cap_tokens_positive"),
        ),
        sa.CheckConstraint(
            "scope_type != 'session' OR period = 'cumulative'",
            name=op.f("ck_agent_budget_session_cumulative"),
        ),
        sa.CheckConstraint(
            "(scope_type != 'organization' OR workspace_id IS NULL) "
            "AND (scope_type != 'credential' OR workspace_id IS NULL) "
            "AND (scope_type != 'workspace' OR (workspace_id IS NOT NULL AND workspace_id = scope_id))",
            name=op.f("ck_agent_budget_workspace_alignment"),
        ),
        sa.CheckConstraint(
            "scope_type NOT IN ('organization', 'credential', 'workspace') "
            "OR author_level = 'org'",
            name=op.f("ck_agent_budget_org_scope_author_level"),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_budget_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_agent_budget_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_budget")),
        sa.UniqueConstraint(
            "organization_id",
            "scope_type",
            "scope_id",
            "period",
            "author_level",
            name="uq_agent_budget_org_scope_period_author",
        ),
    )
    op.create_index(
        "ix_agent_budget_org_workspace",
        "agent_budget",
        ["organization_id", "workspace_id"],
    )
    op.execute(enable_org_optional_workspace_table_rls("agent_budget"))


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


def _create_agent_usage_outbox() -> None:
    op.create_table(
        "agent_usage_outbox",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("root_session_id", sa.UUID(), nullable=False),
        sa.Column("root_preset_id", sa.UUID(), nullable=True),
        sa.Column("credential_id", sa.UUID(), nullable=True),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "cache_read_tokens", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.Column(
            "cache_write_tokens", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.Column("cost_usd", sa.Numeric(precision=20, scale=10), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_usage_outbox_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_usage_outbox")),
    )
    op.create_index(
        "ix_agent_usage_outbox_organization_id",
        "agent_usage_outbox",
        ["organization_id"],
    )
    op.execute(enable_org_optional_workspace_table_rls("agent_usage_outbox"))


def _backfill_ledger_counters() -> None:
    """Backfill counters for all existing ledger rows inside the final transaction.

    Pre-grouping by attribution key invokes the lineage function once per
    ``(session, month)`` rather than per call.
    """
    op.execute(
        """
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
            FROM public.agent_usage_event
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
            SUM(input_tokens),
            SUM(output_tokens),
            SUM(cache_read_tokens),
            SUM(cache_write_tokens),
            SUM(cost_usd),
            SUM(call_count),
            SUM(unpriced)
        FROM scoped
        GROUP BY organization_id, scope_type, scope_id, period_start
        ORDER BY organization_id, scope_type, scope_id::text, period_start
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _expand_agent_usage_event_columns()

    # Commit column/parent-index expansion before building child partition
    # indexes concurrently so no table-level exclusive lock is held.
    with op.get_context().autocommit_block():
        _build_partitioned_indexes_concurrently()

    # Final transaction (atomic with alembic_version update): create the new
    # tables, install the session-root helper, and backfill historical counters.
    op.execute("SET LOCAL lock_timeout = '10s'")
    _create_agent_budget()
    _create_agent_usage_counter()
    _create_agent_usage_outbox()
    op.execute(SESSION_ROOT_FUNCTION_SQL)
    _backfill_ledger_counters()


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_agent_usage_event_counter_sync "
        "ON public.agent_usage_event"
    )
    op.execute("DROP FUNCTION IF EXISTS public.sync_agent_usage_counter()")
    op.execute(
        "DROP FUNCTION IF EXISTS public.agent_usage_event_counter_scopes("
        "uuid, uuid, uuid, uuid, uuid, uuid, uuid)"
    )
    op.execute("DROP FUNCTION IF EXISTS public.agent_session_usage_root(uuid, uuid)")
    op.execute(disable_org_optional_workspace_table_rls("agent_usage_outbox"))
    op.drop_index(
        "ix_agent_usage_outbox_organization_id",
        table_name="agent_usage_outbox",
    )
    op.drop_table("agent_usage_outbox")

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

    op.execute(disable_org_optional_workspace_table_rls("agent_budget"))
    op.drop_index("ix_agent_budget_org_workspace", table_name="agent_budget")
    op.drop_table("agent_budget")

    for index_name, _, _ in reversed(_LEDGER_INDEXES):
        op.execute(f"DROP INDEX IF EXISTS public.{_quote_ident(index_name)}")
    op.drop_column("agent_usage_event", "credential_id")
    op.drop_column("agent_usage_event", "root_preset_id")
    op.drop_column("agent_usage_event", "root_session_id")
    op.drop_column("agent_usage_event", "call_id")
