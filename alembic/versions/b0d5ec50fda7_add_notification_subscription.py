"""add notification subscription

Revision ID: b0d5ec50fda7
Revises: c4e7a2d91b05
Create Date: 2026-12-11 00:00:00.000000

Additive only: creates the notification_subscription table. The previous app
version never reads it, so it keeps working after this upgrade.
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
revision: str = "b0d5ec50fda7"
down_revision: str | None = "c4e7a2d91b05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_subscription",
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
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "resource_type",
            sa.Enum(
                "case",
                "workflow",
                "agent_preset",
                name="notificationresourcetype",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("resource_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "subscribed",
                "muted",
                name="subscriptionstate",
                native_enum=False,
                length=16,
            ),
            nullable=False,
        ),
        sa.Column(
            "reason",
            sa.Enum(
                "creator",
                "assignee",
                "commenter",
                "owner",
                "manual",
                name="subscriptionreason",
                native_enum=False,
                length=16,
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_notification_subscription_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_notification_subscription_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "surrogate_id", name=op.f("pk_notification_subscription")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "resource_type",
            "resource_id",
            "user_id",
            name="uq_notification_subscription_resource_user",
        ),
    )
    op.create_index(
        op.f("ix_notification_subscription_id"),
        "notification_subscription",
        ["id"],
        unique=True,
    )
    op.create_index(
        "ix_notification_subscription_subscribed",
        "notification_subscription",
        ["workspace_id", "resource_type", "resource_id"],
        unique=False,
        postgresql_where=sa.text("state = 'subscribed'"),
    )
    op.create_index(
        "ix_notification_subscription_user_id",
        "notification_subscription",
        ["user_id"],
        unique=False,
    )
    op.execute(enable_workspace_table_rls("notification_subscription"))


def downgrade() -> None:
    op.execute(disable_workspace_table_rls("notification_subscription"))
    op.drop_index(
        "ix_notification_subscription_user_id",
        table_name="notification_subscription",
    )
    op.drop_index(
        "ix_notification_subscription_subscribed",
        table_name="notification_subscription",
    )
    op.drop_index(
        op.f("ix_notification_subscription_id"),
        table_name="notification_subscription",
    )
    op.drop_table("notification_subscription")
