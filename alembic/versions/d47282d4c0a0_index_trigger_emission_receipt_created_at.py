"""Index trigger_emission_receipt by created_at for batched retention deletes.

Revision ID: d47282d4c0a0
Revises: c4e7a2d91b05
Create Date: 2026-12-14 00:00:00.000000

Expand only. Adds ``ix_trigger_emission_receipt_created_at`` on
``trigger_emission_receipt (created_at)``. The existing index leads with
``workspace_id``, so cross-workspace retention deletes by age cannot use it.
The index is built concurrently so event-queue receipt writes keep going while
it builds, and the previous app version ignores it.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d47282d4c0a0"
down_revision: str | None = "c4e7a2d91b05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_trigger_emission_receipt_created_at"
TABLE = "trigger_emission_receipt"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # Do not set lock_timeout here: CONCURRENTLY waits on virtualxid locks
        # of older transactions (which count against lock_timeout) without
        # blocking reads or writes, so a short lock_timeout would abort the
        # build on a large table and leave an invalid index behind.
        #
        # A build that failed part way leaves an invalid index of this name,
        # which IF NOT EXISTS would keep; drop it so a retry builds a valid
        # index. Offline SQL has no database to inspect.
        if not op.get_context().as_sql and _index_is_invalid():
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{INDEX}")
        op.create_index(
            INDEX,
            TABLE,
            ["created_at"],
            unique=False,
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            INDEX,
            table_name=TABLE,
            postgresql_concurrently=True,
            if_exists=True,
        )


def _index_is_invalid() -> bool:
    return bool(
        op.get_bind()
        .exec_driver_sql(
            "SELECT EXISTS (SELECT 1 FROM pg_index i "
            f"WHERE i.indexrelid = to_regclass('public.{INDEX}') "
            "AND NOT i.indisvalid)"
        )
        .scalar()
    )
