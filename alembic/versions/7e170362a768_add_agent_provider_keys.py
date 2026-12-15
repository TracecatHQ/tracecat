"""add agent provider keys and bindings

Revision ID: 7e170362a768
Revises: a984e994a98e
Create Date: 2026-12-07 12:00:00.000000

Additive only: creates agent_provider_key, agent_provider_key_binding and
agent_provider_key_workspace_fallback. The previous app version reads none of
them, so it keeps working after this migration.
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from alembic import op
from tracecat.db.tenant_rls import (
    disable_org_optional_workspace_table_rls,
    disable_org_table_rls,
    enable_org_optional_workspace_table_rls,
    enable_org_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "7e170362a768"
down_revision: str | None = "a984e994a98e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamp_columns() -> list[sa.Column[Any]]:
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
    # Foreign keys to existing tables briefly lock them; fail fast rather than
    # queue writes behind a long-running transaction.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "agent_provider_key",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column(
            "auth_method",
            sa.String(length=32),
            server_default="api_key",
            nullable=False,
        ),
        sa.Column("encrypted_keys", sa.LargeBinary(), nullable=False),
        *_timestamp_columns(),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_agent_provider_key_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_provider_key")),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            "provider",
            name=op.f("uq_agent_provider_key_organization_id_id_provider"),
        ),
        sa.UniqueConstraint(
            "organization_id",
            "provider",
            "name",
            name=op.f("uq_agent_provider_key_organization_id_provider_name"),
        ),
    )
    op.create_table(
        "agent_provider_key_binding",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("key_id", sa.UUID(), nullable=False),
        sa.Column("provider", sa.String(length=100), nullable=False),
        sa.Column("preset_id", sa.UUID(), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        *_timestamp_columns(),
        sa.ForeignKeyConstraint(
            ["organization_id", "key_id", "provider"],
            [
                "agent_provider_key.organization_id",
                "agent_provider_key.id",
                "agent_provider_key.provider",
            ],
            name="fk_agent_provider_key_binding_key",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["preset_id", "workspace_id"],
            ["agent_preset.id", "agent_preset.workspace_id"],
            name="fk_agent_provider_key_binding_preset",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_agent_provider_key_binding_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_provider_key_binding")),
    )
    op.create_index(
        "ix_agent_provider_key_binding_key_id",
        "agent_provider_key_binding",
        ["key_id"],
        unique=False,
    )
    op.create_index(
        "ix_agent_provider_key_binding_workspace_id",
        "agent_provider_key_binding",
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        "uq_agent_provider_key_binding_preset_id_provider",
        "agent_provider_key_binding",
        ["preset_id", "provider"],
        unique=True,
        postgresql_where=sa.text("preset_id IS NOT NULL"),
    )
    op.create_index(
        "uq_agent_provider_key_binding_workspace_id_provider",
        "agent_provider_key_binding",
        ["workspace_id", "provider"],
        unique=True,
        postgresql_where=sa.text("preset_id IS NULL"),
    )
    op.create_table(
        "agent_provider_key_workspace_fallback",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("allow_default_provider_credentials", sa.Boolean(), nullable=False),
        *_timestamp_columns(),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f(
                "fk_agent_provider_key_workspace_fallback_organization_id_organization"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f(
                "fk_agent_provider_key_workspace_fallback_workspace_id_workspace"
            ),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "id", name=op.f("pk_agent_provider_key_workspace_fallback")
        ),
        sa.UniqueConstraint(
            "workspace_id",
            name=op.f("uq_agent_provider_key_workspace_fallback_workspace_id"),
        ),
    )
    op.execute(enable_org_table_rls("agent_provider_key"))
    op.execute(enable_org_optional_workspace_table_rls("agent_provider_key_binding"))
    op.execute(
        enable_org_optional_workspace_table_rls("agent_provider_key_workspace_fallback")
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        disable_org_optional_workspace_table_rls(
            "agent_provider_key_workspace_fallback"
        )
    )
    op.execute(disable_org_optional_workspace_table_rls("agent_provider_key_binding"))
    op.execute(disable_org_table_rls("agent_provider_key"))
    op.drop_table("agent_provider_key_workspace_fallback")
    op.drop_index(
        "ix_agent_provider_key_binding_workspace_id",
        table_name="agent_provider_key_binding",
    )
    op.drop_table("agent_provider_key_binding")
    op.drop_table("agent_provider_key")
