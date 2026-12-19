"""add case import and export jobs

Revision ID: b7c3e1f4a9d2
Revises: 4f9d2c6a8b10
Create Date: 2026-12-18 12:00:00.000000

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
revision: str = "b7c3e1f4a9d2"
down_revision: str | None = "4f9d2c6a8b10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_IMPORT_INDEX = "ix_case_import_job_id"


def upgrade() -> None:
    op.create_table(
        "case_transfer_job",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=False),
        sa.Column("actor", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("progress", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("artifact_key", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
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
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_case_transfer_job_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_case_transfer_job")),
    )
    op.create_index(
        op.f("ix_case_transfer_job_id"), "case_transfer_job", ["id"], unique=True
    )
    op.create_index(
        "ix_case_transfer_job_workspace_kind_created",
        "case_transfer_job",
        ["workspace_id", "kind", "created_at", "id"],
        unique=False,
    )
    op.execute(enable_workspace_table_rls("case_transfer_job"))

    # Nullable columns without defaults: metadata-only changes.
    op.add_column("case", sa.Column("import_job_id", sa.UUID(), nullable=True))
    op.add_column("case", sa.Column("source_case_id", sa.UUID(), nullable=True))
    op.add_column(
        "agent_session",
        sa.Column("imported_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    with op.get_context().autocommit_block():
        # A failed run can leave an invalid index behind; rebuild it on retry.
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_IMPORT_INDEX}"')
        op.execute(
            f"""
            CREATE INDEX CONCURRENTLY "{_IMPORT_INDEX}"
            ON "case" (import_job_id)
            WHERE import_job_id IS NOT NULL
            """
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_IMPORT_INDEX}"')
    op.drop_column("agent_session", "imported_at")
    op.drop_column("case", "source_case_id")
    op.drop_column("case", "import_job_id")
    op.execute(disable_workspace_table_rls("case_transfer_job"))
    op.drop_table("case_transfer_job")
