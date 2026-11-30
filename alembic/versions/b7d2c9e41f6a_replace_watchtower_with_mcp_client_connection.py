"""Replace Watchtower tables with MCP client connections.

Revision ID: b7d2c9e41f6a
Revises: 9620041994d1
Create Date: 2026-11-28 00:30:00.000000

Removes the Watchtower feature and adds the table behind the MCP access page.

- Creates ``mcp_client_connection``: one row per user, credential, MCP client
  and IP address, upserted on MCP ``initialize``. Nothing is backfilled.
- Drops ``watchtower_agent_tool_call``, ``watchtower_agent_session`` and
  ``watchtower_agent`` with their data, indexes and RLS policies. Dropping a
  table is a catalog change, so it does not scan or rewrite rows.
- Removes the ``watchtower`` key from ``tier.entitlements`` and
  ``organization_tier.entitlement_overrides``. Both tables have one row per
  tier or organization.

Expand and contract are combined on purpose: Watchtower was not in production
use. While pods of the previous release are still running against this schema,
their Watchtower telemetry writes fail and are logged without failing the MCP
request, the Watchtower API returns errors, and organization deletion fails
until those pods are replaced.

Downgrade restores the schema only: it drops ``mcp_client_connection`` and
recreates the three Watchtower tables empty with their RLS policies. Dropped
Watchtower rows and removed ``watchtower`` entitlement keys are not restored (a
missing key means the entitlement is off). To recover that data, restore the
database from a backup taken before this revision.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from tracecat.db.tenant_rls import (
    enable_org_optional_workspace_table_rls,
    enable_org_table_rls,
)

# revision identifiers, used by Alembic.
revision: str = "b7d2c9e41f6a"
down_revision: str | None = "9620041994d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "mcp_client_connection"


def upgrade() -> None:
    # Fail fast instead of queueing behind a long transaction on a dropped table.
    op.execute("SET LOCAL lock_timeout = '10s'")

    op.create_table(
        TABLE,
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("organization_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column("credential_type", sa.String(length=32), nullable=False),
        sa.Column("credential_id", sa.String(length=255), nullable=False),
        sa.Column("credential_name", sa.String(length=255), nullable=True),
        sa.Column("client_name", sa.String(length=255), nullable=False),
        sa.Column("client_version", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=False),
        sa.Column("first_seen_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("surrogate_id", sa.Integer(), sa.Identity(), nullable=False),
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
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_mcp_client_connection_organization_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_mcp_client_connection_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_mcp_client_connection_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_mcp_client_connection")),
        sa.UniqueConstraint(
            "organization_id",
            "user_id",
            "credential_type",
            "credential_id",
            "client_name",
            "ip_address",
            name="uq_mcp_client_connection_identity",
        ),
    )
    op.create_index(op.f("ix_mcp_client_connection_id"), TABLE, ["id"], unique=True)
    op.create_index(
        op.f("ix_mcp_client_connection_user_id"), TABLE, ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_mcp_client_connection_workspace_id"),
        TABLE,
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        "ix_mcp_client_connection_organization_id_user_id",
        TABLE,
        ["organization_id", "user_id"],
        unique=False,
    )
    op.execute(enable_org_optional_workspace_table_rls(TABLE))

    # Children first; policies and indexes go with each table.
    op.execute("DROP TABLE IF EXISTS watchtower_agent_tool_call")
    op.execute("DROP TABLE IF EXISTS watchtower_agent_session")
    op.execute("DROP TABLE IF EXISTS watchtower_agent")

    op.execute(
        """
        UPDATE tier
        SET entitlements = entitlements - 'watchtower'
        WHERE jsonb_typeof(entitlements) = 'object'
          AND jsonb_exists(entitlements, 'watchtower')
        """
    )
    op.execute(
        """
        UPDATE organization_tier
        SET entitlement_overrides = entitlement_overrides - 'watchtower'
        WHERE jsonb_typeof(entitlement_overrides) = 'object'
          AND jsonb_exists(entitlement_overrides, 'watchtower')
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table(TABLE)
    _create_watchtower_tables()
    # A superuser can run this on a database whose tables belong to the owner
    # role. Match the existing tables so a later upgrade can drop these again.
    op.execute(
        """
        DO $$
        DECLARE
            table_owner name;
            table_name text;
        BEGIN
            SELECT pg_get_userbyid(relowner) INTO table_owner
            FROM pg_class WHERE oid = 'organization'::regclass;
            IF table_owner <> current_user THEN
                FOREACH table_name IN ARRAY ARRAY[
                    'watchtower_agent',
                    'watchtower_agent_session',
                    'watchtower_agent_tool_call'
                ] LOOP
                    EXECUTE format(
                        'ALTER TABLE %I OWNER TO %I', table_name, table_owner
                    );
                END LOOP;
            END IF;
        END
        $$
        """
    )
    op.execute(enable_org_table_rls("watchtower_agent"))
    op.execute(enable_org_optional_workspace_table_rls("watchtower_agent_session"))
    op.execute(enable_org_optional_workspace_table_rls("watchtower_agent_tool_call"))


