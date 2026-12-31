"""Add hard agent budgets with per-call reservations.

Expand-only: creates ``agent_budget`` (org-optional-workspace RLS),
``agent_budget_balance`` and ``agent_budget_reservation`` (org RLS), and the
SQL functions that reserve, extend, release and sweep reservations. Every
statement touches only the new, empty tables, so no existing table is locked.

Revision ID: 7914c14867ea
Revises: d7f3b8c2a194
Create Date: 2026-12-31 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_org_optional_workspace_table_rls,
    disable_org_table_rls,
    enable_org_optional_workspace_table_rls,
    enable_org_table_rls,
)

revision: str = "7914c14867ea"
down_revision: str | None = "d7f3b8c2a194"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# tests/conftest.py installs these on the test schema, so keep them standalone.
# All run as the caller, so tenant RLS applies; each also checks the org itself.
_ORG_GUARD = """
    IF current_setting('app.rls_bypass', true) IS DISTINCT FROM 'on'
       AND (p_organization_id IS NULL OR p_organization_id IS DISTINCT FROM
            NULLIF(current_setting('app.current_org_id', true), '')::uuid) THEN
        RAISE EXCEPTION 'Agent budget call is outside the current organization'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
"""

_BALANCE_PERIOD = (
    "CASE WHEN b.period = 'monthly' THEN v_month ELSE DATE '1970-01-01' END"
)

RESERVE_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION public.reserve_agent_budget(
    p_organization_id uuid,
    p_workspace_id uuid,
    p_session_id uuid,
    p_root_session_id uuid,
    p_root_preset_id uuid,
    p_credential_id uuid,
    p_call_id uuid,
    p_created_at timestamptz,
    p_usd numeric,
    p_tokens bigint,
    p_ttl_seconds integer
)
RETURNS text
LANGUAGE plpgsql
VOLATILE
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '1s'
AS $$
DECLARE
    v_month date := date_trunc('month', p_created_at AT TIME ZONE 'UTC')::date;
    v_root_session uuid := p_root_session_id;
    v_root_preset uuid := p_root_preset_id;
    v_lineage_session uuid;
    v_lineage_preset uuid;
    v_budgets uuid[];
    v_verdict text;
BEGIN
{_ORG_GUARD}
    PERFORM 1 FROM public.workspace w
    WHERE w.id = p_workspace_id AND w.organization_id = p_organization_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Agent budget call names a workspace outside its organization'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM 1 FROM public.agent_budget b
    WHERE b.organization_id = p_organization_id AND b.enabled
      AND (b.workspace_id IS NULL OR b.workspace_id = p_workspace_id)
    LIMIT 1;
    IF NOT FOUND THEN
        RETURN 'empty';
    END IF;
    -- Calls without root lineage resolve it as the ledger writer does.
    IF v_root_session IS NULL THEN
        SELECT r.root_session_id, r.root_preset_id
        INTO v_lineage_session, v_lineage_preset
        FROM public.agent_session_usage_root(p_workspace_id, p_session_id) r;
        v_root_session := COALESCE(v_lineage_session, p_session_id);
        v_root_preset := v_lineage_preset;
    END IF;
    SELECT array_agg(b.id ORDER BY b.id) INTO v_budgets
    FROM public.agent_budget b
    WHERE b.organization_id = p_organization_id AND b.enabled
      AND (b.scope_type, b.scope_id) IN (
          ('organization', p_organization_id),
          ('workspace', p_workspace_id),
          ('session', v_root_session),
          ('agent_preset', v_root_preset),
          ('credential', p_credential_id)
      );
    IF v_budgets IS NULL THEN
        RETURN 'none';
    END IF;

    INSERT INTO public.agent_budget_balance (budget_id, period_start, organization_id)
    SELECT b.id, {_BALANCE_PERIOD}, b.organization_id
    FROM public.agent_budget b
    WHERE b.id = ANY(v_budgets)
    ON CONFLICT DO NOTHING;
    -- One lock order for every writer of balance rows, so none deadlock.
    PERFORM 1
    FROM public.agent_budget_balance bal
    JOIN public.agent_budget b ON b.id = bal.budget_id
    WHERE b.id = ANY(v_budgets)
      AND bal.period_start = {_BALANCE_PERIOD}
      AND bal.shard_id = 0
    ORDER BY bal.budget_id, bal.period_start, bal.shard_id
    FOR UPDATE OF bal;

    -- A retried reservation succeeds once, before its own hold counts against it.
    PERFORM 1 FROM public.agent_budget_reservation r
    WHERE r.call_id = p_call_id LIMIT 1;
    IF FOUND THEN
        RETURN 'ok';
    END IF;

    -- Spend is the rolled-up counters; the rollup settles a call's hold and
    -- adds its spend in one transaction, so a call is counted exactly once.
    WITH covered AS (
        SELECT b.scope_type, b.scope_id, b.period, b.cap_usd, b.cap_tokens,
               bal.reserved_usd, bal.reserved_tokens
        FROM public.agent_budget b
        JOIN public.agent_budget_balance bal
          ON bal.budget_id = b.id
         AND bal.period_start = {_BALANCE_PERIOD}
         AND bal.shard_id = 0
        WHERE b.id = ANY(v_budgets)
    ),
    spent AS (
        SELECT c.*, COALESCE(s.usd, 0) AS spent_usd, COALESCE(s.tokens, 0) AS spent_tokens
        FROM covered c
        LEFT JOIN LATERAL (
            SELECT SUM(u.cost_usd) AS usd,
                   SUM(u.input_tokens::numeric + u.output_tokens
                       + u.cache_read_tokens + u.cache_write_tokens) AS tokens
            FROM public.agent_usage_counter u
            WHERE u.organization_id = p_organization_id
              AND u.scope_type = c.scope_type
              AND u.scope_id = c.scope_id
              AND (c.period = 'cumulative' OR u.period_start = v_month)
        ) s ON true
    ),
    units AS (
        SELECT cap_usd AS cap, spent_usd AS spent, reserved_usd AS reserved, p_usd AS est
        FROM spent WHERE cap_usd IS NOT NULL
        UNION ALL
        SELECT cap_tokens, spent_tokens, reserved_tokens, p_tokens
        FROM spent WHERE cap_tokens IS NOT NULL
    )
    -- A call admitted with nothing else held may go over by its own cost.
    SELECT CASE
        WHEN bool_or(spent >= cap) THEN 'refuse'
        WHEN bool_or(reserved > 0 AND spent + reserved + est > cap) THEN 'wait'
        ELSE 'ok'
    END
    INTO v_verdict
    FROM units;
    IF v_verdict <> 'ok' THEN
        RETURN v_verdict;
    END IF;

    WITH held AS (
        INSERT INTO public.agent_budget_reservation (
            call_id, budget_id, period_start, shard_id, organization_id,
            reserved_usd, reserved_tokens, expires_at
        )
        SELECT p_call_id, b.id, {_BALANCE_PERIOD}, 0, b.organization_id,
               p_usd, p_tokens, clock_timestamp() + make_interval(secs => p_ttl_seconds)
        FROM public.agent_budget b
        WHERE b.id = ANY(v_budgets)
        ON CONFLICT DO NOTHING
        RETURNING budget_id, period_start, shard_id, reserved_usd, reserved_tokens
    )
    UPDATE public.agent_budget_balance bal
    SET reserved_usd = bal.reserved_usd + held.reserved_usd,
        reserved_tokens = bal.reserved_tokens + held.reserved_tokens
    FROM held
    WHERE bal.budget_id = held.budget_id
      AND bal.period_start = held.period_start
      AND bal.shard_id = held.shard_id;
    RETURN 'ok';
END;
$$;
"""

