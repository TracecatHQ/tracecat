"""Add response action refs.

Revision ID: a9c3e5f17b24
Revises: c4e1a7d93b52
Create Date: 2026-12-06 05:30:00.000000

Additive: a new column, a backfill of that column only, and a unique
constraint. The previous app version neither reads nor writes ``ref``, so it
keeps running against the migrated schema: the server default names a row it
adds ``ra_<32 hex digits>``.
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a9c3e5f17b24"
down_revision: str | None = "c4e1a7d93b52"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CONSTRAINT = "uq_response_action_workspace_id_ref"
_MAX_LENGTH = 64
_DEFAULT = sa.text("('ra_' || replace(gen_random_uuid()::text, '-', ''))")


def _slug(source: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", source.lower()).strip("_")
    if not base:
        base = "response_action"
    elif not base[0].isalpha():
        base = f"ra_{base}"
    base = base[:_MAX_LENGTH].rstrip("_")
    if re.fullmatch(r"[0-9a-f]{32}", base):
        # 32 hex digits parse as a UUID, so a lookup would take the ref for an ID
        base = f"ra_{base}"
    return base


def upgrade() -> None:
    op.add_column(
        "response_action", sa.Column("ref", sa.String(_MAX_LENGTH), nullable=True)
    )
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            "SELECT ra.id, ra.workspace_id,"
            " COALESCE(NULLIF(w.alias, ''), ra.title, w.title, ra.action_name, '')"
            " FROM response_action ra LEFT JOIN workflow w ON w.id = ra.workflow_id"
            " ORDER BY ra.workspace_id, ra.created_at, ra.id"
        )
    ).all()
    taken: dict[object, set[str]] = {}
    for row_id, workspace_id, source in rows:
        used = taken.setdefault(workspace_id, set())
        base = _slug(source)
        ref = base
        suffix = 2
        while ref in used:
            tail = f"_{suffix}"
            ref = f"{base[: _MAX_LENGTH - len(tail)].rstrip('_')}{tail}"
            suffix += 1
        used.add(ref)
        connection.execute(
            sa.text("UPDATE response_action SET ref = :ref WHERE id = :id"),
            {"ref": ref, "id": row_id},
        )
    op.alter_column("response_action", "ref", server_default=_DEFAULT, nullable=False)
    op.create_unique_constraint(_CONSTRAINT, "response_action", ["workspace_id", "ref"])


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT, "response_action", type_="unique")
    op.drop_column("response_action", "ref")
