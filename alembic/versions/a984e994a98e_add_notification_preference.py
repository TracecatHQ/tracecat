"""add notification preference

Revision ID: a984e994a98e
Revises: 39151fafb793
Create Date: 2026-12-11 00:00:00.000000

Additive only: creates the notification_preference table. The previous app
version never reads it, so it keeps working after this upgrade.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import disable_org_table_rls, enable_org_table_rls

# revision identifiers, used by Alembic.
revision: str = "a984e994a98e"
down_revision: str | None = "39151fafb793"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notification_preference",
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
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("type", sa.String(length=64), nullable=False),
        sa.Column(
            "channel", sa.String(length=16), server_default="in_app", nullable=False
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_notification_preference_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_notification_preference_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "surrogate_id", name=op.f("pk_notification_preference")
        ),
        sa.UniqueConstraint(
            "organization_id",
            "user_id",
            "type",
            "channel",
            name="uq_notification_preference_user_type_channel",
        ),
    )
    op.create_index(
        "ix_notification_preference_user_id",
        "notification_preference",
        ["user_id"],
        unique=False,
    )
    op.execute(enable_org_table_rls("notification_preference"))


def downgrade() -> None:
    op.execute(disable_org_table_rls("notification_preference"))
    op.drop_index(
        "ix_notification_preference_user_id", table_name="notification_preference"
    )
    op.drop_table("notification_preference")
