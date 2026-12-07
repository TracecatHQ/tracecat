"""Add response action revert and check.

Revision ID: b7d2f4a81c63
Revises: 18cf609a1822
Create Date: 2026-12-06 16:00:00.000000

Additive: nullable columns and two new tables. The previous app version
neither reads nor writes them, so it keeps running against the migrated schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

revision: str = "b7d2f4a81c63"
down_revision: str | None = "18cf609a1822"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTION = "response_action"
_REVERT = "response_action_revert"
_CHECK = "response_action_check"
_CALLS = ("revert", "check")


def _run_table(
    name: str,
    *columns: sa.Column,
    unique: tuple[str, ...],
    unique_name: str | None = None,
) -> None:
    unique_name = unique_name or "_".join(unique)
    op.create_table(
        name,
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
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), nullable=False),
        *columns,
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f(f"fk_{name}_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f(f"pk_{name}")),
        sa.UniqueConstraint(*unique, name=op.f(f"uq_{name}_{unique_name}")),
    )
    op.create_index(op.f(f"ix_{name}_id"), name, ["id"], unique=True)
    op.execute(enable_workspace_table_rls(name))


def upgrade() -> None:
    for call in _CALLS:
        op.add_column(
            _ACTION,
            sa.Column(
                f"{call}_workflow_id", postgresql.UUID(as_uuid=True), nullable=True
            ),
        )
        op.add_column(
            _ACTION,
            sa.Column(f"{call}_action_name", sa.String(length=255), nullable=True),
        )
        op.add_column(
            _ACTION,
            sa.Column(
                f"{call}_args", postgresql.JSONB(astext_type=sa.Text()), nullable=True
            ),
        )
        op.create_foreign_key(
            op.f(f"fk_response_action_{call}_workflow_id_workflow"),
            _ACTION,
            "workflow",
            [f"{call}_workflow_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(
            op.f(f"ix_response_action_{call}_workflow_id"),
            _ACTION,
            [f"{call}_workflow_id"],
        )
        op.create_check_constraint(
            op.f(f"ck_response_action_{call}_target"),
            _ACTION,
            f"{call}_workflow_id IS NULL OR {call}_action_name IS NULL",
        )
    _run_table(
        _REVERT,
        sa.Column("wf_exec_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("revert_wf_exec_id", sa.String(), nullable=True),
        unique=("workspace_id", "wf_exec_id", "run_id", "attempt"),
        # The column names together exceed the 63-character identifier limit
        unique_name="run_attempt",
    )
    op.create_index(
        op.f("ix_response_action_revert_revert_wf_exec_id"),
        _REVERT,
        ["revert_wf_exec_id"],
    )
    _run_table(
        _CHECK,
        sa.Column("wf_exec_id", sa.String(), nullable=False),
        unique=("workspace_id", "wf_exec_id"),
    )


def downgrade() -> None:
    for name in (_CHECK, _REVERT):
        op.execute(disable_workspace_table_rls(name))
        op.drop_table(name)
    for call in reversed(_CALLS):
        op.drop_constraint(
            op.f(f"ck_response_action_{call}_target"), _ACTION, type_="check"
        )
        op.drop_index(
            op.f(f"ix_response_action_{call}_workflow_id"), table_name=_ACTION
        )
        op.drop_constraint(
            op.f(f"fk_response_action_{call}_workflow_id_workflow"),
            _ACTION,
            type_="foreignkey",
        )
        for column in ("args", "action_name", "workflow_id"):
            op.drop_column(_ACTION, f"{call}_{column}")
