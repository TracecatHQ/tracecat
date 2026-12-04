"""Add case types.

Revision ID: c4e1a7d93b52
Revises: 7afda51e6af7
Create Date: 2026-12-02 23:00:00.000000

Additive only: three new tables and two nullable columns. The previous app
version ignores all of them, so it keeps running against the migrated schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

revision: str = "c4e1a7d93b52"
down_revision: str | None = "7afda51e6af7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FK_NAME = "fk_case_case_type_version_id_case_type_version"
_INDEX_NAME = "ix_case_case_type_version_id"


def _record_columns() -> list[sa.Column]:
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


def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())

    # The concurrent index build below runs outside the migration transaction,
    # so every step is idempotent and a failed upgrade can be retried.
    if "case_type" not in tables:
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
    if "case_type_version" not in tables:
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

    if "case_task_run" not in tables:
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
        op.create_index(
            op.f("ix_case_task_run_id"), "case_task_run", ["id"], unique=True
        )
        op.create_index(op.f("ix_case_task_run_task_id"), "case_task_run", ["task_id"])
        op.execute(enable_workspace_table_rls("case_task_run"))

    # Adding a nullable column without a default is a catalog-only change, but
    # it needs a brief ACCESS EXCLUSIVE lock; fail fast rather than queue every
    # case read behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("ALTER TABLE case_task ADD COLUMN IF NOT EXISTS position INTEGER")
    op.execute('ALTER TABLE "case" ADD COLUMN IF NOT EXISTS case_type_version_id UUID')
    # NOT VALID skips the full-table scan while ACCESS EXCLUSIVE is held.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{_FK_NAME}' AND conrelid = '"case"'::regclass
            ) THEN
                ALTER TABLE "case" ADD CONSTRAINT "{_FK_NAME}"
                FOREIGN KEY (case_type_version_id)
                REFERENCES case_type_version (id) ON DELETE RESTRICT NOT VALID;
            END IF;
        END
        $$
        """
    )

    with op.get_context().autocommit_block():
        # Outside the migration transaction, VALIDATE only takes SHARE UPDATE
        # EXCLUSIVE, so the scan does not block case reads or writes.
        op.execute(f'ALTER TABLE "case" VALIDATE CONSTRAINT "{_FK_NAME}"')
        # A failed concurrent build leaves an invalid index behind; rebuild it
        # so a retry never adopts it.
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX_NAME}"')
        op.execute(
            f"""
            CREATE INDEX CONCURRENTLY "{_INDEX_NAME}"
            ON "case" (case_type_version_id)
            WHERE case_type_version_id IS NOT NULL
            """
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{_INDEX_NAME}"')
    op.execute(f'ALTER TABLE "case" DROP CONSTRAINT IF EXISTS "{_FK_NAME}"')
    op.execute('ALTER TABLE "case" DROP COLUMN IF EXISTS case_type_version_id')
    op.execute("ALTER TABLE case_task DROP COLUMN IF EXISTS position")
    op.execute(disable_workspace_table_rls("case_task_run"))
    op.drop_table("case_task_run")
    op.execute(disable_workspace_table_rls("case_type_version"))
    op.drop_table("case_type_version")
    op.execute(disable_workspace_table_rls("case_type"))
    op.drop_table("case_type")
