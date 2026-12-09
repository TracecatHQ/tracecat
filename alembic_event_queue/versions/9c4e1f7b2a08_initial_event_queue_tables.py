"""Initial event queue tables with workspace RLS and FORCE RLS.

Revision ID: 9c4e1f7b2a08
Revises:
Create Date: 2026-12-09 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9c4e1f7b2a08"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RLS_TABLES: tuple[str, ...] = (
    "event_receiver",
    "event_segment",
    "event_shard_cursor",
)


def _enable_force_workspace_rls(table: str) -> str:
    return f"""
        ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY;
        ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY;

        CREATE POLICY rls_policy_{table} ON "{table}"
            FOR ALL
            USING (
                current_setting('app.rls_bypass', true) = 'on'
                OR workspace_id = NULLIF(current_setting('app.current_workspace_id', true), '')::uuid
            )
            WITH CHECK (
                current_setting('app.rls_bypass', true) = 'on'
                OR workspace_id = NULLIF(current_setting('app.current_workspace_id', true), '')::uuid
            );
    """


def _disable_workspace_rls(table: str) -> str:
    return f"""
        DROP POLICY IF EXISTS rls_policy_{table} ON "{table}";
        ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY;
    """


def upgrade() -> None:
    op.create_table(
        "event_receiver",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_n",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "last_n >= 0", name=op.f("ck_event_receiver_last_n_non_negative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_receiver")),
    )
    op.create_index(
        "ix_event_receiver_workspace_id",
        "event_receiver",
        ["workspace_id"],
        unique=False,
    )

    op.create_table(
        "event_segment",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("receiver_id", sa.UUID(), nullable=False),
        sa.Column("n", sa.BigInteger(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("slice_count", sa.Integer(), nullable=False),
        sa.Column("slices", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("min_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("max_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("n >= 1", name=op.f("ck_event_segment_n_positive")),
        sa.CheckConstraint(
            "byte_size >= 0", name=op.f("ck_event_segment_byte_size_non_negative")
        ),
        sa.CheckConstraint(
            "slice_count >= 0", name=op.f("ck_event_segment_slice_count_non_negative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_segment")),
        sa.UniqueConstraint(
            "receiver_id",
            "workspace_id",
            "n",
            name=op.f("uq_event_segment_receiver_id_workspace_id_n"),
        ),
    )
    op.create_index(
        "ix_event_segment_workspace_id_created_at",
        "event_segment",
        ["workspace_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "event_shard_cursor",
        sa.Column("shard", sa.Integer(), nullable=False),
        sa.Column("receiver_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column(
            "n",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "shard >= 0", name=op.f("ck_event_shard_cursor_shard_non_negative")
        ),
        sa.CheckConstraint("n >= 0", name=op.f("ck_event_shard_cursor_n_non_negative")),
        sa.PrimaryKeyConstraint(
            "shard",
            "receiver_id",
            "workspace_id",
            name=op.f("pk_event_shard_cursor"),
        ),
    )
    op.create_index(
        "ix_event_shard_cursor_workspace_id",
        "event_shard_cursor",
        ["workspace_id"],
        unique=False,
    )

    for table in _RLS_TABLES:
        op.execute(sa.text(_enable_force_workspace_rls(table)))


def downgrade() -> None:
    for table in reversed(_RLS_TABLES):
        op.execute(sa.text(_disable_workspace_rls(table)))

    op.drop_index("ix_event_shard_cursor_workspace_id", table_name="event_shard_cursor")
    op.drop_table("event_shard_cursor")

    op.drop_index(
        "ix_event_segment_workspace_id_created_at", table_name="event_segment"
    )
    op.drop_table("event_segment")

    op.drop_index("ix_event_receiver_workspace_id", table_name="event_receiver")
    op.drop_table("event_receiver")
