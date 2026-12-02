"""add workflow event

Revision ID: c7e2a9d41b58
Revises: a13ab93d3aee
Create Date: 2026-12-02 00:00:00.000000

Additive only: creates ``workflow_event`` (who created, updated or published a
workflow, and who viewed its runs) with workspace RLS. The previous app version
never reads it, so it keeps working after this upgrade. Downgrade drops the
table and the activity recorded since.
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
revision: str = "c7e2a9d41b58"
down_revision: str | None = "a13ab93d3aee"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "workflow_event"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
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
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("type", sa.String(length=64), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workflow_id"],
            ["workflow.id"],
            name=op.f("fk_workflow_event_workflow_id_workflow"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_workflow_event_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_workflow_event")),
    )
    op.create_index(op.f("ix_workflow_event_id"), TABLE, ["id"], unique=True)
    op.create_index(
        "ix_workflow_event_workflow_created_at",
        TABLE,
        ["workspace_id", "workflow_id", "created_at"],
        unique=False,
    )
    op.execute(enable_workspace_table_rls(TABLE))


def downgrade() -> None:
    op.execute(disable_workspace_table_rls(TABLE))
    op.drop_index("ix_workflow_event_workflow_created_at", table_name=TABLE)
    op.drop_index(op.f("ix_workflow_event_id"), table_name=TABLE)
    op.drop_table(TABLE)
