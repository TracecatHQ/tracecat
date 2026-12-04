"""Add security framework classification to response actions.

Adds `response_action.classification`, a non-null JSONB object that defaults to
`{}`, so existing rows and inserts from the previous app version get no
mappings. It holds a list of IDs per framework, such as
`{"defend": ["D3-NI"]}`.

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
            "classification",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("response_action", "classification")
