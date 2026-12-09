"""add case duration change anchors

Revision ID: c4d8e2a17f30
Revises: e209ba9dfa6e
Create Date: 2026-12-08 00:00:00.000000

Expand only. Adds ``start_anchor`` and ``end_anchor`` (JSONB) to
``case_duration_definition`` for anchors on a field change, and lets
``start_event_type`` and ``end_event_type`` be null, which they are when that
side's anchor is a change anchor. Existing rows keep their event columns and
read the same in both app versions. A change anchor converted from an event
anchor is stored next to it, so the previous app version keeps reading that
side's event columns. Only a change anchor built as one leaves the event type
null, which the previous app version cannot read; only the new version writes
one.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4d8e2a17f30"
down_revision: str | None = "e209ba9dfa6e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "case_duration_definition"


def upgrade() -> None:
    # Fail fast rather than queue duration reads and writes behind a long
    # transaction; the upgrade is safe to retry.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for side in ("start", "end"):
        op.add_column(
            TABLE,
            sa.Column(
                f"{side}_anchor",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=True,
            ),
        )
        op.alter_column(TABLE, f"{side}_event_type", nullable=True)


def downgrade() -> None:
    # A change anchor built as one (not converted from an event anchor) has
    # no event type, so NOT NULL can't be restored over it.
    count = (
        op.get_bind()
        .execute(
            sa.text(
                f"SELECT count(*) FROM {TABLE} "
                "WHERE start_event_type IS NULL OR end_event_type IS NULL"
            )
        )
        .scalar_one()
    )
    if count:
        raise RuntimeError(
            f"{count} case duration definitions have a change anchor with no "
            "event anchor, which the previous schema can't store. Redefine "
            "those anchors as event anchors, or delete those definitions, then "
            "run the downgrade again; or restore the database from a backup "
            "taken before this upgrade."
        )
    for side in ("start", "end"):
        op.alter_column(TABLE, f"{side}_event_type", nullable=False)
        op.drop_column(TABLE, f"{side}_anchor")
