"""add case view layout

Revision ID: 3c8e5a1d7f42
Revises: b7d2c9e41f6a
Create Date: 2026-11-30 16:00:00.000000

Additive only: adds the nullable ``case_view.layout`` column. Existing views
get null, which means "use the viewer's own layout", so they keep rendering as
before. The previous app version never reads the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3c8e5a1d7f42"
down_revision: str | None = "b7d2c9e41f6a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("case_view", sa.Column("layout", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("case_view", "layout")