# Deletes reservation rows the caller already locked and lowers their balances.
UNHOLD_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.unhold_agent_budget_reservations(
    p_call_ids uuid[],
    p_budget_ids uuid[]
)
RETURNS integer
LANGUAGE plpgsql
VOLATILE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_budget uuid[];
    v_period date[];
    v_shard smallint[];
    v_usd numeric[];
    v_tokens bigint[];
    v_rows integer;
BEGIN
    WITH gone AS (
        DELETE FROM public.agent_budget_reservation r
        USING unnest(p_call_ids, p_budget_ids) AS k(call_id, budget_id)
        WHERE r.call_id = k.call_id AND r.budget_id = k.budget_id
        RETURNING r.budget_id, r.period_start, r.shard_id, r.reserved_usd, r.reserved_tokens
    ),
    sums AS (
        SELECT budget_id, period_start, shard_id,
               SUM(reserved_usd) AS usd, SUM(reserved_tokens)::bigint AS tokens,
               COUNT(*) AS n
        FROM gone
        GROUP BY budget_id, period_start, shard_id
    )
    SELECT array_agg(budget_id), array_agg(period_start), array_agg(shard_id),
           array_agg(usd), array_agg(tokens), COALESCE(SUM(n), 0)::integer
    INTO v_budget, v_period, v_shard, v_usd, v_tokens, v_rows
    FROM sums;
    IF v_rows = 0 THEN
        RETURN 0;
    END IF;
    PERFORM 1
    FROM public.agent_budget_balance bal
    JOIN unnest(v_budget, v_period, v_shard) AS k(budget_id, period_start, shard_id)
      ON bal.budget_id = k.budget_id
     AND bal.period_start = k.period_start
     AND bal.shard_id = k.shard_id
    ORDER BY bal.budget_id, bal.period_start, bal.shard_id
    FOR UPDATE OF bal;
    UPDATE public.agent_budget_balance bal
    SET reserved_usd = bal.reserved_usd - k.usd,
        reserved_tokens = bal.reserved_tokens - k.tokens
    FROM unnest(v_budget, v_period, v_shard, v_usd, v_tokens)
        AS k(budget_id, period_start, shard_id, usd, tokens)
    WHERE bal.budget_id = k.budget_id
      AND bal.period_start = k.period_start
      AND bal.shard_id = k.shard_id;
    RETURN v_rows;
