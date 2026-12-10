"""Add trigger_dispatch_outcome table for per-binding dispatch outcomes.

Revision ID: fcd8a5922bee
Revises: 3c1877c71824
Create Date: 2026-12-10 05:00:00.000000

Expand-only, idempotent migration. Adds workspace-RLS table
``trigger_dispatch_outcome`` keyed by ``(outbox_id, binding_id)`` so the
trigger dispatcher durably records per-binding start outcomes
(``started`` / ``retryable_failed`` / ``dropped``) in the same transaction
that finishes, retries, or stops an ``event_outbox`` row, without altering
any existing table.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import enable_workspace_table_rls, policy_name

revision: str = "fcd8a5922bee"
down_revision: str | None = "3c1877c71824"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "trigger_dispatch_outcome"
_STATUS_CHECK_SQL = "status IN ('started', 'retryable_failed', 'dropped')"
_ROW_LEVEL_CHECK_SQL = "binding_id IS NOT NULL OR status = 'dropped'"


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name,
        sa.TIMESTAMP(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    if _TABLE not in existing:
        op.create_table(
            _TABLE,
            sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
            sa.Column("workspace_id", sa.UUID(), nullable=False),
            sa.Column("outbox_id", sa.BigInteger(), nullable=False),
            sa.Column("trigger_id", sa.UUID(), nullable=True),
            sa.Column("binding_id", sa.UUID(), nullable=True),
            sa.Column("occurrence_key", sa.String(length=64), nullable=False),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column("target_type", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("attempts", sa.Integer(), server_default="1", nullable=False),
            sa.Column("last_error", sa.Text(), nullable=True),
            _timestamp("created_at"),
            _timestamp("updated_at"),
            sa.ForeignKeyConstraint(
                ["workspace_id"],
                ["workspace.id"],
                name=op.f(f"fk_{_TABLE}_workspace_id_workspace"),
                ondelete="CASCADE",
            ),
            sa.CheckConstraint(
                _STATUS_CHECK_SQL,
                name=op.f(f"ck_{_TABLE}_status"),
            ),
            sa.CheckConstraint(
                _ROW_LEVEL_CHECK_SQL,
                name=op.f(f"ck_{_TABLE}_row_level_drop"),
            ),
            sa.CheckConstraint(
                "attempts >= 1",
                name=op.f(f"ck_{_TABLE}_attempts_positive"),
            ),
            sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE}")),
        )
        op.create_index(
            op.f(f"uq_{_TABLE}_outbox_id_binding_id"),
            _TABLE,
            ["outbox_id", "binding_id"],
            unique=True,
            postgresql_where=sa.text("binding_id IS NOT NULL"),
        )
        op.create_index(
            op.f(f"uq_{_TABLE}_outbox_id_row_level"),
            _TABLE,
            ["outbox_id"],
            unique=True,
            postgresql_where=sa.text("binding_id IS NULL"),
        )
        op.create_index(
            op.f(f"ix_{_TABLE}_workspace_id_occurrence_key"),
            _TABLE,
            ["workspace_id", "occurrence_key"],
        )
        op.create_index(
            op.f(f"ix_{_TABLE}_workspace_id_created_at"),
            _TABLE,
            ["workspace_id", "created_at"],
        )
    has_policy = bind.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM pg_policies"
            " WHERE schemaname = current_schema()"
            " AND tablename = :table AND policyname = :policy)"
        ),
        {"table": _TABLE, "policy": policy_name(_TABLE)},
    )
    if not has_policy:
        op.execute(enable_workspace_table_rls(_TABLE))
    else:
        op.execute(f'ALTER TABLE "{_TABLE}" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f'DROP TABLE IF EXISTS "{_TABLE}"')
