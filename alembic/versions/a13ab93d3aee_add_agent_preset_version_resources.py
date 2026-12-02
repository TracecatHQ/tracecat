"""add agent preset version resources

Revision ID: a13ab93d3aee
Revises: a4c8e2f7d103
Create Date: 2026-11-30 00:00:00.000000

Additive only: creates ``agent_preset_version_resource`` (tables and cases an
immutable preset version may use) and adds the nullable
``skill_version.resources`` column. Unique ``(id, workspace_id)`` keys on
``case`` and ``agent_preset_version`` are the targets of the binding's
same-workspace foreign keys; ``id`` is already unique, so they reject no row.
The previous app version reads none of it, so it keeps working after this
upgrade. Downgrade drops all of it and loses any bindings saved since; restore
from backup to keep them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "a13ab93d3aee"
down_revision: str | None = "a4c8e2f7d103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "agent_preset_version_resource"
# Parents that gain the (id, workspace_id) key the binding's foreign keys need.
_KEYED_PARENTS = ("case", "agent_preset_version")


def _parent_key(parent: str) -> str:
    return f"uq_{parent}_id_workspace_id"


def _parent_key_ready(parent: str) -> bool | None:
    """None when absent; False when invalid or not this revision's index."""
    key = _parent_key(parent)
    # pg_get_indexdef quotes reserved names such as "case".
    quoted = op.get_bind().dialect.identifier_preparer.quote(parent)
    return (
        op.get_bind()
        .execute(
            sa.text("""
        SELECT i.indisvalid AND i.indisready AND pg_get_indexdef(i.indexrelid) = :def
        FROM pg_index i
        WHERE i.indexrelid = to_regclass(:name)
    """),
            {
                "name": f"public.{key}",
                "def": f"CREATE UNIQUE INDEX {key} ON public.{quoted}"
                " USING btree (id, workspace_id)",
            },
        )
        .scalar_one_or_none()
    )


def _same_workspace_fk(column: str, target: str) -> sa.ForeignKeyConstraint:
    """A foreign key that also requires the target to be in the row's workspace."""
    return sa.ForeignKeyConstraint(
        [column, "workspace_id"],
        [f"{target}.id", f"{target}.workspace_id"],
        name=op.f(f"fk_{TABLE}_{column}_workspace_id_{target}"),
        ondelete="CASCADE",
    )


def upgrade() -> None:
    # First: the concurrent builds run outside the migration's transaction.
    with op.get_context().autocommit_block():
        for parent in _KEYED_PARENTS:
            ready = _parent_key_ready(parent)
            # A retry keeps a built index; it rebuilds one a failed build left
            # invalid.
            if ready is False:
                op.execute(f'DROP INDEX CONCURRENTLY "{_parent_key(parent)}"')
            if not ready:
                op.execute(
                    f'CREATE UNIQUE INDEX CONCURRENTLY "{_parent_key(parent)}"'
                    f' ON "{parent}" (id, workspace_id)'
                )
    # Attaching the indexes and the foreign keys below need short locks on live
    # tables; fail fast instead of queueing reads behind a long transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for parent in _KEYED_PARENTS:
        op.execute(
            f'ALTER TABLE "{parent}" ADD CONSTRAINT "{_parent_key(parent)}"'
            f' UNIQUE USING INDEX "{_parent_key(parent)}"'
        )
    op.create_table(
        TABLE,
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("preset_version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("table_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("case_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("access", sa.String(length=16), nullable=False),
        sa.CheckConstraint(
            "num_nonnulls(table_id, case_id) = 1",
            name=op.f("ck_agent_preset_version_resource_one_resource"),
        ),
        _same_workspace_fk("case_id", "case"),
        _same_workspace_fk("preset_version_id", "agent_preset_version"),
        _same_workspace_fk("table_id", "tables"),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_agent_preset_version_resource_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_" + TABLE)),
        sa.UniqueConstraint(
            "preset_version_id",
            "case_id",
            name=op.f("uq_agent_preset_version_resource_preset_version_id_case_id"),
        ),
        sa.UniqueConstraint(
            "preset_version_id",
            "table_id",
            name=op.f("uq_agent_preset_version_resource_preset_version_id_table_id"),
        ),
    )
    op.create_index(op.f("ix_" + TABLE + "_id"), TABLE, ["id"], unique=True)
    op.create_index(
        op.f("ix_" + TABLE + "_preset_version_id"),
        TABLE,
        ["preset_version_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_" + TABLE + "_table_id"), TABLE, ["table_id"], unique=False
    )
    op.create_index(op.f("ix_" + TABLE + "_case_id"), TABLE, ["case_id"], unique=False)
    op.execute(enable_workspace_table_rls(TABLE))
    op.add_column(
        "skill_version",
        sa.Column("resources", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("skill_version", "resources")
    op.execute(disable_workspace_table_rls(TABLE))
    op.drop_index(op.f("ix_" + TABLE + "_case_id"), table_name=TABLE)
    op.drop_index(op.f("ix_" + TABLE + "_table_id"), table_name=TABLE)
    op.drop_index(op.f("ix_" + TABLE + "_preset_version_id"), table_name=TABLE)
    op.drop_index(op.f("ix_" + TABLE + "_id"), table_name=TABLE)
    op.drop_table(TABLE)
    for parent in reversed(_KEYED_PARENTS):
        op.execute(
            f'ALTER TABLE "{parent}" DROP CONSTRAINT IF EXISTS "{_parent_key(parent)}"'
        )
