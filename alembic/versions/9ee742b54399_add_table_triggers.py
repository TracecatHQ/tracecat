"""Add table triggers.

Revision ID: 9ee742b54399
Revises: 3c8e5a1d7f42
Create Date: 2026-11-30 12:00:00.000000

Expand only:

- Adds a unique ``(id, workspace_id)`` key on ``tables``, the target of a
  same-workspace foreign key. ``id`` is already unique, so no row can violate
  it; the build locks ``tables`` (one metadata row per user table) briefly.
- Creates ``table_trigger``, the settings of the ``table`` trigger kind: the
  table, the row changes it fires on, and a filter. Its rows cascade from
  their ``trigger`` row and from the table, which must be in its workspace. A database trigger deletes the
  ``trigger`` row when its settings row goes, so deleting a table never
  leaves a trigger without settings.
- Adds ``event_outbox.trigger_ids`` (empty by default): the triggers a table
  event matched when it was written.
- Makes ``event_outbox.source_id`` nullable: a table event has no source.

Rolling deploy: the previous release never writes these rows or columns, and
nothing in this release writes table events yet. The ``event_outbox`` changes
are catalog-only (a column with a constant default, a dropped NOT NULL), so no
row of it is scanned or rewritten.

The downgrade deletes the ``table`` triggers with their bindings and settings
(the previous release cannot read that kind) and every outbox row without a
source, then drops what the upgrade added.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

revision: str = "9ee742b54399"
down_revision: str | None = "3c8e5a1d7f42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "table_trigger"
_SYNC_TRIGGER = "trg_table_trigger_sync"
_SYNC_FUNCTION = "tracecat_table_trigger_sync_v1"

# Tests install the function and trigger from these, so they cannot drift from
# what deployments run.
SYNC_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION public.{_SYNC_FUNCTION}()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $sync$
BEGIN
    DELETE FROM public."trigger"
    WHERE id = OLD.trigger_id AND workspace_id = OLD.workspace_id;
    RETURN NULL;
END
$sync$
"""
SYNC_TRIGGER_SQL = (
    f"CREATE TRIGGER {_SYNC_TRIGGER}"
    f" AFTER DELETE ON public.{_TABLE}"
    f" FOR EACH ROW EXECUTE FUNCTION public.{_SYNC_FUNCTION}()"
)
DROP_SYNC_TRIGGER_SQL = f"DROP TRIGGER IF EXISTS {_SYNC_TRIGGER} ON public.{_TABLE}"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_unique_constraint(
        op.f("uq_tables_id_workspace_id"), "tables", ["id", "workspace_id"]
    )
    op.create_table(
        _TABLE,
        sa.Column("trigger_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("table_id", sa.UUID(), nullable=False),
        sa.Column("operations", postgresql.ARRAY(sa.String(length=16)), nullable=False),
        sa.Column("filter", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint(
            "cardinality(operations) > 0", name=op.f("ck_table_trigger_operations")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_table_trigger_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            name=op.f("fk_table_trigger_trigger_id_workspace_id_trigger"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["table_id", "workspace_id"],
            ["tables.id", "tables.workspace_id"],
            name=op.f("fk_table_trigger_table_id_workspace_id_tables"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("trigger_id", name=op.f("pk_table_trigger")),
    )
    op.create_index("ix_table_trigger_table_id", _TABLE, ["table_id"])
    op.execute(enable_workspace_table_rls(_TABLE))
    op.execute(SYNC_FUNCTION_SQL)
    op.execute(DROP_SYNC_TRIGGER_SQL)
    op.execute(SYNC_TRIGGER_SQL)

    op.add_column(
        "event_outbox",
        sa.Column(
            "trigger_ids",
            postgresql.ARRAY(sa.UUID()),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
    )
    op.alter_column("event_outbox", "source_id", nullable=True)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # The previous release requires a source on every row.
    op.execute("DELETE FROM event_outbox WHERE source_id IS NULL")
    op.alter_column("event_outbox", "source_id", nullable=False)
    op.drop_column("event_outbox", "trigger_ids")

    op.execute(DROP_SYNC_TRIGGER_SQL)
    op.execute(f"DROP FUNCTION IF EXISTS public.{_SYNC_FUNCTION}()")
    # The previous release has no table kind and leaves such rows out; delete
    # them so a later upgrade starts clean. Bindings and settings cascade.
    op.execute("""DELETE FROM "trigger" WHERE kind = 'table'""")
    op.execute(disable_workspace_table_rls(_TABLE))
    op.drop_table(_TABLE)
    op.drop_constraint(op.f("uq_tables_id_workspace_id"), "tables", type_="unique")
