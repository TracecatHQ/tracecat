"""add agent preset version resources

Revision ID: a13ab93d3aee
Revises: b7d2c9e41f6a
Create Date: 2026-11-30 00:00:00.000000

Additive only: creates ``agent_preset_version_resource`` (tables and cases an
immutable preset version may use) and adds the nullable
``skill_version.resources`` column. The previous app version reads neither, so
it keeps working after this upgrade. Downgrade drops both and loses any
bindings saved since; restore from backup to keep them.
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
down_revision: str | None = "b7d2c9e41f6a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "agent_preset_version_resource"


def upgrade() -> None:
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
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["case.id"],
            name=op.f("fk_agent_preset_version_resource_case_id_case"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["preset_version_id"],
            ["agent_preset_version.id"],
            name=op.f(
                "fk_agent_preset_version_resource_preset_version_id_agent_preset_version"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["table_id"],
            ["tables.id"],
            name=op.f("fk_agent_preset_version_resource_table_id_tables"),
            ondelete="CASCADE",
        ),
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
    # Fail fast instead of queueing skill reads behind a long transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "skill_version",
        sa.Column("resources", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("skill_version", "resources")
    op.execute(disable_workspace_table_rls(TABLE))
    op.drop_index(op.f("ix_" + TABLE + "_case_id"), table_name=TABLE)
    op.drop_index(op.f("ix_" + TABLE + "_table_id"), table_name=TABLE)
    op.drop_index(op.f("ix_" + TABLE + "_preset_version_id"), table_name=TABLE)
    op.drop_index(op.f("ix_" + TABLE + "_id"), table_name=TABLE)
    op.drop_table(TABLE)
