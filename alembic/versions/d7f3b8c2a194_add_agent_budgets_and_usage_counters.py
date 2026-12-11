"""Add agent budgets, usage counters, and ledger attribution columns.

Expand-only: adds nullable ``root_session_id`` and ``credential_id`` columns
and reporting indexes to ``agent_usage_event``, and creates ``agent_budget``
and ``agent_usage_counter`` with org-optional-workspace RLS. The previous app
version continues reading and writing existing tables unchanged.

Revision ID: d7f3b8c2a194
Revises: c4e7a2d91b05
Create Date: 2026-12-11 17:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_org_optional_workspace_table_rls,
    enable_org_optional_workspace_table_rls,
)

revision: str = "d7f3b8c2a194"
down_revision: str | None = "c4e7a2d91b05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _expand_agent_usage_event() -> None:
    op.add_column(
        "agent_usage_event",
        sa.Column("root_session_id", sa.UUID(), nullable=True),
    )
    op.add_column(
        "agent_usage_event",
        sa.Column("credential_id", sa.UUID(), nullable=True),
    )
    op.create_index(
        "ix_agent_usage_event_org_workspace_created_at",
        "agent_usage_event",
        ["organization_id", "workspace_id", "created_at"],
    )
    op.create_index(
        "ix_agent_usage_event_org_root_session",
        "agent_usage_event",
        ["organization_id", "root_session_id"],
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
            name="ck_agent_budget_has_cap",
        ),
        sa.CheckConstraint(
            "cap_usd IS NULL OR cap_usd > 0",
            name="ck_agent_budget_cap_usd_positive",
        ),
        sa.CheckConstraint(
            "cap_tokens IS NULL OR cap_tokens > 0",
            name="ck_agent_budget_cap_tokens_positive",
        ),
        sa.CheckConstraint(
            "scope_type != 'session' OR period = 'cumulative'",
            name="ck_agent_budget_session_cumulative",
        ),
        sa.CheckConstraint(
            "(scope_type != 'organization' OR workspace_id IS NULL) "
            "AND (scope_type != 'credential' OR workspace_id IS NULL) "
            "AND (scope_type != 'workspace' OR workspace_id = scope_id)",
            name="ck_agent_budget_workspace_alignment",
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
    op.create_index(
        "ix_agent_budget_org_scope",
        "agent_budget",
        ["organization_id", "scope_type", "scope_id"],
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
    # Leave room for per-call updates to stay HOT.
    op.execute("ALTER TABLE agent_usage_counter SET (fillfactor = 80)")
    op.create_index(
        "ix_agent_usage_counter_org_period_scope",
        "agent_usage_counter",
        ["organization_id", "period_start", "scope_type"],
    )
    op.create_index(
        "ix_agent_usage_counter_org_workspace_period",
        "agent_usage_counter",
        ["organization_id", "workspace_id", "period_start"],
    )
    op.execute(enable_org_optional_workspace_table_rls("agent_usage_counter"))


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _expand_agent_usage_event()
    _create_agent_budget()
    _create_agent_usage_counter()


def downgrade() -> None:
    op.execute(disable_org_optional_workspace_table_rls("agent_usage_counter"))
    op.drop_table("agent_usage_counter")
    op.execute(disable_org_optional_workspace_table_rls("agent_budget"))
    op.drop_table("agent_budget")
    op.drop_index(
        "ix_agent_usage_event_org_root_session", table_name="agent_usage_event"
    )
    op.drop_index(
        "ix_agent_usage_event_org_workspace_created_at", table_name="agent_usage_event"
    )
    op.drop_column("agent_usage_event", "credential_id")
    op.drop_column("agent_usage_event", "root_session_id")
