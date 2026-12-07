"""add change line supersedes

Revision ID: b6aa55b5d6d0
Revises: ac95f89a8d1d
Create Date: 2026-12-07 09:00:00.000000

Expand only. Adds ``supersedes_change_id`` and ``is_override`` to
``case_event_change`` and ``table_row_change``: for a person's direct change,
the earlier line it replaced, and whether that line was automated (an agent
or a workflow wrote it), which makes the change an override. Each table gets
a partial index over its override lines, so listing overrides never reads
ordinary lines and ordinary writes never touch the index.

``case_event_change.created_at`` now defaults to the start of the statement
instead of the transaction, like ``table_row_change``, so a field's lines
order correctly even when one transaction writes several.

Adding a nullable column with no default, a column with a constant default,
and changing a column default are catalog-only changes, also on the
partitioned ``table_row_change`` (its partitions inherit the columns). Both tables are new in this release, so
building the indexes is quick. The previous app version never reads or writes
the columns, so it keeps working.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b6aa55b5d6d0"
down_revision: str | None = "ac95f89a8d1d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("case_event_change", "table_row_change")


def upgrade() -> None:
    # Adding a column briefly locks each table; give up rather than queue
    # writes behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in _TABLES:
        op.add_column(
            table, sa.Column("supersedes_change_id", sa.UUID(), nullable=True)
        )
        op.add_column(
            table,
            sa.Column(
                "is_override",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )
        op.create_index(
            f"ix_{table}_override",
            table,
            ["workspace_id", "created_at"],
            postgresql_where=sa.text("is_override"),
        )
    op.alter_column(
        "case_event_change",
        "created_at",
        server_default=sa.text("statement_timestamp()"),
    )


def downgrade() -> None:
    op.alter_column("case_event_change", "created_at", server_default=sa.text("now()"))
    for table in _TABLES:
        op.drop_index(f"ix_{table}_override", table_name=table)
        op.drop_column(table, "is_override")
        op.drop_column(table, "supersedes_change_id")
