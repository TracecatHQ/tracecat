"""Add provisioning status, error and soft-delete columns to event_source.

Revision ID: a4c8e2f7d103
Revises: 9d3f6a1b2c57
Create Date: 2026-12-01 16:30:00.000000

Additive only: ``provisioning_status`` defaults to ``'ready'`` at the database
level so existing bring-your-own rows and the previous app version keep working
without code changes; ``provisioning_error`` and ``deleted_at`` are nullable;
the partial index covers only rows awaiting async provisioning or teardown.
Downgrade drops the index and columns cleanly.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4c8e2f7d103"
down_revision: str | None = "9d3f6a1b2c57"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROVISIONING_WORK_INDEX = "ix_event_source_provisioning_work"


def upgrade() -> None:
    op.add_column(
        "event_source",
        sa.Column(
            "provisioning_status",
            sa.String(length=16),
            server_default="ready",
            nullable=False,
        ),
    )
    op.add_column(
        "event_source",
        sa.Column("provisioning_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "event_source",
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index(
        _PROVISIONING_WORK_INDEX,
        "event_source",
        ["provisioning_status", "updated_at"],
        postgresql_where=sa.text("provisioning_status IN ('pending', 'deleting')"),
    )


def downgrade() -> None:
    op.drop_index(_PROVISIONING_WORK_INDEX, table_name="event_source")
    op.drop_column("event_source", "deleted_at")
    op.drop_column("event_source", "provisioning_error")
    op.drop_column("event_source", "provisioning_status")
