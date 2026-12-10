"""Add running LLM usage totals to agent sessions and customer catalog rates.

Expand-only: new NOT NULL columns carry a server default of 0 and
``agent_catalog.customer_rates`` is nullable, so the previous app version keeps
writing both tables unchanged.

Revision ID: c4e7a2d91b05
Revises: cf7e138f8f96
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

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
    # than queue session and catalog reads behind a long-running transaction.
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
    op.add_column(
        "agent_catalog",
        sa.Column(
            "customer_rates",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_catalog", "customer_rates")
    op.drop_column("agent_session", "cost_usd")
    for name in reversed(_COUNT_COLUMNS):
        op.drop_column("agent_session", name)
