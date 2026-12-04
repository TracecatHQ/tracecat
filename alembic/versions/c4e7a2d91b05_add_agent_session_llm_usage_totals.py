"""Add running LLM usage totals to agent sessions and catalog pricing table.

Expand-only: new NOT NULL columns on ``agent_session`` carry a server default of
0 and ``agent_catalog_pricing`` is a new table, so the previous app version
keeps reading and writing existing tables unchanged.

Revision ID: c4e7a2d91b05
Revises: cf7e138f8f96
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_agent_catalog_pricing_table_rls,
    enable_agent_catalog_pricing_table_rls,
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
            "source IN ('list', 'customer')",
            name="ck_agent_catalog_pricing_source",
        ),
        sa.CheckConstraint(
            "source = 'list' OR organization_id IS NOT NULL",
            name="ck_agent_catalog_pricing_customer_requires_org",
        ),
        sa.CheckConstraint(
            "input_cost_per_token >= 0 AND input_cost_per_token <= 1",
            name="ck_agent_catalog_pricing_input_range",
        ),
        sa.CheckConstraint(
            "output_cost_per_token >= 0 AND output_cost_per_token <= 1",
            name="ck_agent_catalog_pricing_output_range",
        ),
        sa.CheckConstraint(
            "cache_read_input_token_cost IS NULL OR "
            "(cache_read_input_token_cost >= 0 AND cache_read_input_token_cost <= 1)",
            name="ck_agent_catalog_pricing_cache_read_range",
        ),
        sa.CheckConstraint(
            "cache_creation_input_token_cost IS NULL OR "
            "(cache_creation_input_token_cost >= 0 AND cache_creation_input_token_cost <= 1)",
            name="ck_agent_catalog_pricing_cache_creation_range",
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


def downgrade() -> None:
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
