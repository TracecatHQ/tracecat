"""check case duration anchor storage

Revision ID: d7a3c91e5b20
Revises: c4d8e2a17f30
Create Date: 2026-12-08 00:00:00.000000

Adds check constraints so each side of a ``case_duration_definition`` row
stores an anchor: an event type, a change anchor document (a JSON object), or
both, when the change anchor was converted from the event anchor, which stays
in its columns. A document, when present, must be a JSON object. Every
existing row has an event type and no document (rows that hold a JSON null
document are normalized to SQL NULL first), and the previous app version only
writes event types, so both versions keep working.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7a3c91e5b20"
down_revision: str | None = "c4d8e2a17f30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "case_duration_definition"


def _check(side: str) -> str:
    # jsonb_typeof(SQL NULL) is NULL; coalesce so the check is never NULL,
    # which PostgreSQL would accept.
    document_type = f"coalesce(jsonb_typeof({side}_anchor), 'null')"
    return (
        f"({side}_event_type IS NOT NULL AND {document_type} IN ('null', 'object')) "
        f"OR ({side}_event_type IS NULL AND {document_type} = 'object')"
    )


def upgrade() -> None:
    # Fail fast rather than queue duration reads and writes behind a long
    # transaction; the upgrade is safe to retry.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for side in ("start", "end"):
        # Event anchors written before the column stored None as SQL NULL
        # hold a JSON null; they have no change anchor document.
        op.execute(
            f"UPDATE {TABLE} SET {side}_anchor = NULL "
            f"WHERE {side}_anchor = 'null'::jsonb"
        )
        op.create_check_constraint(f"{side}_anchor_stored", TABLE, _check(side))


def downgrade() -> None:
    for side in ("start", "end"):
        op.drop_constraint(
            op.f(f"ck_{TABLE}_{side}_anchor_stored"), TABLE, type_="check"
        )
