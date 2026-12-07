"""add agent peer groups

Revision ID: cd0178e4cec9
Revises: 18cf609a1822
Create Date: 2026-12-06 20:22:34.790822

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

revision: str = "cd0178e4cec9"
down_revision: str | None = "18cf609a1822"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("agent_peer_group", "agent_peer_group_member", "agent_peer_message")


def upgrade() -> None:
    op.create_table(
        "agent_peer_group",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("max_hops", sa.Integer(), nullable=False),
        sa.Column("max_turns", sa.Integer(), nullable=False),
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
        sa.CheckConstraint(
            "max_hops >= 1", name=op.f("ck_agent_peer_group_max_hops_positive")
        ),
        sa.CheckConstraint(
            "max_turns >= 1", name=op.f("ck_agent_peer_group_max_turns_positive")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["user.id"],
            name=op.f("fk_agent_peer_group_created_by_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_agent_peer_group_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_agent_peer_group")),
        sa.UniqueConstraint(
            "id", "workspace_id", name=op.f("uq_agent_peer_group_id_workspace_id")
        ),
        sa.UniqueConstraint(
            "workspace_id", "name", name=op.f("uq_agent_peer_group_workspace_id_name")
        ),
    )
    op.create_index(
        op.f("ix_agent_peer_group_id"), "agent_peer_group", ["id"], unique=True
    )

    op.create_table(
        "agent_peer_group_member",
        sa.Column("session_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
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
            ["group_id", "workspace_id"],
            ["agent_peer_group.id", "agent_peer_group.workspace_id"],
            name=op.f(
                "fk_agent_peer_group_member_group_id_workspace_id_agent_peer_group"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            name=op.f(
                "fk_agent_peer_group_member_session_id_workspace_id_agent_session"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_agent_peer_group_member_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("session_id", name=op.f("pk_agent_peer_group_member")),
    )
    op.create_index(
        "ix_agent_peer_group_member_group_created",
        "agent_peer_group_member",
        ["group_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_agent_peer_group_member_workspace_id"),
        "agent_peer_group_member",
        ["workspace_id"],
        unique=False,
    )

    op.create_table(
        "agent_peer_message",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("from_session_id", sa.UUID(), nullable=False),
        sa.Column("to_session_id", sa.UUID(), nullable=False),
        sa.Column("hop_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "hop_count >= 1", name=op.f("ck_agent_peer_message_hop_count_positive")
        ),
        sa.ForeignKeyConstraint(
            ["from_session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            name=op.f(
                "fk_agent_peer_message_from_session_id_workspace_id_agent_session"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id", "workspace_id"],
            ["agent_peer_group.id", "agent_peer_group.workspace_id"],
            name=op.f("fk_agent_peer_message_group_id_workspace_id_agent_peer_group"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["to_session_id", "workspace_id"],
            ["agent_session.id", "agent_session.workspace_id"],
            name=op.f("fk_agent_peer_message_to_session_id_workspace_id_agent_session"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_agent_peer_message_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_peer_message")),
    )
    op.create_index(
        "ix_agent_peer_message_from_session_id",
        "agent_peer_message",
        ["from_session_id"],
        unique=False,
    )
    op.create_index(
        "ix_agent_peer_message_group_created",
        "agent_peer_message",
        ["group_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_agent_peer_message_to_created",
        "agent_peer_message",
        ["to_session_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_agent_peer_message_workspace_id"),
        "agent_peer_message",
        ["workspace_id"],
        unique=False,
    )

    for table in TABLES:
        op.execute(enable_workspace_table_rls(table))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(disable_workspace_table_rls(table))
    op.drop_table("agent_peer_message")
    op.drop_table("agent_peer_group_member")
    op.drop_table("agent_peer_group")
