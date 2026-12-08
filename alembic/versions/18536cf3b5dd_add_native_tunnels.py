"""add native tunnels

Revision ID: 18536cf3b5dd
Revises: 3fc29035be5d
Create Date: 2026-12-07 12:00:00.000000

Additive. Adds a native tunnel's enrollment code hash and certificate serials
to ``workspace_tunnel``, makes its Pangolin-only columns nullable (native
tunnels have no Pangolin settings), and creates ``tunnel_ca`` (the
installation's tunnel CA) and ``tunnel_server_status`` (the tunnel server's
latest status report). Dropping NOT NULL and adding nullable columns are
catalog-only changes. A CHECK keeps the three Pangolin settings required
for Pangolin tunnels; adding it scans ``workspace_tunnel``, which is small,
and every existing row passes.

The previous app version keeps working until someone creates a native tunnel.
After that, its replicas fail to list tunnels: they expect ``endpoint`` to be
set and do not know the ``native`` provider. Rolling the app back therefore
requires deleting every native tunnel first; ``downgrade()`` refuses to run
while any exist.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "18536cf3b5dd"
down_revision: str | None = "3fc29035be5d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PANGOLIN_COLUMNS: tuple[tuple[str, sa.types.TypeEngine[Any]], ...] = (
    ("endpoint", sa.String(length=2048)),
    ("client_id", sa.String(length=255)),
    ("encrypted_client_secret", sa.LargeBinary()),
)
_NATIVE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine[Any]], ...] = (
    ("enroll_code_hash", sa.String(length=64)),
    ("enroll_code_expires_at", sa.TIMESTAMP(timezone=True)),
    ("cert_serial", sa.String(length=40)),
    ("previous_cert_serial", sa.String(length=40)),
)
_PANGOLIN_SETTINGS_CHECK = (
    "provider <> 'pangolin' OR (endpoint IS NOT NULL AND client_id IS NOT NULL "
    "AND encrypted_client_secret IS NOT NULL)"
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
    # Fail fast rather than queue tunnel reads behind a long transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for column, type_ in _PANGOLIN_COLUMNS:
        op.alter_column("workspace_tunnel", column, existing_type=type_, nullable=True)
    # Every existing row is a Pangolin tunnel with all three settings.
    op.create_check_constraint(
        op.f("ck_workspace_tunnel_pangolin_settings"),
        "workspace_tunnel",
        _PANGOLIN_SETTINGS_CHECK,
    )
    for column, type_ in _NATIVE_COLUMNS:
        op.add_column("workspace_tunnel", sa.Column(column, type_, nullable=True))
    op.create_unique_constraint(
        op.f("uq_workspace_tunnel_enroll_code_hash"),
        "workspace_tunnel",
        ["enroll_code_hash"],
    )

    op.create_table(
        "tunnel_ca",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("cert_pem", sa.Text(), nullable=False),
        sa.Column("encrypted_private_key", sa.LargeBinary(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("id = 1", name=op.f("ck_tunnel_ca_singleton")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tunnel_ca")),
    )

    op.create_table(
        "tunnel_server_status",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("reported_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("install_sh_sha256", sa.String(length=64), nullable=True),
        sa.Column("online_tunnel_ids", sa.ARRAY(sa.UUID()), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("id = 1", name=op.f("ck_tunnel_server_status_singleton")),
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
    op.drop_constraint(
        op.f("uq_workspace_tunnel_enroll_code_hash"),
        "workspace_tunnel",
        type_="unique",
    )
    for column, _ in reversed(_NATIVE_COLUMNS):
        op.drop_column("workspace_tunnel", column)
    op.drop_constraint(
        op.f("ck_workspace_tunnel_pangolin_settings"),
        "workspace_tunnel",
        type_="check",
    )
    for column, type_ in _PANGOLIN_COLUMNS:
        op.alter_column("workspace_tunnel", column, existing_type=type_, nullable=False)
