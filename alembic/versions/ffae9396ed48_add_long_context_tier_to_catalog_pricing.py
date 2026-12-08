"""Add a long-context rate tier to agent catalog pricing.

Expand-only: nullable columns and checks that existing rows already satisfy, so
the previous app version keeps reading and writing rates unchanged. Org list
rows cache rates resolved without the tier, so they are dropped and re-resolve
on their next priced call.

Revision ID: ffae9396ed48
Revises: 2264bbb355b2
Create Date: 2026-12-07 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "ffae9396ed48"
down_revision: str | None = "2264bbb355b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Tier rate columns, each with the name of its 0..1 range check.
_TIER_RATE_COLUMN_CHECKS = {
    "long_context_input_cost_per_token": "long_context_input_range",
    "long_context_output_cost_per_token": "long_context_output_range",
    "long_context_cache_read_input_token_cost": "long_context_cache_read_range",
    "long_context_cache_creation_input_token_cost": "long_context_cache_creation_range",
}


def upgrade() -> None:
    # ADD COLUMN and ADD CONSTRAINT take ACCESS EXCLUSIVE; fail fast rather
    # than queue pricing reads behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "agent_catalog_pricing",
        sa.Column("long_context_threshold_tokens", sa.Integer(), nullable=True),
    )
    for name in _TIER_RATE_COLUMN_CHECKS:
        op.add_column(
            "agent_catalog_pricing",
            sa.Column(name, sa.Numeric(precision=20, scale=12), nullable=True),
        )
    # Only list rows set a threshold; customer rows override its rates.
    op.create_check_constraint(
        op.f("ck_agent_catalog_pricing_long_context_threshold_from_list"),
        "agent_catalog_pricing",
        "(source = 'customer' AND long_context_threshold_tokens IS NULL)"
        " OR (source = 'list' AND long_context_threshold_tokens IS NOT NULL"
        " AND long_context_threshold_tokens > 0"
        " AND long_context_input_cost_per_token IS NOT NULL)"
        " OR (long_context_threshold_tokens IS NULL"
        " AND long_context_input_cost_per_token IS NULL"
        " AND long_context_output_cost_per_token IS NULL"
        " AND long_context_cache_read_input_token_cost IS NULL"
        " AND long_context_cache_creation_input_token_cost IS NULL)",
    )
    for name, check in _TIER_RATE_COLUMN_CHECKS.items():
        op.create_check_constraint(
            op.f(f"ck_agent_catalog_pricing_{check}"),
            "agent_catalog_pricing",
            f"{name} IS NULL OR ({name} >= 0 AND {name} <= 1)",
        )
    op.execute(
        "DELETE FROM agent_catalog_pricing"
        " WHERE source = 'list' AND organization_id IS NOT NULL"
    )


def downgrade() -> None:
    for check in _TIER_RATE_COLUMN_CHECKS.values():
        op.drop_constraint(
            op.f(f"ck_agent_catalog_pricing_{check}"),
            "agent_catalog_pricing",
            type_="check",
        )
    op.drop_constraint(
        op.f("ck_agent_catalog_pricing_long_context_threshold_from_list"),
        "agent_catalog_pricing",
        type_="check",
    )
    for name in reversed(_TIER_RATE_COLUMN_CHECKS):
        op.drop_column("agent_catalog_pricing", name)
    op.drop_column("agent_catalog_pricing", "long_context_threshold_tokens")
