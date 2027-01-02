"""add file.uses_workspace_path

Revision ID: 3c9e5a1d7b24
Revises: 7e170362a768
Create Date: 2026-12-30 18:00:00.000000

Additive only. The server default false means the file is stored at
attachments/{sha256}, which is where the previous app version writes, so
its inserts during a deploy stay correct.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3c9e5a1d7b24"
down_revision: str | None = "7e170362a768"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "file",
        sa.Column(
            "uses_workspace_path",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("file", "uses_workspace_path")
