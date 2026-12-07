"""Add composite and foreign-key performance indexes.

Revision ID: 81414d53d4b6
Revises: ac95f89a8d1d
Create Date: 2026-12-07 17:03:07.584612

Adds eight non-blocking (``CREATE INDEX CONCURRENTLY``) indexes covering high-
traffic lookups across agent sessions, workflows, case dropdown options, and
auth tables:

- ``agent_session_history (session_id, surrogate_id)`` for post-checkpoint tail
  scans (``surrogate_id > $last``) and ``max(surrogate_id)`` queries.
- ``agent_session (workspace_id, created_at DESC, id DESC)`` and
  ``(workspace_id, updated_at DESC, id DESC)`` partial indexes for root session
  cursor pagination.
- ``workflow (workspace_id, folder_id, created_at DESC, id DESC)`` and
  ``(workspace_id, created_at DESC, id DESC)`` for workflow list and directory
  queries.
- ``case_dropdown_option (definition_id, position)`` for selectin option loads
  ordered by display position.
- ``oauth_account (user_id)`` and ``access_token (user_id)`` for unindexed
  foreign keys to ``user.id``.

Purely additive: previous application versions continue to run against the
migrated schema, and ``downgrade()`` drops each index concurrently.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "81414d53d4b6"
down_revision: str | None = "ac95f89a8d1d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


@dataclass(frozen=True, slots=True)
class _IndexSpec:
    name: str
    table: str
    columns: str
    where: str | None = None


_INDEXES: tuple[_IndexSpec, ...] = (
    _IndexSpec(
        name="ix_agent_session_history_session_id_surrogate_id",
        table="agent_session_history",
        columns="session_id, surrogate_id",
    ),
    _IndexSpec(
        name="ix_agent_session_root_workspace_created_at_id",
        table="agent_session",
        columns="workspace_id, created_at DESC, id DESC",
        where="spawned_by_session_id IS NULL AND forked_from_session_id IS NULL",
    ),
    _IndexSpec(
        name="ix_agent_session_root_workspace_updated_at_id",
        table="agent_session",
        columns="workspace_id, updated_at DESC, id DESC",
        where="spawned_by_session_id IS NULL AND forked_from_session_id IS NULL",
    ),
    _IndexSpec(
        name="ix_workflow_workspace_folder_created_at_id",
        table="workflow",
        columns="workspace_id, folder_id, created_at DESC, id DESC",
    ),
    _IndexSpec(
        name="ix_workflow_workspace_created_at_id",
        table="workflow",
        columns="workspace_id, created_at DESC, id DESC",
    ),
    _IndexSpec(
        name="ix_case_dropdown_option_definition_id_position",
        table="case_dropdown_option",
        columns="definition_id, position",
    ),
    _IndexSpec(
        name="ix_oauth_account_user_id",
        table="oauth_account",
        columns="user_id",
    ),
    _IndexSpec(
        name="ix_access_token_user_id",
        table="access_token",
        columns="user_id",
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
    stmt = (
        f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{spec.name}" '
        f'ON "{spec.table}" ({spec.columns})'
    )
    if spec.where is not None:
        stmt = f"{stmt} WHERE {spec.where}"
    return stmt


def upgrade() -> None:
    with op.get_context().autocommit_block():
        as_sql = op.get_context().as_sql
        # Bound lock waits on live tables so a long-running transaction fails
        # the pre-upgrade job cleanly (retryable) instead of hanging forever.
        op.execute("SET lock_timeout = '10s'")
        try:
            for spec in _INDEXES:
                # A failed concurrent build leaves an invalid index behind; drop
                # it before retrying so IF NOT EXISTS never adopts an invalid
                # index.
                if not as_sql:
                    invalid = op.get_bind().scalar(
                        _INVALID_INDEX_SQL,
                        {"index_name": spec.name},
                    )
                    if invalid:
                        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{spec.name}"')
                op.execute(_create_index_sql(spec))
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '10s'")
        try:
            for spec in reversed(_INDEXES):
                op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{spec.name}"')
        finally:
            op.execute("RESET lock_timeout")
