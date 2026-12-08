"""add table schema events

Revision ID: 791ecad0edb6
Revises: cd0178e4cec9
Create Date: 2026-12-06 12:00:00.000000

Additive only: creates ``table_schema_event``, one row per change to a
table's or a column's schema. The previous app version does not read or
write it, so it keeps working after this migration.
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
revision: str = "791ecad0edb6"
down_revision: str | None = "cd0178e4cec9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "table_schema_event",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("table_id", sa.UUID(), nullable=False),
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
        sa.CheckConstraint(
            "type IN ('table_created', 'table_updated', 'table_deleted', "
            "'column_created', 'column_updated', 'column_deleted')",
            name=op.f("ck_table_schema_event_type"),
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_table_schema_event_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_table_schema_event")),
    )
    op.create_index(
        "ix_table_schema_event_workspace_table_seq",
        "table_schema_event",
        ["workspace_id", "table_id", "seq"],
        unique=False,
    )
    op.execute(enable_workspace_table_rls("table_schema_event"))


def downgrade() -> None:
    # Destructive: deletes every table's schema history, which no later
    # upgrade can bring back. Back up the database first; restoring that
    # backup is the only way to recover the history.
    op.execute(disable_workspace_table_rls("table_schema_event"))
    op.drop_index(
        "ix_table_schema_event_workspace_table_seq", table_name="table_schema_event"
    )
    op.drop_table("table_schema_event")
