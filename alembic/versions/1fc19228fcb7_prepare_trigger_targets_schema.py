"""Prepare the schema for triggers that start any number of targets.

Revision ID: 1fc19228fcb7
Revises: 3c8e5a1d7f42
Create Date: 2026-11-30 12:00:00.000000

Expand only. Nothing writes the new shapes yet; later releases do, behind the
``trigger_targets`` entitlement.

- ``webhook.awaitable`` (wait mode): boolean, NOT NULL, server default true.
  Every existing webhook gets true, which is today's behaviour. Adding a
  column with a constant default is a catalog change; rows are not rewritten.
- ``case_trigger.workflow_id`` drops NOT NULL, so a case trigger can later
  exist with no workflow of its own. The unique key stays (Postgres allows
  many NULLs).
- ``event_outbox.source_id`` becomes nullable and ``event_outbox.trigger_id``
  is added (same-workspace key to ``trigger``, cascade), with a check that a
  row has exactly one of the two. A webhook event has no source and is
  recorded against its trigger. Existing rows all have a source, so the
  check holds for them.

The first transaction holds only catalog changes (a constant default is not
a rewrite; the key and the check are added NOT VALID), so its locks are
brief. The key and the check are then validated, and the index built
concurrently, outside it, so ingest and the dispatcher keep writing
``event_outbox`` meanwhile. Every step is idempotent, so a failed upgrade can
be retried.

The previous app version keeps working: it never reads ``awaitable`` and gets
the default when it inserts a webhook, always sets ``case_trigger.workflow_id``
and ``event_outbox.source_id``, and never sets ``trigger_id``.

Downgrade restores the previous schema. It refuses to run once rows exist
that the previous schema cannot hold (a case trigger without a workflow, or an
outbox row without a source), because restoring NOT NULL would need deleting
them. Delete or restore those rows first, or restore the database from a
backup taken before this revision.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "1fc19228fcb7"
down_revision: str | None = "3c8e5a1d7f42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OUTBOX_TRIGGER_FK = "fk_event_outbox_trigger_id_workspace_id_trigger"
_OUTBOX_CHECK = "ck_event_outbox_source_or_trigger"
_OUTBOX_TRIGGER_INDEX = "ix_event_outbox_trigger_id"


def upgrade() -> None:
    # Two transactions (the autocommit block commits the first), so each step
    # is idempotent and a failed upgrade can be retried. The first holds only
    # catalog changes: their locks are brief, and fail fast rather than queue
    # ingest and dispatcher writes behind a long transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE webhook ADD COLUMN IF NOT EXISTS awaitable BOOLEAN"
        " NOT NULL DEFAULT true"
    )
    op.execute("ALTER TABLE case_trigger ALTER COLUMN workflow_id DROP NOT NULL")
    op.execute("ALTER TABLE event_outbox ALTER COLUMN source_id DROP NOT NULL")
    op.execute("ALTER TABLE event_outbox ADD COLUMN IF NOT EXISTS trigger_id UUID")
    _add_constraint_not_valid(
        _OUTBOX_TRIGGER_FK,
        "FOREIGN KEY (trigger_id, workspace_id)"
        ' REFERENCES "trigger" (id, workspace_id) ON DELETE CASCADE',
    )
    _add_constraint_not_valid(
        _OUTBOX_CHECK, "CHECK (num_nonnulls(source_id, trigger_id) = 1)"
    )

    with op.get_context().autocommit_block():
        # SET LOCAL ended with the first transaction. A session timeout keeps
        # a blocked step failing (and retryable) instead of waiting forever.
        op.execute("SET lock_timeout = '10s'")
        try:
            # VALIDATE takes SHARE UPDATE EXCLUSIVE here: no blocking of reads
            # or writes during its scan.
            op.execute(
                f'ALTER TABLE event_outbox VALIDATE CONSTRAINT "{_OUTBOX_CHECK}"'
            )
            op.execute(
                f'ALTER TABLE event_outbox VALIDATE CONSTRAINT "{_OUTBOX_TRIGGER_FK}"'
            )
            # A failed concurrent build leaves an invalid index; rebuild it so
            # a retry never adopts one.
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_OUTBOX_TRIGGER_INDEX}"')
            op.execute(
                f'CREATE INDEX CONCURRENTLY "{_OUTBOX_TRIGGER_INDEX}"'
                " ON event_outbox (trigger_id) WHERE trigger_id IS NOT NULL"
            )
        finally:
            op.execute("RESET lock_timeout")


def _add_constraint_not_valid(name: str, definition: str) -> None:
    """Add a constraint to ``event_outbox`` unchecked, unless it exists."""
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{name}' AND conrelid = 'event_outbox'::regclass
            ) THEN
                ALTER TABLE event_outbox ADD CONSTRAINT "{name}"
                    {definition} NOT VALID;
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    bind = op.get_bind()
    blocking = bind.execute(
        sa.text(
            "SELECT"
            " (SELECT count(*) FROM case_trigger WHERE workflow_id IS NULL),"
            " (SELECT count(*) FROM event_outbox WHERE source_id IS NULL)"
        )
    ).one()
    if blocking[0] or blocking[1]:
        raise NotImplementedError(
            "Cannot downgrade: "
            f"{blocking[0]} case_trigger rows have no workflow_id and "
            f"{blocking[1]} event_outbox rows have no source_id. The previous "
            "schema requires both. Delete those rows, or restore the database "
            "from a backup taken before revision 1fc19228fcb7."
        )

    op.execute(f'DROP INDEX IF EXISTS "{_OUTBOX_TRIGGER_INDEX}"')
    op.execute(f'ALTER TABLE event_outbox DROP CONSTRAINT IF EXISTS "{_OUTBOX_CHECK}"')
    op.execute(
        f'ALTER TABLE event_outbox DROP CONSTRAINT IF EXISTS "{_OUTBOX_TRIGGER_FK}"'
    )
    op.execute("ALTER TABLE event_outbox DROP COLUMN IF EXISTS trigger_id")
    op.execute("ALTER TABLE event_outbox ALTER COLUMN source_id SET NOT NULL")
    op.execute("ALTER TABLE case_trigger ALTER COLUMN workflow_id SET NOT NULL")
    op.execute("ALTER TABLE webhook DROP COLUMN IF EXISTS awaitable")
