"""add native tunnels

Revision ID: 18536cf3b5dd
Revises: fa7518f68ce4
Create Date: 2026-12-07 12:00:00.000000

Additive only. Creates ``workspace_tunnel_agent`` (a native tunnel's
enrollment code hash and certificate serials), ``tunnel_ca`` (the
installation's tunnel CA) and ``tunnel_server_status`` (the tunnel server's
latest status report), and makes the Pangolin-only ``workspace_tunnel``
columns nullable because native tunnels have no Pangolin settings. Dropping a
NOT NULL constraint is a catalog-only change. The previous app version never
writes NULL there and reads none of the new tables, so it keeps working.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    disable_workspace_table_rls,
    enable_workspace_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "18536cf3b5dd"
down_revision: str | None = "fa7518f68ce4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PANGOLIN_COLUMNS: tuple[tuple[str, sa.types.TypeEngine[Any]], ...] = (
    ("endpoint", sa.String(length=2048)),
    ("client_id", sa.String(length=255)),
    ("encrypted_client_secret", sa.LargeBinary()),
)


def _timestamps() -> list[sa.Column[datetime]]:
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


def upgrade() -> None:
    for column, type_ in _PANGOLIN_COLUMNS:
        op.alter_column("workspace_tunnel", column, existing_type=type_, nullable=True)

    op.create_table(
        "workspace_tunnel_agent",
        sa.Column("tunnel_id", sa.UUID(), nullable=False),
        sa.Column("enroll_code_hash", sa.String(length=64), nullable=True),
        sa.Column("enroll_code_expires_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("cert_serial", sa.String(length=40), nullable=True),
        sa.Column("previous_cert_serial", sa.String(length=40), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("surrogate_id", sa.Integer(), sa.Identity(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["tunnel_id"],
            ["workspace_tunnel.id"],
            name=op.f("fk_workspace_tunnel_agent_tunnel_id_workspace_tunnel"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_workspace_tunnel_agent_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_workspace_tunnel_agent")),
        sa.UniqueConstraint(
            "enroll_code_hash",
            name=op.f("uq_workspace_tunnel_agent_enroll_code_hash"),
        ),
        sa.UniqueConstraint(
            "tunnel_id", name=op.f("uq_workspace_tunnel_agent_tunnel_id")
        ),
    )
    op.execute(enable_workspace_table_rls("workspace_tunnel_agent"))

    op.create_table(
        "tunnel_ca",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("cert_pem", sa.Text(), nullable=False),
        sa.Column("encrypted_private_key", sa.LargeBinary(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tunnel_ca")),
    )

    op.create_table(
        "tunnel_server_status",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("reported_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("server_version", sa.String(length=64), nullable=True),
        sa.Column("install_sh_sha256", sa.String(length=64), nullable=True),
        sa.Column("agents", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tunnel_server_status")),
    )


def downgrade() -> None:
    # Native tunnels have no Pangolin settings, so the NOT NULL constraints
    # cannot come back while any exist. Delete them in the app first.
    native = op.get_bind().execute(
        sa.text("SELECT count(*) FROM workspace_tunnel WHERE provider = 'native'")
    )
    if native.scalar_one():
        raise RuntimeError(
            "Delete every native tunnel before downgrading past 18536cf3b5dd"
        )
    op.drop_table("tunnel_server_status")
    op.drop_table("tunnel_ca")
    op.execute(disable_workspace_table_rls("workspace_tunnel_agent"))
    op.drop_table("workspace_tunnel_agent")
    for column, type_ in _PANGOLIN_COLUMNS:
        op.alter_column("workspace_tunnel", column, existing_type=type_, nullable=False)
