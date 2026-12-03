"""Add D3FEND technique IDs to response actions.

Adds `response_action.d3fend_techniques`, a non-null `varchar(16)[]` that
defaults to an empty array, so existing rows and inserts from the previous app
version get no techniques.

Revision ID: 3d7f2c1b9e40
Revises: 7afda51e6af7
Create Date: 2026-12-03 20:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "3d7f2c1b9e40"
down_revision: str | None = "7afda51e6af7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "response_action",
        sa.Column(
            "d3fend_techniques",
            postgresql.ARRAY(sa.String(length=16)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("response_action", "d3fend_techniques")