def _create_watchtower_tables() -> None:
    """Recreate the Watchtower tables as revision 929ee467543f defined them."""
    op.create_table(
        "watchtower_agent",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("fingerprint_hash", sa.String(length=64), nullable=False),
        sa.Column("agent_type", sa.String(length=32), nullable=False),
        sa.Column("agent_source", sa.String(length=32), nullable=False),
        sa.Column("agent_icon_key", sa.String(length=64), nullable=True),
        sa.Column("raw_user_agent", sa.Text(), nullable=True),
        sa.Column(
            "raw_client_info", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("auth_client_id", sa.String(length=255), nullable=True),
        sa.Column("last_user_id", sa.UUID(), nullable=True),
        sa.Column("last_user_email", sa.String(length=320), nullable=True),
        sa.Column("last_user_name", sa.String(length=255), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("blocked_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("blocked_reason", sa.Text(), nullable=True),
        sa.Column("blocked_by_user_id", sa.UUID(), nullable=True),
        sa.Column("organization_id", sa.UUID(), nullable=False),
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
            ["blocked_by_user_id"],
            ["user.id"],
            name=op.f("fk_watchtower_agent_blocked_by_user_id_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["last_user_id"],
            ["user.id"],
            name=op.f("fk_watchtower_agent_last_user_id_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_watchtower_agent_organization_id_organization"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("surrogate_id", name=op.f("pk_watchtower_agent")),
        sa.UniqueConstraint(
            "organization_id",
            "fingerprint_hash",
            name="uq_watchtower_agent_organization_id_fingerprint_hash",
        ),
    )
    op.create_index(
        op.f("ix_watchtower_agent_id"), "watchtower_agent", ["id"], unique=True
    )
    op.create_index(
        "ix_wt_agent_org_blocked",
        "watchtower_agent",
        ["organization_id", "blocked_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_agent_org_seen",
        "watchtower_agent",
        ["organization_id", "last_seen_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_agent_org_type",
        "watchtower_agent",
        ["organization_id", "agent_type"],
        unique=False,
    )

    op.create_table(
        "watchtower_agent_session",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("agent_id", sa.UUID(), nullable=True),
        sa.Column("session_state", sa.String(length=32), nullable=False),
        sa.Column("auth_transaction_id", sa.String(length=128), nullable=True),
        sa.Column("auth_client_id", sa.String(length=255), nullable=True),
        sa.Column("oauth_callback_seen_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("agent_session_id", sa.String(length=255), nullable=True),
        sa.Column("initialize_seen_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("user_email", sa.String(length=320), nullable=True),
        sa.Column("user_name", sa.String(length=255), nullable=True),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.Text(), nullable=True),
        sa.Column("revoked_by_user_id", sa.UUID(), nullable=True),
        sa.Column("organization_id", sa.UUID(), nullable=False),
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
            ["agent_id"],
            ["watchtower_agent.id"],
            name=op.f("fk_watchtower_agent_session_agent_id_watchtower_agent"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_watchtower_agent_session_organization_id_organization"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_user_id"],
            ["user.id"],
            name=op.f("fk_watchtower_agent_session_revoked_by_user_id_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_watchtower_agent_session_user_id_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_watchtower_agent_session_workspace_id_workspace"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint(
            "surrogate_id", name=op.f("pk_watchtower_agent_session")
        ),
    )
    op.create_index(
        op.f("ix_watchtower_agent_session_agent_id"),
        "watchtower_agent_session",
        ["agent_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_watchtower_agent_session_id"),
        "watchtower_agent_session",
        ["id"],
        unique=True,
    )
    op.create_index(
        "ix_wt_agent_sess_org_auth_cb_seen",
        "watchtower_agent_session",
        ["organization_id", "auth_client_id", "oauth_callback_seen_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_agent_sess_org_session_id_uq",
        "watchtower_agent_session",
        ["organization_id", "agent_session_id"],
        unique=True,
        postgresql_where=sa.text("agent_session_id IS NOT NULL"),
    )
    op.create_index(
        "ix_wt_agent_sess_org_state_seen",
        "watchtower_agent_session",
        ["organization_id", "session_state", "last_seen_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_agent_sess_org_user_seen",
        "watchtower_agent_session",
        ["organization_id", "user_id", "last_seen_at"],
        unique=False,
    )

    op.create_table(
        "watchtower_agent_tool_call",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("agent_id", sa.UUID(), nullable=False),
        sa.Column("agent_session_id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=True),
        sa.Column("tool_name", sa.String(length=255), nullable=False),
        sa.Column("call_status", sa.String(length=32), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "args_redacted",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("error_redacted", sa.Text(), nullable=True),
        sa.Column(
            "called_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("organization_id", sa.UUID(), nullable=False),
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
            ["agent_id"],
            ["watchtower_agent.id"],
            name=op.f("fk_watchtower_agent_tool_call_agent_id_watchtower_agent"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["agent_session_id"],
            ["watchtower_agent_session.id"],
            name=op.f(
                "fk_watchtower_agent_tool_call_agent_session_id_watchtower_agent_session"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organization.id"],
            name=op.f("fk_watchtower_agent_tool_call_organization_id_organization"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_watchtower_agent_tool_call_workspace_id_workspace"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint(
            "surrogate_id", name=op.f("pk_watchtower_agent_tool_call")
        ),
    )
    op.create_index(
        op.f("ix_watchtower_agent_tool_call_agent_id"),
        "watchtower_agent_tool_call",
        ["agent_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_watchtower_agent_tool_call_agent_session_id"),
        "watchtower_agent_tool_call",
        ["agent_session_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_watchtower_agent_tool_call_id"),
        "watchtower_agent_tool_call",
        ["id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_watchtower_agent_tool_call_workspace_id"),
        "watchtower_agent_tool_call",
        ["workspace_id"],
        unique=False,
    )
    op.create_index(
        "ix_wt_call_org_agent_called",
        "watchtower_agent_tool_call",
        ["organization_id", "agent_id", "called_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_call_org_called",
        "watchtower_agent_tool_call",
        ["organization_id", "called_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_call_org_session_called",
        "watchtower_agent_tool_call",
        ["organization_id", "agent_session_id", "called_at"],
        unique=False,
    )
    op.create_index(
        "ix_wt_call_org_ws_called",
        "watchtower_agent_tool_call",
        ["organization_id", "workspace_id", "called_at"],
        unique=False,
    )
