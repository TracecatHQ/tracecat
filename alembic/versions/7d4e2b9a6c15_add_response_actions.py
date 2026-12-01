"""add response actions

Revision ID: 7d4e2b9a6c15
Revises: 9ee742b54399
Create Date: 2026-11-30 20:00:00.000000

Additive. Creates ``response_action``, the per-workspace list of workflows and
registry actions that case tasks and comment commands may run, and adds the
nullable ``case_task.response_action_id``.

Backfill: every distinct ``(workspace_id, workflow_id)`` already attached to a
case task becomes a workflow response action, and each of those tasks is linked to
it, so existing tasks keep running their workflow. ``case_task.workflow_id``
is kept and still written, so the previous app version keeps working.

Downgrade drops the new column and table; ``case_task.workflow_id`` is
untouched, so attached workflows survive.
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
revision: str = "7d4e2b9a6c15"
down_revision: str | None = "9ee742b54399"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "response_action",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("workflow_id", sa.UUID(), nullable=True),
        sa.Column("action_name", sa.String(length=255), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("icon", sa.String(length=255), nullable=True),
        sa.Column("icon_color", sa.String(length=7), nullable=True),
        sa.Column("args", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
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
        sa.CheckConstraint(
            "(kind = 'workflow' AND workflow_id IS NOT NULL AND action_name IS NULL)"
            " OR (kind = 'action' AND action_name IS NOT NULL AND workflow_id IS NULL)",
            name=op.f("ck_response_action_kind_target"),
        ),
        sa.ForeignKeyConstraint(
            ["workflow_id"],
            ["workflow.id"],
            name=op.f("fk_response_action_workflow_id_workflow"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_response_action_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_response_action")),
        sa.UniqueConstraint(
            "workspace_id",
            "action_name",
            name=op.f("uq_response_action_workspace_id_action_name"),
        ),
        sa.UniqueConstraint(
            "workspace_id",
            "workflow_id",
            name=op.f("uq_response_action_workspace_id_workflow_id"),
        ),
    )
    op.create_index(
        op.f("ix_response_action_id"), "response_action", ["id"], unique=True
    )
    op.create_index(
        op.f("ix_response_action_workflow_id"), "response_action", ["workflow_id"]
    )
    op.execute(enable_workspace_table_rls("response_action"))

    op.add_column(
        "case_task", sa.Column("response_action_id", sa.UUID(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_case_task_response_action_id_response_action"),
        "case_task",
        "response_action",
        ["response_action_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_case_task_response_action_id"), "case_task", ["response_action_id"]
    )

    op.add_column(
        "case_comment",
        sa.Column("workflow_action_name", sa.String(length=255), nullable=True),
    )

    op.execute(
        sa.text(
            """
            INSERT INTO response_action (id, kind, workflow_id, workspace_id)
            SELECT gen_random_uuid(), 'workflow', attached.workflow_id,
                   attached.workspace_id
            FROM (
                SELECT DISTINCT workspace_id, workflow_id
                FROM case_task
                WHERE workflow_id IS NOT NULL
            ) AS attached
            ON CONFLICT DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE case_task
            SET response_action_id = response_action.id
            FROM response_action
            WHERE response_action.workspace_id = case_task.workspace_id
              AND response_action.workflow_id = case_task.workflow_id
              AND case_task.workflow_id IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.drop_column("case_comment", "workflow_action_name")
    op.drop_index(op.f("ix_case_task_response_action_id"), table_name="case_task")
    op.drop_constraint(
        op.f("fk_case_task_response_action_id_response_action"),
        "case_task",
        type_="foreignkey",
    )
    op.drop_column("case_task", "response_action_id")
    op.execute(disable_workspace_table_rls("response_action"))
    op.drop_index(op.f("ix_response_action_workflow_id"), table_name="response_action")
    op.drop_index(op.f("ix_response_action_id"), table_name="response_action")
    op.drop_table("response_action")
