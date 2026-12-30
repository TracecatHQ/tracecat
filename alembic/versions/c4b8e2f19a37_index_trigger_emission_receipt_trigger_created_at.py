"""Index trigger_emission_receipt by (workspace_id, trigger_id, created_at).

Revision ID: c4b8e2f19a37
Revises: 7e170362a768
Create Date: 2026-12-30 18:30:00.000000

Per-trigger recent-window counts on ``trigger_emission_receipt`` run under
workspace RLS and filter by ``(workspace_id, trigger_id, created_at >= ...)``.
With only ``(workspace_id, created_at)`` and ``(created_at)``, a quiet trigger
sharing a busy workspace scans all recent sibling-trigger receipts before
filtering by ``trigger_id``. Putting ``(workspace_id, trigger_id, created_at)``
in the index satisfies both equality predicates and the ``created_at`` range/sort
directly in the index condition.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4b8e2f19a37"
down_revision: str | None = "7e170362a768"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX_NAME = "ix_trigger_emission_receipt_workspace_trigger_created_at"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # A failed concurrent build leaves an invalid index behind. Drop it first
        # so a retry never adopts a partial index.
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX_NAME}"')
        op.execute(
            f'CREATE INDEX CONCURRENTLY "{_INDEX_NAME}" '
            'ON "trigger_emission_receipt" (workspace_id, trigger_id, created_at)'
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX_NAME}"')
