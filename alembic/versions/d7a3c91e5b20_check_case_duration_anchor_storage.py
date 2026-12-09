"""check case duration anchor storage

Revision ID: d7a3c91e5b20
Revises: c4d8e2a17f30
Create Date: 2026-12-08 00:00:00.000000

Makes ``start_event_type`` and ``end_event_type`` of
``case_duration_definition`` NOT NULL again, and adds check constraints so a
side's change anchor document, when present, is a JSON object.

Every write fills a side's event columns: the event anchor, the event anchor
a change anchor was converted from, or the placeholder stored next to a
change anchor built as one. Rows that hold a JSON null document are
normalized to SQL NULL first. Only development databases from earlier builds
can hold a side with no event type; it gets the placeholder columns and the
matching ``placeholder`` record in its document, as the app writes them, so
it still reads as its change anchor. The previous app version only writes
event types, so both versions keep working.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7a3c91e5b20"
down_revision: str | None = "c4d8e2a17f30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "case_duration_definition"

# The placeholder event columns stored next to a change anchor built as one
# (``tracecat.cases.durations.storage``), inlined so this revision doesn't
# depend on app code. The column stores the event type's enum name; the
# document records its value.
PLACEHOLDER_EVENT_TYPE_NAME = "CASE_CREATED"
PLACEHOLDER_EVENT_TYPE_VALUE = "case_created"
PLACEHOLDER_TIMESTAMP_PATH = "data.__change_anchor__"


def _check(side: str) -> str:
    return f"{side}_anchor IS NULL OR jsonb_typeof({side}_anchor) = 'object'"


def _fill_placeholder(side: str) -> str:
    """SQL that gives a side with no event type the placeholder columns and
    records them in its document, as ``storage`` writes a built change
    anchor. The selection stays; the document records its value."""
    return (
        f"UPDATE {TABLE} SET "
        f"{side}_event_type = '{PLACEHOLDER_EVENT_TYPE_NAME}', "
        f"{side}_timestamp_path = '{PLACEHOLDER_TIMESTAMP_PATH}', "
        f"{side}_field_filters = '{{}}'::jsonb, "
        f"{side}_anchor = {side}_anchor || jsonb_build_object("
        "'placeholder', jsonb_build_object("
        f"'event_type', '{PLACEHOLDER_EVENT_TYPE_VALUE}', "
        f"'timestamp_path', '{PLACEHOLDER_TIMESTAMP_PATH}', "
        "'field_filters', '{}'::jsonb, "
        f"'selection', lower({side}_selection::text))) "
        f"WHERE {side}_event_type IS NULL AND {side}_anchor IS NOT NULL"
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
        # Change anchors stored before placeholders, on development
        # databases only. A side with neither an event type nor a document
        # holds no anchor and fails the NOT NULL below.
        op.execute(_fill_placeholder(side))
        op.alter_column(TABLE, f"{side}_event_type", nullable=False)
        op.create_check_constraint(f"{side}_anchor_stored", TABLE, _check(side))


def downgrade() -> None:
    for side in ("start", "end"):
        op.drop_constraint(
            op.f(f"ck_{TABLE}_{side}_anchor_stored"), TABLE, type_="check"
        )
        op.alter_column(TABLE, f"{side}_event_type", nullable=True)
