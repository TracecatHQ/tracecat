"""Expand case events to track the lifecycle of case response executions."""

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import enable_workspace_table_rls

revision = "e209ba9dfa6e"
down_revision = "3fc29035be5d"
branch_labels = None
depends_on = None

_TABLE = "case_response_execution"


def upgrade() -> None:
    for value in (
        "RESPONSE_ACTION_RUN",
        "RESPONSE_ACTION_PRE_CHECK",
        "RESPONSE_ACTION_POST_CHECK",
        "RESPONSE_ACTION_REVERT",
    ):
        op.execute(f"ALTER TYPE caseeventtype ADD VALUE IF NOT EXISTS '{value}'")
    op.create_table(
        _TABLE,
        sa.Column("surrogate_id", sa.Integer(), primary_key=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            sa.UUID(),
            sa.ForeignKey("workspace.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("execution_id", sa.String(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column("next_check_at", sa.TIMESTAMP(timezone=True)),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True)),
        sa.UniqueConstraint("workspace_id", "execution_id"),
    )
    op.create_index(
        "ix_case_response_execution_due",
        _TABLE,
        ["next_check_at", "surrogate_id"],
        postgresql_where=sa.text("next_check_at IS NOT NULL"),
    )
    op.execute(enable_workspace_table_rls(_TABLE))


def downgrade() -> None:
    raise NotImplementedError(
        "Response execution activity is retained in case history; restore a "
        "pre-migration snapshot before rolling the application back."
    )
