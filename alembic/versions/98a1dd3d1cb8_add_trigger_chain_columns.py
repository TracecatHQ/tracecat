"""Add the trigger chain to event_outbox and agent_session.

Revision ID: 98a1dd3d1cb8
Revises: 1fc19228fcb7
Create Date: 2026-11-30 12:00:00.000000

Expand only. Adds ``event_outbox.chain`` and ``agent_session.trigger_chain``:
the IDs of the triggers that led to the event or the session, oldest first
(``tracecat.triggers.chain``). Both are ``uuid[] NOT NULL DEFAULT '{}'``.

A constant default makes adding the column a catalog change on PostgreSQL 11
and later: existing rows read the default and are not rewritten. Code of the
previous release does not name the columns, so its inserts get the empty
default and its reads ignore them.

Downgrade drops both columns. Nothing reads them to decide anything in this
release, so the only loss is the recorded chains.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "98a1dd3d1cb8"
down_revision: str | None = "1fc19228fcb7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Fail fast instead of queueing ahead of the dispatcher and agent turns.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table, column in (
        ("event_outbox", "chain"),
        ("agent_session", "trigger_chain"),
    ):
        op.add_column(
            table,
            sa.Column(
                column,
                postgresql.ARRAY(sa.UUID()),
                server_default="{}",
                nullable=False,
            ),
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("agent_session", "trigger_chain")
    op.drop_column("event_outbox", "chain")
