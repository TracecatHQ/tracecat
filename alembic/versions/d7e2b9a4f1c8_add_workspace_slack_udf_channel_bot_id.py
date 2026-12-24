"""Add workspace.slack_udf_channel_bot_id column.

Revision ID: d7e2b9a4f1c8
Revises: c4f8a2e1d9b3
Create Date: 2026-12-23 19:45:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7e2b9a4f1c8"
down_revision: str | None = "c4f8a2e1d9b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FK_NAME = "fk_workspace_slack_udf_channel_bot_id_agent_channel_bot"


def upgrade() -> None:
    op.add_column(
        "workspace",
        sa.Column("slack_udf_channel_bot_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        _FK_NAME,
        "workspace",
        "agent_channel_bot",
        ["slack_udf_channel_bot_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, "workspace", type_="foreignkey")
    op.drop_column("workspace", "slack_udf_channel_bot_id")
