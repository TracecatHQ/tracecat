"""Fold inbox:read into agent:read.

The inbox API is now `/agent/sessions/search`, guarded by `agent:read`.
Roles holding `inbox:read`, directly or through a wildcard, get `agent:read`
so they keep the sessions list. `inbox:read` was never assignable to service
accounts, so those have nothing to migrate.

The `inbox:read` scope row and its links stay so the previous app version
keeps working during rollout. Drop them in a later contract migration.

Revision ID: 4c1d7a9e2b63
Revises: 9ee742b54399
Create Date: 2026-12-01 02:40:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "4c1d7a9e2b63"
down_revision: str | None = "9ee742b54399"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A granted scope covers `inbox:read` when its fnmatch-style pattern matches
# it, mirroring `tracecat.authz.controls.scope_matches`.
GRANTS_INBOX_READ = """
    'inbox:read' LIKE replace(
        replace(replace(granted.name, '%', '\\%'), '_', '\\_'), '*', '%'
    )
"""


def upgrade() -> None:
    op.execute(
        f"""
        INSERT INTO role_scope (role_id, scope_id)
        SELECT DISTINCT role_scope.role_id, agent_read.id
        FROM role_scope
        JOIN scope AS granted ON granted.id = role_scope.scope_id
        CROSS JOIN scope AS agent_read
        WHERE {GRANTS_INBOX_READ}
          AND agent_read.organization_id IS NULL
          AND agent_read.name = 'agent:read'
        ON CONFLICT (role_id, scope_id) DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE scope
        SET description = 'Deprecated: use agent:read'
        WHERE organization_id IS NULL AND name = 'inbox:read'
        """
    )


def downgrade() -> None:
    # The `agent:read` grants stay: they cannot be told apart from grants that
    # predate this migration, and the previous app version only needs
    # `inbox:read`, which was never removed.
    op.execute(
        """
        UPDATE scope
        SET description = 'View inbox items'
        WHERE organization_id IS NULL AND name = 'inbox:read'
        """
    )
