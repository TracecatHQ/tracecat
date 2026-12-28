"""add user_mentioned case event type

Revision ID: a4c81f7e2d96
Revises: d7e2b9a4f1c8
Create Date: 2026-12-28 09:00:00.000000

Expand only. Adds the case event a comment records when it mentions workspace
members. Like every new enum value, events of this type make the previous app
version's case feed fail to parse them, so the downgrade deletes them.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4c81f7e2d96"
down_revision: str | None = "d7e2b9a4f1c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE caseeventtype ADD VALUE IF NOT EXISTS 'USER_MENTIONED'")


def downgrade() -> None:
    # Deletes the mention events; the comments and their mentions stay.
    # PostgreSQL cannot drop enum values, so the new caseeventtype value stays.
    op.execute("DELETE FROM case_event WHERE type = 'USER_MENTIONED'")
