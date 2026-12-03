"""Add dedicated Git sync CRUD scopes.

Adds workspace-level Git connection scopes (`workspace_sync:read`,
`workspace_sync:update`, `workspace_sync:delete`) and organization-level VCS
credential scopes (`org:vcs:read`, `org:vcs:update`, `org:vcs:delete`).

Backfills existing roles and service accounts so no caller loses access:
- Roles and service accounts covering `workspace:update` receive
  `workspace_sync:read`, `workspace_sync:update`, and `workspace_sync:delete`.
- Roles and service accounts covering `org:settings:read`,
  `org:settings:update`, or `org:settings:delete` receive the matching
  `org:vcs:*` scope.

Existing scope rows stay untouched so the previous app version keeps working
during rollout.

Revision ID: 7afda51e6af7
Revises: a13ab93d3aee
Create Date: 2026-12-02 21:09:33.958546
"""

from collections.abc import Sequence

from alembic import op

revision: str = "7afda51e6af7"
down_revision: str | None = "a13ab93d3aee"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_SCOPES = (
    "('workspace_sync:read', 'workspace_sync:update', 'workspace_sync:delete', "
    "'org:vcs:read', 'org:vcs:update', 'org:vcs:delete')"
)


def _grants_scope(old_scope: str) -> str:
    """SQL predicate matching fnmatch-style scope grants against ``old_scope``."""
    return f"""
        '{old_scope}' LIKE replace(
            replace(replace(granted.name, '%', '\\%'), '_', '\\_'), '*', '%'
        )
    """


def _backfill(old_scope: str, new_scopes_sql: str) -> None:
    predicate = _grants_scope(old_scope)
    op.execute(
        f"""
        INSERT INTO role_scope (role_id, scope_id)
        SELECT DISTINCT role_scope.role_id, new_scope.id
        FROM role_scope
        JOIN scope AS granted ON granted.id = role_scope.scope_id
        CROSS JOIN scope AS new_scope
        WHERE {predicate}
          AND new_scope.organization_id IS NULL
          AND new_scope.name IN {new_scopes_sql}
        ON CONFLICT (role_id, scope_id) DO NOTHING
        """
    )
    op.execute(
        f"""
        INSERT INTO service_account_scope (service_account_id, scope_id)
        SELECT DISTINCT sa_scope.service_account_id, new_scope.id
        FROM service_account_scope AS sa_scope
        JOIN scope AS granted ON granted.id = sa_scope.scope_id
        CROSS JOIN scope AS new_scope
        WHERE {predicate}
          AND new_scope.organization_id IS NULL
          AND new_scope.name IN {new_scopes_sql}
        ON CONFLICT (service_account_id, scope_id) DO NOTHING
        """
    )


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO scope (
            id, name, resource, action, description, source, source_ref,
            organization_id
        )
        VALUES
            (
                gen_random_uuid(), 'workspace_sync:read', 'workspace_sync', 'read',
                'View workspace Git sync connection and accessible repositories',
                'PLATFORM', NULL, NULL
            ),
            (
                gen_random_uuid(), 'workspace_sync:update', 'workspace_sync', 'update',
                'Connect or update the workspace Git repository configuration',
                'PLATFORM', NULL, NULL
            ),
            (
                gen_random_uuid(), 'workspace_sync:delete', 'workspace_sync', 'delete',
                'Disconnect the workspace Git repository configuration',
                'PLATFORM', NULL, NULL
            ),
            (
                gen_random_uuid(), 'org:vcs:read', 'org:vcs', 'read',
                'View organization Git provider credentials status and manifest',
                'PLATFORM', NULL, NULL
            ),
            (
                gen_random_uuid(), 'org:vcs:update', 'org:vcs', 'update',
                'Configure organization Git provider credentials',
                'PLATFORM', NULL, NULL
            ),
            (
                gen_random_uuid(), 'org:vcs:delete', 'org:vcs', 'delete',
                'Delete organization Git provider credentials',
                'PLATFORM', NULL, NULL
            )
        ON CONFLICT (name) WHERE organization_id IS NULL DO NOTHING
        """
    )
    _backfill(
        "workspace:update",
        "('workspace_sync:read', 'workspace_sync:update', 'workspace_sync:delete')",
    )
    _backfill("org:settings:read", "('org:vcs:read')")
    _backfill("org:settings:update", "('org:vcs:update')")
    _backfill("org:settings:delete", "('org:vcs:delete')")


def downgrade() -> None:
    # Cascades to role_scope and service_account_scope links.
    op.execute(
        f"""
        DELETE FROM scope
        WHERE organization_id IS NULL AND name IN {NEW_SCOPES}
        """
    )
