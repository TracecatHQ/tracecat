"""Add agent_session.is_shared; keep sessions when their creator is deleted.

`is_shared` replaces the ownerless (`created_by IS NULL`) and workflow rules as
the only thing that shares a session. The backfill applies the creation rule to
existing rows: sessions without a user, and workflow sessions except a user's
fork, which stays theirs.

`created_by` becomes ON DELETE SET NULL, so a deleted user's sessions survive
for audit; private ones stay private.

Revision ID: 3c8e1f2a9b47
Revises: fa7518f68ce4
Create Date: 2026-12-07 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "3c8e1f2a9b47"
down_revision: str | None = "fa7518f68ce4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FK_NAME = "fk_agent_session_created_by_user"
_INDEX = "ix_agent_session_created_by"


def _replace_created_by_fk(on_delete: str) -> None:
    # NOT VALID skips the full-table scan under ACCESS EXCLUSIVE; existing rows
    # already satisfy the same key.
    op.execute(
        f"""
        ALTER TABLE agent_session
            DROP CONSTRAINT IF EXISTS {_FK_NAME},
            ADD CONSTRAINT {_FK_NAME} FOREIGN KEY (created_by)
                REFERENCES "user" (id) ON DELETE {on_delete} NOT VALID
        """
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE agent_session "
        "ADD COLUMN IF NOT EXISTS is_shared BOOLEAN NOT NULL DEFAULT false"
    )
    _replace_created_by_fk("SET NULL")
    # Outside the migration transaction, so the backfill takes row locks and
    # VALIDATE takes SHARE UPDATE EXCLUSIVE, not the ALTER's ACCESS EXCLUSIVE.
    with op.get_context().autocommit_block():
        op.execute(
            """
            UPDATE agent_session SET is_shared = true
            WHERE NOT is_shared
              AND (
                created_by IS NULL
                OR (entity_type = 'workflow' AND forked_from_session_id IS NULL)
              )
            """
        )
        op.execute(f"ALTER TABLE agent_session VALIDATE CONSTRAINT {_FK_NAME}")
        # A failed concurrent build leaves an invalid index; rebuild it on retry.
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX}"')
        op.execute(
            f'CREATE INDEX CONCURRENTLY "{_INDEX}" '
            "ON agent_session (created_by) WHERE created_by IS NOT NULL"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX}"')
    op.execute("SET LOCAL lock_timeout = '10s'")
    _replace_created_by_fk("CASCADE")
    op.execute("ALTER TABLE agent_session DROP COLUMN IF EXISTS is_shared")
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE agent_session VALIDATE CONSTRAINT {_FK_NAME}")
