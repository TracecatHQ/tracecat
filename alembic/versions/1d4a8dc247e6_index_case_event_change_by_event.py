"""index case event change by event

Revision ID: 1d4a8dc247e6
Revises: d7a3c91e5b20
Create Date: 2026-12-09 00:00:00.000000

Expand only. Adds ``ix_case_event_change_case_event`` on
``case_event_change (case_id, event_id)``. The change line backfill checks,
for each old case event, whether it already has lines; without this index
that check reads every line of the case. The index is built concurrently, so
case writes keep going while it builds, and the previous app version ignores
it.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "1d4a8dc247e6"
down_revision: str | None = "d7a3c91e5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_case_event_change_case_event"
TABLE = "case_event_change"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # A build that failed part way leaves an invalid index of this name,
        # which IF NOT EXISTS would keep; drop it so the build runs again.
        if _index_is_invalid():
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{INDEX}")
        op.create_index(
            INDEX,
            TABLE,
            ["case_id", "event_id"],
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
