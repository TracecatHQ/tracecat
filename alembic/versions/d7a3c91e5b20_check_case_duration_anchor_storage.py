"""check case duration anchor storage

Revision ID: d7a3c91e5b20
Revises: c4d8e2a17f30
Create Date: 2026-12-08 00:00:00.000000

Adds check constraints so each side of a ``case_duration_definition`` row is
stored one way: an event type with no change anchor document (SQL or JSON
null), or a change anchor document (a JSON object) with no event type. Every existing row has an event type and
no document (rows that hold a JSON null document are cleared first), and the
previous app version only writes event types, so both versions keep working.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7a3c91e5b20"
down_revision: str | None = "c4d8e2a17f30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "case_duration_definition"


def upgrade() -> None:
    for side in ("start", "end"):
        # Event anchors written before the column stored None as SQL NULL
        # hold a JSON null; they have no change anchor document.
        op.execute(
            f"UPDATE {TABLE} SET {side}_anchor = NULL "
            f"WHERE {side}_anchor = 'null'::jsonb"
        )
        op.create_check_constraint(
            f"{side}_anchor_stored_once",
            TABLE,
            f"({side}_event_type IS NOT NULL) <> "
            f"(jsonb_typeof({side}_anchor) IS NOT DISTINCT FROM 'object')",
        )


def downgrade() -> None:
    for side in ("start", "end"):
        op.drop_constraint(
            op.f(f"ck_{TABLE}_{side}_anchor_stored_once"), TABLE, type_="check"
        )
