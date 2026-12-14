"""Add platform-wide workload identity signing keys table.

Expand-only: creates ``workload_identity_signing_key`` for persisting wrapped
and MAC-authenticated RS256 signing keys with rotation overlap (``staged`` ->
``active`` -> ``retiring`` -> ``retired``). Existing app versions do not read
this table.

Revision ID: a7c3e91f4b2d
Revises: c4e7a2d91b05
Create Date: 2026-12-13 18:45:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a7c3e91f4b2d"
down_revision: str | None = "c4e7a2d91b05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workload_identity_signing_key",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kid", sa.String(length=128), nullable=False),
        sa.Column(
            "public_jwk",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("encrypted_private_key", sa.LargeBinary(), nullable=True),
        sa.Column("integrity_mac", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("activated_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("retired_at", sa.TIMESTAMP(timezone=True), nullable=True),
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
            "(status = 'retired') = (encrypted_private_key IS NULL)",
            name=op.f("ck_workload_identity_signing_key_private_key_cleared_on_retire"),
        ),
        sa.CheckConstraint(
            "(status = 'retired') = (public_jwk IS NULL)",
            name=op.f("ck_workload_identity_signing_key_public_jwk_cleared_on_retire"),
        ),
        sa.CheckConstraint(
            "(status = 'retired') = (integrity_mac IS NULL)",
            name=op.f(
                "ck_workload_identity_signing_key_integrity_mac_cleared_on_retire"
            ),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workload_identity_signing_key")),
        sa.UniqueConstraint("kid", name=op.f("uq_workload_identity_signing_key_kid")),
    )
    op.create_index(
        "uq_workload_identity_signing_key_active",
        "workload_identity_signing_key",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "uq_workload_identity_signing_key_staged",
        "workload_identity_signing_key",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'staged'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_workload_identity_signing_key_staged",
        table_name="workload_identity_signing_key",
    )
    op.drop_index(
        "uq_workload_identity_signing_key_active",
        table_name="workload_identity_signing_key",
    )
    op.drop_table("workload_identity_signing_key")