END;
$$;
"""

# Releases every hold of the given calls; DELETE decides who releases, so once.
# A NULL org (the rollup, under bypass) settles every hold RLS lets it see.
RELEASE_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION public.release_agent_budget_reservations(
    p_organization_id uuid,
    p_call_ids uuid[]
)
RETURNS integer
LANGUAGE plpgsql
VOLATILE
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '2s'
AS $$
DECLARE
    v_calls uuid[];
    v_budgets uuid[];
BEGIN
    IF p_organization_id IS NOT NULL THEN
{_ORG_GUARD}
    END IF;
    SELECT array_agg(call_id), array_agg(budget_id) INTO v_calls, v_budgets
    FROM (
        SELECT r.call_id, r.budget_id
        FROM public.agent_budget_reservation r
        WHERE r.call_id = ANY(p_call_ids)
          AND (p_organization_id IS NULL OR r.organization_id = p_organization_id)
        ORDER BY r.call_id, r.budget_id
        FOR UPDATE
    ) locked;
    IF v_calls IS NULL THEN
        RETURN 0;
    END IF;
    RETURN public.unhold_agent_budget_reservations(v_calls, v_budgets);
END;
$$;
"""

EXTEND_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION public.extend_agent_budget_reservation(
    p_organization_id uuid,
    p_call_id uuid,
    p_ttl_seconds integer
)
RETURNS boolean
LANGUAGE plpgsql
VOLATILE
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '2s'
AS $$
BEGIN
{_ORG_GUARD}
    PERFORM 1 FROM public.agent_budget_reservation r
    WHERE r.call_id = p_call_id AND r.organization_id = p_organization_id
    ORDER BY r.call_id, r.budget_id
    FOR UPDATE;
    UPDATE public.agent_budget_reservation r
    SET expires_at = GREATEST(
        r.expires_at, clock_timestamp() + make_interval(secs => p_ttl_seconds)
    )
    WHERE r.call_id = p_call_id AND r.organization_id = p_organization_id;
    RETURN FOUND;
END;
$$;
"""

# Lapsed holds of crashed callers; SKIP LOCKED lets several workers sweep.
# A contended balance row fails the sweep fast; the next tick retries it.
SWEEP_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.sweep_agent_budget_reservations(p_limit integer)
RETURNS integer
LANGUAGE plpgsql
VOLATILE
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '2s'
AS $$
DECLARE
    v_calls uuid[];
    v_budgets uuid[];
BEGIN
    SELECT array_agg(call_id), array_agg(budget_id) INTO v_calls, v_budgets
    FROM (
        SELECT r.call_id, r.budget_id
        FROM public.agent_budget_reservation r
        WHERE r.expires_at < clock_timestamp()
        ORDER BY r.call_id, r.budget_id
        LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    ) lapsed;
    IF v_calls IS NULL THEN
        RETURN 0;
    END IF;
    RETURN public.unhold_agent_budget_reservations(v_calls, v_budgets);
END;
$$;
"""

