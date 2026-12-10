"""Add trigger extension tables and trigger-to-trigger bindings.

Revision ID: 3c1877c71824
Revises: 18536cf3b5dd
Create Date: 2026-12-10 12:00:00.000000

Expand only. Nothing in Tracecat writes the new shapes; an installed trigger
extension does.

- ``trigger_extension_config``: the settings of a trigger whose kind an
  extension defines, one row per trigger. Workspace RLS.
- ``trigger_emission_receipt``: one row per emission an extension queued in
  ``event_outbox``, unique per ``(trigger_id, emission_key)``. Workspace RLS.
- ``trigger_binding.target_trigger_id``: nullable, a same-workspace key to
  ``trigger`` (cascade), so a binding of an extension's target type can feed
  another trigger. The ``target`` check is widened to allow that shape and
  now also requires the built-in shapes to leave the column NULL.
- ``event_outbox``: a partial unique index on ``(trigger_id, occurrence_key)``.
  Webhook and table events use random occurrence keys, so existing rows hold.

Three steps, each idempotent so a failed upgrade can be retried:

1. A transaction of catalog changes only: the new tables, the column, and the
   key and the widened check (as ``ck_trigger_binding_target_v2``) added NOT
   VALID. Its locks are brief.
2. Autocommit: validate the key and the check (SHARE UPDATE EXCLUSIVE), and
   build the indexes concurrently, so ingest and the dispatcher keep writing.
3. A transaction that drops the old check and renames the new one in its
   place, so no moment passes without a check.

The previous app version keeps working: it never reads the new tables or
column, and its bindings (column left NULL) pass the widened check.

Downgrade refuses to run once a binding feeds another trigger, since the
previous check cannot hold it. Delete those bindings first, or restore the
database from a backup taken before this revision.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import enable_workspace_table_rls

revision: str = "3c1877c71824"
down_revision: str | None = "18536cf3b5dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONFIG = "trigger_extension_config"
_RECEIPT = "trigger_emission_receipt"
_BINDING_FK = "fk_trigger_binding_target_trigger_id_workspace_id_trigger"
_CHECK = "ck_trigger_binding_target"
_NEW_CHECK = "ck_trigger_binding_target_v2"
_OUTBOX_KEY = "uq_event_outbox_trigger_id_occurrence_key"
_BINDING_KEY = "uq_trigger_binding_trigger_id_target_trigger_id"
_BINDING_INDEX = "ix_trigger_binding_target_trigger_id"

_OLD_CHECK_SQL = (
    "(target_type = 'workflow' AND workflow_id IS NOT NULL"
    " AND agent_preset_id IS NULL AND instruction IS NULL)"
    " OR (target_type = 'agent' AND agent_preset_id IS NOT NULL"
    " AND workflow_id IS NULL AND instruction IS NOT NULL)"
)
# The same text as ``TRIGGER_BINDING_TARGET_CHECK`` in the models, copied so
# this revision never changes with them.
_NEW_CHECK_SQL = (
    "(target_type = 'workflow' AND workflow_id IS NOT NULL"
    " AND agent_preset_id IS NULL AND instruction IS NULL"
    " AND target_trigger_id IS NULL)"
    " OR (target_type = 'agent' AND agent_preset_id IS NOT NULL"
    " AND workflow_id IS NULL AND instruction IS NOT NULL"
    " AND target_trigger_id IS NULL)"
    " OR (target_type NOT IN ('workflow', 'agent')"
    " AND target_type ~ '^[a-z][a-z0-9_]{0,15}$'"
    " AND target_trigger_id IS NOT NULL AND target_trigger_id <> trigger_id"
    " AND workflow_id IS NULL AND agent_preset_id IS NULL AND instruction IS NULL)"
)

# (name, table, definition) of each index built concurrently in step 2.
_INDEXES = (
    (
        _OUTBOX_KEY,
        "CREATE UNIQUE INDEX CONCURRENTLY {name} ON event_outbox"
        " (trigger_id, occurrence_key) WHERE trigger_id IS NOT NULL",
    ),
    (
        _BINDING_KEY,
        "CREATE UNIQUE INDEX CONCURRENTLY {name} ON trigger_binding"
        " (trigger_id, target_trigger_id)",
    ),
    (
        _BINDING_INDEX,
        "CREATE INDEX CONCURRENTLY {name} ON trigger_binding"
        " (target_trigger_id) WHERE target_trigger_id IS NOT NULL",
    ),
)


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name,
        sa.TIMESTAMP(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )


def _keys(table: str) -> list[sa.ForeignKeyConstraint]:
    """The workspace key and the same-workspace key to the row's trigger."""
    return [
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f(f"fk_{table}_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["trigger_id", "workspace_id"],
            ["trigger.id", "trigger.workspace_id"],
            name=op.f(f"fk_{table}_trigger_id_workspace_id_trigger"),
            ondelete="CASCADE",
        ),
    ]


