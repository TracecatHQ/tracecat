"""add workflow event

Revision ID: 3fc29035be5d
Revises: b6aa55b5d6d0
Create Date: 2026-12-02 00:00:00.000000

Additive only: creates ``workflow_event`` (who created, updated, published or
deleted a workflow, and who viewed its runs, each with its change set) with
workspace RLS. The previous app version never reads it, so it keeps working
after this upgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "3fc29035be5d"
down_revision: str | None = "b6aa55b5d6d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "workflow_event"
INDEX = "ix_workflow_event_workspace_workflow_created_at_seq"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("workflow_id", sa.UUID(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("change_set_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "seq",
            sa.BigInteger(),
            sa.Identity(always=True),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_workflow_event_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workflow_event")),
    )
    op.create_index(
        INDEX,
        TABLE,
        ["workspace_id", "workflow_id", "created_at", "seq"],
        unique=False,
    )
    op.execute(enable_workspace_table_rls(TABLE))


def downgrade() -> None:
    # Destructive: deletes all workflow activity history, which no later
    # upgrade can bring back.
    op.execute(disable_workspace_table_rls(TABLE))
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_table(TABLE)
