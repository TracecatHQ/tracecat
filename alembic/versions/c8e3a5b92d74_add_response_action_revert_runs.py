"""Add response action revert args and revert runs.

Revision ID: c8e3a5b92d74
Revises: b7d2f4a81c63
Create Date: 2026-12-06 18:30:00.000000

Additive: a nullable column and a new table. The previous app version neither
reads nor writes them, so it keeps running against the migrated schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

revision: str = "c8e3a5b92d74"
down_revision: str | None = "b7d2f4a81c63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "response_action_revert"


def upgrade() -> None:
    op.add_column(
        "response_action",
        sa.Column(
            "revert_args", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
    )
    op.create_table(
        _TABLE,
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
        sa.Column("wf_exec_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("revert_wf_exec_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_response_action_revert_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_response_action_revert")),
        sa.UniqueConstraint(
            "workspace_id",
            "wf_exec_id",
            "run_id",
            name=op.f("uq_response_action_revert_workspace_id_wf_exec_id_run_id"),
        ),
    )
    op.create_index(op.f("ix_response_action_revert_id"), _TABLE, ["id"], unique=True)
    op.create_index(
        op.f("ix_response_action_revert_revert_wf_exec_id"),
        _TABLE,
        ["revert_wf_exec_id"],
    )
    op.execute(enable_workspace_table_rls(_TABLE))


def downgrade() -> None:
    op.drop_index(
        op.f("ix_response_action_revert_revert_wf_exec_id"), table_name=_TABLE
    )
    op.drop_index(op.f("ix_response_action_revert_id"), table_name=_TABLE)
    op.execute(disable_workspace_table_rls(_TABLE))
    op.drop_table(_TABLE)
    op.drop_column("response_action", "revert_args")
