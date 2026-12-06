"""Index agent session history checkpoints.

Revision ID: 18cf609a1822
Revises: a9c3e5f17b24
Create Date: 2026-12-06 16:05:36.896893

Serves the agent runtime's ``readCheckpoint`` lookup (newest ``t = 'index'``
row for a root session) and the older-checkpoint ``DELETE`` in
``writeCheckpoint``. Built concurrently so history writes are not blocked
during the index scan. Purely additive: previous application versions continue
to run against the migrated schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "18cf609a1822"
down_revision: str | None = "a9c3e5f17b24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_agent_session_history_checkpoint"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an invalid index behind; drop it
        # before retrying so IF NOT EXISTS never adopts an invalid index.
        if not op.get_context().as_sql:
            invalid = op.get_bind().scalar(
                sa.text(
                    """
                    SELECT true
                    FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND c.relname = :index_name
                      AND NOT i.indisvalid
                    """
                ),
                {"index_name": _INDEX},
            )
            if invalid:
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX}"')
        op.execute(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{_INDEX}" '
            "ON agent_session_history (session_id, surrogate_id DESC) "
            "WHERE content ? 'v' AND content->>'t' = 'index'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX}"')
