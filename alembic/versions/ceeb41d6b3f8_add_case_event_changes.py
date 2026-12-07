"""add case event changes

Revision ID: ceeb41d6b3f8
Revises: 791ecad0edb6
Create Date: 2026-12-06 09:00:00.000000

Expand only. Creates ``case_event_change`` (one row per field a case event
changed, with its old and new value), adds four case event types, and drops
the foreign key from ``case_event.case_id`` to ``case`` so a deleted case keeps
its events. The column and the index that leads with it stay.

The previous app version keeps working: it never reads the new table, and it
still deletes a single case's events through its ORM cascade. Like every new
enum value, events of the new types make the previous version's case feed
fail to parse them, so the downgrade deletes them.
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
revision: str = "ceeb41d6b3f8"
down_revision: str | None = "791ecad0edb6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_EVENT_TYPES = (
    "CASE_DELETED",
    "DESCRIPTION_CHANGED",
    "TASK_UPDATED",
    "DURATION_CHANGED",
)


def upgrade() -> None:
    for value in _NEW_EVENT_TYPES:
        op.execute(f"ALTER TYPE caseeventtype ADD VALUE IF NOT EXISTS '{value}'")

    op.create_table(
        "case_event_change",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column("change_set_id", sa.UUID(), nullable=True),
        sa.Column("field_key", sa.Text(), nullable=False),
        sa.Column("old_value", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("new_value", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_event_change_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_event_change")),
    )
    # Values are JSON documents that compress well; lz4 is faster than pglz.
    # It needs PostgreSQL built with lz4; elsewhere the default stays.
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE 'ALTER TABLE public.case_event_change '
                'ALTER COLUMN old_value SET COMPRESSION lz4, '
                'ALTER COLUMN new_value SET COMPRESSION lz4';
        EXCEPTION WHEN feature_not_supported OR syntax_error THEN
            RAISE NOTICE 'lz4 is unavailable; case_event_change uses the default compression';
        END $$;
        """
    )
    op.create_index(
        "ix_case_event_change_case_field_created",
        "case_event_change",
        ["case_id", "field_key", "created_at"],
    )
    op.create_index(
        "ix_case_event_change_workspace_field_created",
        "case_event_change",
        ["workspace_id", "field_key", "created_at"],
    )
    op.create_index(
        "ix_case_event_change_created_at_brin",
        "case_event_change",
        ["created_at"],
        postgresql_using="brin",
    )
    op.execute(enable_workspace_table_rls("case_event_change"))

    # Dropping a foreign key briefly locks both tables; fail fast rather than
    # queue every case read behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE case_event DROP CONSTRAINT IF EXISTS fk_case_event_case_id_case"
    )


def downgrade() -> None:
    # Destructive: deletes every case change line, the events of deleted
    # cases and the events of the new types, which no later upgrade can bring
    # back. Back up the database first; restoring that backup is the only way
    # to recover the history.
    # The previous app version cannot parse the new event types, and the
    # foreign key cannot come back while events of deleted cases remain.
    values = ", ".join(f"'{value}'" for value in _NEW_EVENT_TYPES)
    op.execute(f"DELETE FROM case_event WHERE type IN ({values})")
    op.execute(
        "DELETE FROM case_event AS e WHERE NOT EXISTS "
        '(SELECT 1 FROM "case" AS c WHERE c.id = e.case_id)'
    )
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_foreign_key(
        op.f("fk_case_event_case_id_case"),
        "case_event",
        "case",
        ["case_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.execute(disable_workspace_table_rls("case_event_change"))
    op.drop_index(
        "ix_case_event_change_created_at_brin", table_name="case_event_change"
    )
    op.drop_index(
        "ix_case_event_change_case_field_created", table_name="case_event_change"
    )
    op.drop_index(
        "ix_case_event_change_workspace_field_created",
        table_name="case_event_change",
    )
    op.drop_table("case_event_change")
    # PostgreSQL cannot drop enum values, so the new caseeventtype values stay.
