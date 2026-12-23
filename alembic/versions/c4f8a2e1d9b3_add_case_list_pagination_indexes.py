"""Add composite pagination indexes for case list and status-scoped queries.

Revision ID: c4f8a2e1d9b3
Revises: b7c3e1f4a9d2
Create Date: 2026-12-22 20:20:00.000000

Adds three non-blocking (``CREATE INDEX CONCURRENTLY``) composite indexes on
``case`` to eliminate full-workspace sorts during case list pagination and
status-scoped accordion loads:

- ``case (workspace_id, updated_at DESC, id DESC)`` for the default
  ``updated_at DESC`` case list sort.
- ``case (workspace_id, status, updated_at DESC, id DESC)`` for status-scoped
  accordion pagination under the default ``updated_at DESC`` sort and
  index-only unfiltered status aggregates.
- ``case (workspace_id, status, created_at DESC, id DESC)`` for status-scoped
  accordion pagination when sorted by ``created_at``.

Purely additive: previous application versions continue to run against the
migrated schema, and ``downgrade()`` drops each index concurrently.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4f8a2e1d9b3"
down_revision: str | None = "b7c3e1f4a9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@dataclass(frozen=True, slots=True)
class _IndexSpec:
    name: str
    table: str
    columns: str


_INDEXES: tuple[_IndexSpec, ...] = (
    _IndexSpec(
        name="ix_case_workspace_updated_at_id",
        table="case",
        columns="workspace_id, updated_at DESC, id DESC",
    ),
    _IndexSpec(
        name="ix_case_workspace_status_updated_at_id",
        table="case",
        columns="workspace_id, status, updated_at DESC, id DESC",
    ),
    _IndexSpec(
        name="ix_case_workspace_status_created_at_id",
        table="case",
        columns="workspace_id, status, created_at DESC, id DESC",
    ),
)

_INVALID_INDEX_SQL = sa.text(
    """
    SELECT true
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema()
      AND c.relname = :index_name
      AND NOT i.indisvalid
    """
)


def _create_index_sql(spec: _IndexSpec) -> str:
    return (
        f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{spec.name}" '
        f'ON "{spec.table}" ({spec.columns})'
    )


def upgrade() -> None:
    with op.get_context().autocommit_block():
        as_sql = op.get_context().as_sql
        # Do not set lock_timeout here: CONCURRENTLY waits on virtualxid locks
        # of older transactions (which count against lock_timeout) without
        # blocking reads or writes, so a short lock_timeout aborts the build
        # and leaves an invalid index behind.
        for spec in _INDEXES:
            # A failed concurrent build leaves an invalid index behind; drop it
            # before retrying so IF NOT EXISTS never adopts an invalid index.
            if not as_sql:
                invalid = op.get_bind().scalar(
                    _INVALID_INDEX_SQL,
                    {"index_name": spec.name},
                )
                if invalid:
                    op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{spec.name}"')
            op.execute(_create_index_sql(spec))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for spec in reversed(_INDEXES):
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{spec.name}"')
