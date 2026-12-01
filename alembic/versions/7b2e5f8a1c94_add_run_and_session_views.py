"""add workflow run and agent session views

Revision ID: 7b2e5f8a1c94
Revises: 4c1d7a9e2b63
Create Date: 2026-12-01 03:00:00.000000

Additive only: creates the saved view and pin tables for agent sessions and
workflow runs. The previous app version never reads them, so it keeps working
after this upgrade.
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
revision: str = "7b2e5f8a1c94"
down_revision: str | None = "4c1d7a9e2b63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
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


def _create_view_tables(table: str) -> None:
    op.create_table(
        f"{table}",
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        *_timestamps(),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("visibility", sa.String(length=32), nullable=False),
        sa.Column("query", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "query_version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("order_by", sa.String(length=32), nullable=True),
        sa.Column("sort", sa.String(length=4), nullable=True),
        sa.Column("columns", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["user.id"],
            name=op.f(f"fk_{table}_owner_id_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f(f"fk_{table}_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f(f"pk_{table}")),
    )
    op.create_index(op.f(f"ix_{table}_id"), f"{table}", ["id"], unique=True)
    op.create_index(
        f"ix_{table}_workspace_visibility",
        f"{table}",
        ["workspace_id", "visibility"],
        unique=False,
    )
    op.create_index(
        f"ix_{table}_workspace_owner",
        f"{table}",
        ["workspace_id", "owner_id"],
        unique=False,
    )
    op.create_table(
        f"{table}_pin",
        sa.Column("surrogate_id", sa.Integer(), nullable=False),
        *_timestamps(),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("view_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("builtin_view_id", sa.String(length=64), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "(view_id IS NULL) <> (builtin_view_id IS NULL)",
            name=op.f(f"ck_{table}_pin_one_target"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f(f"fk_{table}_pin_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["view_id"],
            [f"{table}.id"],
            name=op.f(f"fk_{table}_pin_view_id_{table}"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f(f"fk_{table}_pin_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f(f"pk_{table}_pin")),
        sa.UniqueConstraint("user_id", "view_id", name=f"uq_{table}_pin_user_view"),
        sa.UniqueConstraint(
            "workspace_id",
            "user_id",
            "builtin_view_id",
            name=f"uq_{table}_pin_user_builtin",
        ),
    )
    op.create_index(
        f"ix_{table}_pin_workspace_user",
        f"{table}_pin",
        ["workspace_id", "user_id"],
        unique=False,
    )
    op.create_index(
        f"ix_{table}_pin_view_id", f"{table}_pin", ["view_id"], unique=False
    )
    op.execute(enable_workspace_table_rls(f"{table}"))
    op.execute(enable_workspace_table_rls(f"{table}_pin"))


def _drop_view_tables(table: str) -> None:
    op.execute(disable_workspace_table_rls(f"{table}_pin"))
    op.execute(disable_workspace_table_rls(f"{table}"))
    op.drop_index(f"ix_{table}_pin_view_id", table_name=f"{table}_pin")
    op.drop_index(f"ix_{table}_pin_workspace_user", table_name=f"{table}_pin")
    op.drop_table(f"{table}_pin")
    op.drop_index(f"ix_{table}_workspace_owner", table_name=f"{table}")
    op.drop_index(f"ix_{table}_workspace_visibility", table_name=f"{table}")
    op.drop_index(op.f(f"ix_{table}_id"), table_name=f"{table}")
    op.drop_table(f"{table}")


def upgrade() -> None:
    _create_view_tables("agent_session_view")
    _create_view_tables("workflow_run_view")


def downgrade() -> None:
    _drop_view_tables("workflow_run_view")
    _drop_view_tables("agent_session_view")
