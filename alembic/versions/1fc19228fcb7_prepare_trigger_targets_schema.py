"""Prepare the schema for triggers that start any number of targets.

Revision ID: 1fc19228fcb7
Revises: b7d2c9e41f6a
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
  check holds for them; it is added NOT VALID and then validated, so the
  validation does not block writes.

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
down_revision: str | None = "b7d2c9e41f6a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OUTBOX_TRIGGER_FK = "fk_event_outbox_trigger_id_workspace_id_trigger"
_OUTBOX_CHECK = "ck_event_outbox_source_or_trigger"
_OUTBOX_TRIGGER_INDEX = "ix_event_outbox_trigger_id"


def upgrade() -> None:
    # Fail fast instead of queueing behind a long transaction on these tables.
    op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column(
        "webhook",
        sa.Column(
            "awaitable",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )

    op.alter_column("case_trigger", "workflow_id", nullable=True)

    op.alter_column("event_outbox", "source_id", nullable=True)
    op.add_column("event_outbox", sa.Column("trigger_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f(_OUTBOX_TRIGGER_FK),
        "event_outbox",
        "trigger",
        ["trigger_id", "workspace_id"],
        ["id", "workspace_id"],
        ondelete="CASCADE",
    )
    op.execute(
        f"ALTER TABLE event_outbox ADD CONSTRAINT {_OUTBOX_CHECK}"
        " CHECK (num_nonnulls(source_id, trigger_id) = 1) NOT VALID"
    )
    op.execute(f"ALTER TABLE event_outbox VALIDATE CONSTRAINT {_OUTBOX_CHECK}")
    op.create_index(
        op.f(_OUTBOX_TRIGGER_INDEX),
        "event_outbox",
        ["trigger_id"],
        postgresql_where=sa.text("trigger_id IS NOT NULL"),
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

    op.drop_index(op.f(_OUTBOX_TRIGGER_INDEX), table_name="event_outbox")
    op.drop_constraint(op.f(_OUTBOX_CHECK), "event_outbox", type_="check")
    op.drop_constraint(op.f(_OUTBOX_TRIGGER_FK), "event_outbox", type_="foreignkey")
    op.drop_column("event_outbox", "trigger_id")
    op.alter_column("event_outbox", "source_id", nullable=False)

    op.alter_column("case_trigger", "workflow_id", nullable=False)

    op.drop_column("webhook", "awaitable")