BUDGET_FUNCTIONS_SQL = (
    UNHOLD_FUNCTION_SQL,
    RESERVE_FUNCTION_SQL,
    RELEASE_FUNCTION_SQL,
    EXTEND_FUNCTION_SQL,
    SWEEP_FUNCTION_SQL,
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "agent_budget",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column("scope_type", sa.String(length=32), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("period", sa.String(length=32), nullable=False),
        sa.Column("cap_usd", sa.Numeric(precision=20, scale=10), nullable=True),
        sa.Column("cap_tokens", sa.BigInteger(), nullable=True),
        sa.Column(
            "enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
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
            "AND (scope_type != 'workspace' OR workspace_id = scope_id) "
            "AND (scope_type != 'session' OR workspace_id IS NOT NULL) "
            "AND (scope_type != 'agent_preset' OR workspace_id IS NOT NULL)",
            name=op.f("ck_agent_budget_workspace_alignment"),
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
            name="uq_agent_budget_org_scope_period",
        ),
    )
    op.execute(enable_org_optional_workspace_table_rls("agent_budget"))

    op.create_table(
        "agent_budget_balance",
        sa.Column("budget_id", sa.UUID(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("shard_id", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column(
            "reserved_usd",
            sa.Numeric(precision=20, scale=10),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "reserved_tokens", sa.BigInteger(), server_default="0", nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["budget_id"],
            ["agent_budget.id"],
            name=op.f("fk_agent_budget_balance_budget_id_agent_budget"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_budget_balance_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "budget_id",
            "period_start",
            "shard_id",
            name=op.f("pk_agent_budget_balance"),
        ),
    )
    # Every reservation updates a balance row: leave room for HOT updates.
    op.execute("ALTER TABLE agent_budget_balance SET (fillfactor = 20)")
    op.execute(enable_org_table_rls("agent_budget_balance"))

    op.create_table(
        "agent_budget_reservation",
        sa.Column("call_id", sa.UUID(), nullable=False),
        sa.Column("budget_id", sa.UUID(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("shard_id", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("reserved_usd", sa.Numeric(precision=20, scale=10), nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["budget_id", "period_start", "shard_id"],
            [
                "agent_budget_balance.budget_id",
                "agent_budget_balance.period_start",
                "agent_budget_balance.shard_id",
            ],
            name=op.f("fk_agent_budget_reservation_budget_id_agent_budget_balance"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_budget_reservation_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "call_id", "budget_id", name=op.f("pk_agent_budget_reservation")
        ),
    )
    op.create_index(
        "ix_agent_budget_reservation_expires_at",
        "agent_budget_reservation",
        ["expires_at"],
    )
    # Rows live for one LLM call; vacuum the table often.
    op.execute(
        "ALTER TABLE agent_budget_reservation "
        "SET (autovacuum_vacuum_scale_factor = 0.01)"
    )
    op.execute(enable_org_table_rls("agent_budget_reservation"))

    for function_sql in BUDGET_FUNCTIONS_SQL:
        op.execute(function_sql)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "DROP FUNCTION IF EXISTS public.sweep_agent_budget_reservations(integer)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS public.extend_agent_budget_reservation(uuid, uuid, integer)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS public.release_agent_budget_reservations(uuid, uuid[])"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS public.reserve_agent_budget("
        "uuid, uuid, uuid, uuid, uuid, uuid, uuid, timestamptz, numeric, bigint, integer)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS public.unhold_agent_budget_reservations(uuid[], uuid[])"
    )
    op.execute(disable_org_table_rls("agent_budget_reservation"))
    op.drop_index(
        "ix_agent_budget_reservation_expires_at",
        table_name="agent_budget_reservation",
    )
    op.drop_table("agent_budget_reservation")
    op.execute(disable_org_table_rls("agent_budget_balance"))
    op.drop_table("agent_budget_balance")
    op.execute(disable_org_optional_workspace_table_rls("agent_budget"))
    op.drop_table("agent_budget")
