"""add change sets

Revision ID: fa7518f68ce4
Revises: 7afda51e6af7
Create Date: 2026-12-02 22:00:00.000000

Additive only: creates ``change_set`` (who made a transaction's changes) and
adds the nullable ``case_event.change_set_id`` column. Adding a nullable
column with no default is a catalog-only change, so it does not rewrite
``case_event``. The previous app version reads neither, so it keeps working
after this migration.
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
revision: str = "fa7518f68ce4"
down_revision: str | None = "7afda51e6af7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "change_set",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("actor_type", sa.String(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column("on_behalf_of_user_id", sa.UUID(), nullable=True),
        sa.Column("via", sa.String(), nullable=True),
        sa.Column("wf_id", sa.UUID(), nullable=True),
        sa.Column("wf_exec_id", sa.String(), nullable=True),
        sa.Column("agent_session_id", sa.UUID(), nullable=True),
        sa.Column("agent_preset_id", sa.UUID(), nullable=True),
        sa.Column("agent_preset_version_id", sa.UUID(), nullable=True),
        sa.Column("tool_call_id", sa.String(), nullable=True),
        sa.Column(
            "trigger_chain",
            postgresql.ARRAY(sa.UUID()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_change_set_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "actor_type IN ('user', 'agent', 'service_account', 'system')",
            name=op.f("ck_change_set_actor_type"),
        ),
        sa.CheckConstraint(
            "via IN ('workflow', 'mcp')", name=op.f("ck_change_set_via")
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_change_set")),
    )
    op.create_index(op.f("ix_change_set_id"), "change_set", ["id"], unique=True)
    op.create_index(
        "ix_change_set_agent_session_id",
        "change_set",
        ["agent_session_id"],
        unique=False,
        postgresql_where=sa.text("agent_session_id IS NOT NULL"),
    )
    op.execute(enable_workspace_table_rls("change_set"))
    op.add_column("case_event", sa.Column("change_set_id", sa.UUID(), nullable=True))


def downgrade() -> None:
    op.drop_column("case_event", "change_set_id")
    op.execute(disable_workspace_table_rls("change_set"))
    op.drop_table("change_set")