def _create_tables() -> None:
    """Create the two tables with their RLS policy, unless they exist."""
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if _CONFIG not in existing:
        op.create_table(
            _CONFIG,
            sa.Column("trigger_id", sa.UUID(), nullable=False),
            sa.Column("workspace_id", sa.UUID(), nullable=False),
            sa.Column("extension_name", sa.String(length=64), nullable=False),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column(
                "config",
                postgresql.JSONB(astext_type=sa.Text()),
                server_default=sa.text("'{}'::jsonb"),
                nullable=False,
            ),
            _timestamp("created_at"),
            _timestamp("updated_at"),
            *_keys(_CONFIG),
            sa.PrimaryKeyConstraint("trigger_id", name=op.f(f"pk_{_CONFIG}")),
        )
        op.create_index(
            op.f(f"ix_{_CONFIG}_workspace_id_kind"), _CONFIG, ["workspace_id", "kind"]
        )
        op.execute(enable_workspace_table_rls(_CONFIG))
    if _RECEIPT not in existing:
        op.create_table(
            _RECEIPT,
            sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
            sa.Column("workspace_id", sa.UUID(), nullable=False),
            sa.Column("trigger_id", sa.UUID(), nullable=False),
            sa.Column("emission_key", sa.String(length=128), nullable=False),
            sa.Column("fingerprint", sa.String(length=128), nullable=True),
            sa.Column(
                "generation", sa.BigInteger(), server_default="0", nullable=False
            ),
            _timestamp("created_at"),
            *_keys(_RECEIPT),
            sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_RECEIPT}")),
            sa.UniqueConstraint(
                "trigger_id",
                "emission_key",
                name=op.f(f"uq_{_RECEIPT}_trigger_id_emission_key"),
            ),
        )
        op.create_index(
            op.f(f"ix_{_RECEIPT}_workspace_id_created_at"),
            _RECEIPT,
            ["workspace_id", "created_at"],
        )
        op.execute(enable_workspace_table_rls(_RECEIPT))


def _add_binding_constraint_not_valid(name: str, definition: str) -> None:
    """Add a constraint to ``trigger_binding`` unchecked, unless it exists."""
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{name}' AND conrelid = 'trigger_binding'::regclass
            ) THEN
                ALTER TABLE trigger_binding ADD CONSTRAINT "{name}"
                    {definition} NOT VALID;
            END IF;
        END
        $$
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _create_tables()
    op.execute(
        "ALTER TABLE trigger_binding ADD COLUMN IF NOT EXISTS target_trigger_id UUID"
    )
    _add_binding_constraint_not_valid(
        _BINDING_FK,
        "FOREIGN KEY (target_trigger_id, workspace_id)"
        ' REFERENCES "trigger" (id, workspace_id) ON DELETE CASCADE',
    )
    # A retry after step 3 renamed it finds no v2 and adds it again; step 3
    # then swaps it in once more.
    _add_binding_constraint_not_valid(_NEW_CHECK, f"CHECK ({_NEW_CHECK_SQL})")

    with op.get_context().autocommit_block():
        # SET LOCAL ended with the first transaction. A session timeout keeps
        # a blocked step failing (and retryable) instead of waiting forever.
        op.execute("SET lock_timeout = '10s'")
        try:
            for name in (_BINDING_FK, _NEW_CHECK):
                op.execute(f'ALTER TABLE trigger_binding VALIDATE CONSTRAINT "{name}"')
            bind = op.get_bind()
            for name, definition in _INDEXES:
                # Inspect pg_index so a retry keeps valid unique indexes intact
                # (no duplicate window) and rebuilds only an invalid leftover.
                valid = bind.scalar(
                    sa.text(
                        "SELECT i.indisvalid"
                        " FROM pg_index i"
                        " JOIN pg_class c ON c.oid = i.indexrelid"
                        " WHERE c.relname = :name"
                        " AND pg_table_is_visible(c.oid)"
                    ),
                    {"name": name},
                )
                if valid is True:
                    continue
                if valid is False:
                    op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
                op.execute(definition.format(name=f'"{name}"'))
        finally:
            op.execute("RESET lock_timeout")

    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{_NEW_CHECK}'
                AND conrelid = 'trigger_binding'::regclass
            ) THEN
                ALTER TABLE trigger_binding DROP CONSTRAINT IF EXISTS "{_CHECK}";
                ALTER TABLE trigger_binding
                    RENAME CONSTRAINT "{_NEW_CHECK}" TO "{_CHECK}";
            END IF;
        END
        $$
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    feeding = op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM trigger_binding WHERE target_trigger_id IS NOT NULL"
        )
    )
    if feeding:
        raise NotImplementedError(
            f"Cannot downgrade: {feeding} trigger_binding rows feed another"
            " trigger, which the previous schema cannot hold. Delete those"
            " bindings, or restore the database from a backup taken before"
            f" revision {revision}."
        )
    op.execute(f'ALTER TABLE trigger_binding DROP CONSTRAINT IF EXISTS "{_CHECK}"')
    op.execute(f'ALTER TABLE trigger_binding DROP CONSTRAINT IF EXISTS "{_NEW_CHECK}"')
    op.execute(
        f'ALTER TABLE trigger_binding ADD CONSTRAINT "{_CHECK}" CHECK ({_OLD_CHECK_SQL})'
    )
    for name, _ in _INDEXES:
        op.execute(f'DROP INDEX IF EXISTS "{name}"')
    op.execute(f'ALTER TABLE trigger_binding DROP CONSTRAINT IF EXISTS "{_BINDING_FK}"')
    op.execute("ALTER TABLE trigger_binding DROP COLUMN IF EXISTS target_trigger_id")
    op.execute(f'DROP TABLE IF EXISTS "{_RECEIPT}"')
    op.execute(f'DROP TABLE IF EXISTS "{_CONFIG}"')
