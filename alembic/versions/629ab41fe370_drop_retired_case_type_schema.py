"""Drop retired case type schema after the case type removal release.

Revision ID: 629ab41fe370
Revises: 4f9d2c6a8b10
"""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import enable_workspace_table_rls

revision: str = "629ab41fe370"
down_revision: str = "4f9d2c6a8b10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("case", "case_type_version_id")
    op.drop_column("case_task", "position")
    op.drop_table("case_task_run")
    op.drop_table("case_type_version")
    op.drop_table("case_type")


def _record_columns() -> Sequence[
    sa.Column[UUID] | sa.Column[int] | sa.Column[datetime]
]:
    return [
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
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
    ]


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "case_type",
        *_record_columns(),
        sa.Column("ref", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("icon", sa.String(length=255), nullable=True),
        sa.Column("icon_color", sa.String(length=7), nullable=True),
        sa.Column("latest_version", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_type_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_type")),
        sa.UniqueConstraint(
            "workspace_id", "ref", name=op.f("uq_case_type_workspace_id_ref")
        ),
    )
    op.create_index(op.f("ix_case_type_id"), "case_type", ["id"], unique=True)
    op.execute(enable_workspace_table_rls("case_type"))
    op.create_table(
        "case_type_version",
        *_record_columns(),
        sa.Column("case_type_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "definition", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_type_version_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["case_type_id"],
            ["case_type.id"],
            name=op.f("fk_case_type_version_case_type_id_case_type"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_type_version")),
        sa.UniqueConstraint(
            "case_type_id",
            "version",
            name=op.f("uq_case_type_version_case_type_id_version"),
        ),
    )
    op.create_index(
        op.f("ix_case_type_version_id"), "case_type_version", ["id"], unique=True
    )
    op.execute(enable_workspace_table_rls("case_type_version"))

    op.create_table(
        "case_task_run",
        *_record_columns(),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("wf_exec_id", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_task_run_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["case_task.id"],
            name=op.f("fk_case_task_run_task_id_case_task"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_task_run")),
        sa.UniqueConstraint(
            "workspace_id",
            "wf_exec_id",
            name=op.f("uq_case_task_run_workspace_id_wf_exec_id"),
        ),
    )
    op.create_index(op.f("ix_case_task_run_id"), "case_task_run", ["id"], unique=True)
    op.create_index(op.f("ix_case_task_run_task_id"), "case_task_run", ["task_id"])
    op.execute(enable_workspace_table_rls("case_task_run"))
    op.add_column("case_task", sa.Column("position", sa.Integer(), nullable=True))
    op.add_column("case", sa.Column("case_type_version_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_case_case_type_version_id_case_type_version",
        "case",
        "case_type_version",
        ["case_type_version_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_case_case_type_version_id",
        "case",
        ["case_type_version_id"],
        postgresql_where=sa.text("case_type_version_id IS NOT NULL"),
    )
    op.create_check_constraint(
        "ck_case_retired_type_pin", "case", "case_type_version_id IS NULL"
    )
    op.create_check_constraint(
        "ck_case_task_retired_type_position", "case_task", "position IS NULL"
    )
