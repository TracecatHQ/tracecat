"""add agent session source workflow run

Revision ID: 9d3f6a1b2c57
Revises: 7b2e5f8a1c94
Create Date: 2026-12-01 16:00:00.000000

Additive only: a nullable column the previous app version never reads or
writes, so it keeps working after this upgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9d3f6a1b2c57"
down_revision: str | None = "7b2e5f8a1c94"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "agent_session",
        sa.Column("source_wf_exec_id", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("agent_session", "source_wf_exec_id")
