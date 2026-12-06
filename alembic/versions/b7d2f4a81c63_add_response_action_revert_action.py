"""Add response action revert actions.

Revision ID: b7d2f4a81c63
Revises: a9c3e5f17b24
Create Date: 2026-12-06 16:00:00.000000

Additive: a nullable self-referencing column. The previous app version neither
reads nor writes it, so it keeps running against the migrated schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b7d2f4a81c63"
down_revision: str | None = "a9c3e5f17b24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FK = "fk_response_action_revert_action_id_response_action"
_INDEX = "ix_response_action_revert_action_id"
_CHECK = "ck_response_action_revert_action_not_self"


def upgrade() -> None:
    op.add_column(
        "response_action",
        sa.Column("revert_action_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f(_FK),
        "response_action",
        "response_action",
        ["revert_action_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f(_INDEX), "response_action", ["revert_action_id"])
    op.create_check_constraint(
        op.f(_CHECK), "response_action", "revert_action_id <> id"
    )


def downgrade() -> None:
    op.drop_constraint(op.f(_CHECK), "response_action", type_="check")
    op.drop_index(op.f(_INDEX), table_name="response_action")
    op.drop_constraint(op.f(_FK), "response_action", type_="foreignkey")
    op.drop_column("response_action", "revert_action_id")
