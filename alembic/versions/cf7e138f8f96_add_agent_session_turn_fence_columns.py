"""add agent session turn fence columns

Revision ID: cf7e138f8f96
Revises: 18536cf3b5dd
Create Date: 2026-12-09 17:54:51.156238

Expand-only migration adding ``turn_generation`` (BIGINT NOT NULL DEFAULT 0)
and ``turn_claim_run_id`` (TEXT NULL) to ``agent_session`` so durable agent
turn claims can fence retries atomically. Both operations are metadata-only in
PostgreSQL 11+ (no table rewrite, no backfill). Previous app versions ignore
the new columns and continue running safely. ``downgrade()`` drops both
columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "cf7e138f8f96"
down_revision: str | None = "18536cf3b5dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Fail fast rather than queue agent_session reads behind a long transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "agent_session",
        sa.Column(
            "turn_generation",
            sa.BigInteger(),
            server_default="0",
            nullable=False,
        ),
    )
    op.add_column(
        "agent_session",
        sa.Column("turn_claim_run_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_session", "turn_claim_run_id")
    op.drop_column("agent_session", "turn_generation")
