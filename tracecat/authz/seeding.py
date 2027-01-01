"""RBAC scope and role seeding.

This module handles seeding of:
- System scopes: Built-in platform scopes (org, workspace, resource, RBAC admin)
- System roles: Admin, Editor, Viewer roles with their scope assignments
- Registry scopes: Auto-generated from registry actions during sync

Seeding is idempotent - existing scopes/roles are not duplicated.
"""

from typing import NamedTuple, TypedDict
from uuid import UUID, uuid4

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.authz.enums import ScopeSource
from tracecat.authz.scopes import PRESET_ROLE_SCOPES
from tracecat.db.models import (
    Organization,
    Role,
    RoleScope,
    Scope,
)
from tracecat.logger import logger

# =============================================================================
# System Scope Definitions
# =============================================================================

# These are the canonical system scopes that should exist in every deployment.


class ScopeDefinition(NamedTuple):
    name: str
    resource: str
    action: str
    description: str


SYSTEM_SCOPE_DEFINITIONS: list[ScopeDefinition] = [
    # Org-level scopes
    ScopeDefinition("org:read", "org", "read", "View organization settings"),
    ScopeDefinition("org:update", "org", "update", "Modify organization settings"),
    ScopeDefinition("org:delete", "org", "delete", "Delete organization"),
    # Org member management
    ScopeDefinition(
        "org:member:read", "org:member", "read", "List organization members"
    ),
    ScopeDefinition(
        "org:member:invite", "org:member", "invite", "Invite users to organization"
    ),
    ScopeDefinition(
        "org:member:remove", "org:member", "remove", "Remove users from organization"
    ),
    ScopeDefinition(
        "org:member:update", "org:member", "update", "Change member organization roles"
    ),
    # Billing
    ScopeDefinition(
        "org:billing:read", "org:billing", "read", "View billing information"
    ),
    ScopeDefinition("org:billing:update", "org:billing", "update", "Manage billing"),
    # Owner assignment
    ScopeDefinition(
        "org:owner:assign",
        "org:owner",
        "assign",
        "Assign organization-owner role to other users",
    ),
    # RBAC administration
    ScopeDefinition(
        "org:rbac:read",
        "org:rbac",
        "read",
        "View roles, scopes, groups, and assignments",
    ),
    ScopeDefinition(
        "org:rbac:create",
        "org:rbac",
        "create",
        "Create roles, scopes, groups, and assignments",
    ),
    ScopeDefinition(
        "org:rbac:update",
        "org:rbac",
        "update",
        "Update roles, groups, and assignments",
    ),
    ScopeDefinition(
        "org:rbac:delete",
        "org:rbac",
        "delete",
        "Delete roles, scopes, groups, and assignments",
    ),
    ScopeDefinition(
        "org:scim:manage",
        "org:scim",
        "manage",
        "Manage SCIM connections and mappings, including granting and revoking IdP-managed access",
    ),
    ScopeDefinition(
        "org:scim:token",
        "org:scim",
        "token",
        "Issue or rotate the SCIM connection token",
    ),
    ScopeDefinition(
        "org:service_account:read",
        "org:service_account",
        "read",
        "View organization service accounts",
    ),
    ScopeDefinition(
        "org:service_account:create",
        "org:service_account",
        "create",
        "Create organization service accounts",
    ),
    ScopeDefinition(
        "org:service_account:update",
        "org:service_account",
        "update",
        "Update organization service accounts",
    ),
    ScopeDefinition(
        "org:service_account:disable",
        "org:service_account",
        "disable",
        "Disable or enable organization service accounts",
    ),
    # Org settings management
    ScopeDefinition(
        "org:settings:read",
        "org:settings",
        "read",
        "View organization settings and configuration",
    ),
    ScopeDefinition(
        "org:settings:update",
        "org:settings",
        "update",
        "Manage organization settings and configuration",
    ),
    ScopeDefinition(
        "org:settings:delete",
        "org:settings",
        "delete",
        "Delete organization settings and configuration",
    ),
    # Org VCS provider credentials management
    ScopeDefinition(
        "org:vcs:read",
        "org:vcs",
        "read",
        "View organization Git provider credentials status and manifest",
    ),
    ScopeDefinition(
        "org:vcs:update",
        "org:vcs",
        "update",
        "Configure organization Git provider credentials",
    ),
    ScopeDefinition(
        "org:vcs:delete",
        "org:vcs",
        "delete",
        "Delete organization Git provider credentials",
    ),
    # Registry administration
    ScopeDefinition(
        "org:registry:read",
        "org:registry",
        "read",
        "View organization registry repositories and versions",
    ),
    ScopeDefinition(
        "org:registry:create",
        "org:registry",
        "create",
        "Create organization registry repositories and versions",
    ),
    ScopeDefinition(
        "org:registry:update",
        "org:registry",
        "update",
        "Update organization registry repositories and versions",
    ),
    ScopeDefinition(
        "org:registry:delete",
        "org:registry",
        "delete",
        "Delete organization registry repositories and versions",
    ),
    # Org-level workspace enumeration
    ScopeDefinition(
        "org:workspace:read",
        "org:workspace",
        "read",
        "List all workspaces in the organization",
    ),
    # Workspace-level scopes
    ScopeDefinition("workspace:read", "workspace", "read", "View workspace settings"),
    ScopeDefinition("workspace:create", "workspace", "create", "Create workspaces"),
    ScopeDefinition(
        "workspace:update", "workspace", "update", "Modify workspace settings"
    ),
    ScopeDefinition("workspace:delete", "workspace", "delete", "Delete workspace"),
    ScopeDefinition(
        "notification:broadcast",
        "notification",
        "broadcast",
        "Send a notification to every member of a workspace",
    ),
    # Workspace member management
    ScopeDefinition(
        "workspace:member:read", "workspace:member", "read", "List workspace members"
    ),
    ScopeDefinition(
        "workspace:member:invite",
        "workspace:member",
        "invite",
        "Add users to workspace",
    ),
    ScopeDefinition(
        "workspace:member:remove",
        "workspace:member",
        "remove",
        "Remove users from workspace",
    ),
    # Deprecated: no route requires this scope; workspace role management is
    # centralized in org settings. The row stays until custom-role links are
    # cleared, because deleting a scope cascades through role_scope.
    ScopeDefinition(
        "workspace:member:update",
        "workspace:member",
        "update",
        "Deprecated. Change member workspace roles",
    ),
    # Workspace RBAC administration (delegated to workspace admins)
    ScopeDefinition(
        "workspace:rbac:read",
        "workspace:rbac",
        "read",
        "View workspace role assignments and group permissions",
    ),
    # Deprecated: no route requires this scope; role and group management is
    # centralized in org settings. The row stays until custom-role links are
    # cleared, because deleting a scope cascades through role_scope.
    ScopeDefinition(
        "workspace:rbac:manage",
        "workspace:rbac",
        "manage",
        "Deprecated. Manage workspace role assignments and group permissions",
    ),
    ScopeDefinition(
        "workspace:service_account:read",
        "workspace:service_account",
        "read",
        "View workspace service accounts",
    ),
    ScopeDefinition(
        "workspace:service_account:create",
        "workspace:service_account",
        "create",
        "Create workspace service accounts",
    ),
    ScopeDefinition(
        "workspace:service_account:update",
        "workspace:service_account",
        "update",
        "Update workspace service accounts",
    ),
    ScopeDefinition(
        "workspace:service_account:disable",
        "workspace:service_account",
        "disable",
        "Disable or enable workspace service accounts",
    ),
    # Workflow scopes
    ScopeDefinition(
        "workflow:read", "workflow", "read", "View workflows and their details"
    ),
    ScopeDefinition(
        "workspace_sync:read",
        "workspace_sync",
        "read",
        "View workspace Git sync connection and accessible repositories",
    ),
    ScopeDefinition(
        "workspace_sync:update",
        "workspace_sync",
        "update",
        "Connect or update the workspace Git repository configuration",
    ),
    ScopeDefinition(
        "workspace_sync:delete",
        "workspace_sync",
        "delete",
        "Disconnect the workspace Git repository configuration",
    ),
    ScopeDefinition(
        "workspace_sync:push",
        "workspace_sync",
        "push",
        "Push workspace resources to the configured Git repository",
    ),
    ScopeDefinition(
        "workspace_sync:pull",
        "workspace_sync",
        "pull",
        "Pull workspace resources from the configured Git repository",
    ),
    ScopeDefinition("workflow:create", "workflow", "create", "Create new workflows"),
    ScopeDefinition(
        "workflow:update", "workflow", "update", "Modify existing workflows"
    ),
    ScopeDefinition("workflow:delete", "workflow", "delete", "Delete workflows"),
    ScopeDefinition("workflow:execute", "workflow", "execute", "Run/trigger workflows"),
    ScopeDefinition(
        "workflow:terminate", "workflow", "terminate", "Stop running workflows"
    ),
    # Integration scopes
    ScopeDefinition(
        "integration:read",
        "integration",
        "read",
        "View integrations and provider metadata",
    ),
    ScopeDefinition(
        "integration:create",
        "integration",
        "create",
        "Create integrations and provider configurations",
    ),
    ScopeDefinition(
        "integration:update",
        "integration",
        "update",
        "Manage integration configuration and connections",
    ),
    ScopeDefinition(
        "integration:delete",
        "integration",
        "delete",
        "Delete integrations and provider configurations",
    ),
    # Case scopes
    ScopeDefinition("case:read", "case", "read", "View cases"),
    ScopeDefinition("case:create", "case", "create", "Create new cases"),
    ScopeDefinition("case:update", "case", "update", "Modify existing cases"),
    ScopeDefinition("case:delete", "case", "delete", "Delete cases"),
    ScopeDefinition(
        "case:export", "case", "export", "Export cases and their history to a bundle"
    ),
    ScopeDefinition(
        "case:import", "case", "import", "Import cases and their history from a bundle"
    ),
    # Form scopes
    ScopeDefinition("form:read", "form", "read", "View forms"),
    ScopeDefinition("form:create", "form", "create", "Create new forms"),
    ScopeDefinition("form:update", "form", "update", "Modify existing forms"),
    ScopeDefinition("form:delete", "form", "delete", "Delete forms"),
    ScopeDefinition("form:submit", "form", "submit", "Submit forms"),
    ScopeDefinition(
        "form:submission:read", "form:submission", "read", "View form submissions"
    ),
    ScopeDefinition(
        "form:submission:delete",
        "form:submission",
        "delete",
        "Delete form submissions",
    ),
    # Table scopes
    ScopeDefinition("table:read", "table", "read", "View tables"),
    ScopeDefinition("table:create", "table", "create", "Create new tables"),
    ScopeDefinition("table:update", "table", "update", "Modify existing tables"),
    ScopeDefinition("table:delete", "table", "delete", "Delete tables"),
    # Tag scopes
    ScopeDefinition("tag:read", "tag", "read", "View tags"),
    ScopeDefinition("tag:create", "tag", "create", "Create new tags"),
    ScopeDefinition("tag:update", "tag", "update", "Modify existing tags"),
    ScopeDefinition("tag:delete", "tag", "delete", "Delete tags"),
    ScopeDefinition("knowledge:read", "knowledge", "read", "View knowledge entries"),
    ScopeDefinition(
        "knowledge:create", "knowledge", "create", "Create knowledge entries"
    ),
    ScopeDefinition(
        "knowledge:update", "knowledge", "update", "Modify knowledge entries"
    ),
    ScopeDefinition(
        "knowledge:delete", "knowledge", "delete", "Delete knowledge entries"
    ),
    # Variable scopes
    ScopeDefinition("variable:read", "variable", "read", "View variables"),
    ScopeDefinition("variable:create", "variable", "create", "Create new variables"),
    ScopeDefinition("variable:update", "variable", "update", "Modify variables"),
    ScopeDefinition("variable:delete", "variable", "delete", "Delete variables"),
    # Tunnel scopes
    ScopeDefinition("tunnel:read", "tunnel", "read", "View network tunnels"),
    ScopeDefinition("tunnel:create", "tunnel", "create", "Create network tunnels"),
    ScopeDefinition("tunnel:update", "tunnel", "update", "Modify network tunnels"),
    ScopeDefinition("tunnel:delete", "tunnel", "delete", "Delete network tunnels"),
    # Schedule scopes
    ScopeDefinition("schedule:read", "schedule", "read", "View schedules"),
    ScopeDefinition("schedule:create", "schedule", "create", "Create new schedules"),
    ScopeDefinition(
        "schedule:update", "schedule", "update", "Modify existing schedules"
    ),
    ScopeDefinition("schedule:delete", "schedule", "delete", "Delete schedules"),
    # Trigger scopes (object sources, triggers and their bindings)
    ScopeDefinition("trigger:read", "trigger", "read", "View triggers"),
    ScopeDefinition("trigger:create", "trigger", "create", "Create new triggers"),
    ScopeDefinition("trigger:update", "trigger", "update", "Modify existing triggers"),
    ScopeDefinition("trigger:delete", "trigger", "delete", "Delete triggers"),
    # Agent scopes
    ScopeDefinition("agent:read", "agent", "read", "View agents"),
    ScopeDefinition("agent:create", "agent", "create", "Create new agents"),
    ScopeDefinition("agent:update", "agent", "update", "Modify existing agents"),
    ScopeDefinition("agent:delete", "agent", "delete", "Delete agents"),
    ScopeDefinition("agent:execute", "agent", "execute", "Run/trigger agents"),
    # Secret scopes
    ScopeDefinition("secret:read", "secret", "read", "View secrets"),
    ScopeDefinition("secret:create", "secret", "create", "Create new secrets"),
    ScopeDefinition("secret:update", "secret", "update", "Modify existing secrets"),
    ScopeDefinition("secret:delete", "secret", "delete", "Delete secrets"),
    # Organization secret scopes
    ScopeDefinition("org:secret:read", "org:secret", "read", "View org-level secrets"),
    ScopeDefinition(
        "org:secret:create", "org:secret", "create", "Create org-level secrets"
    ),
    ScopeDefinition(
        "org:secret:update", "org:secret", "update", "Modify org-level secrets"
    ),
    ScopeDefinition(
        "org:secret:delete", "org:secret", "delete", "Delete org-level secrets"
    ),
    # Wildcard action scopes (for role assignments)
    ScopeDefinition(
        "action:*:execute", "action", "execute", "Execute any registry action"
    ),
    ScopeDefinition(
        "action:core.*:execute",
        "action:core",
        "execute",
        "Execute core registry actions",
    ),
]

# =============================================================================
# Preset Role Definitions
# =============================================================================

# Preset roles seeded per-organization.
# Slugs match the keys in PRESET_ROLE_SCOPES from scopes.py.


class RoleDefinition(NamedTuple):
    name: str
    description: str
    scopes: frozenset[str]


PRESET_ROLE_DEFINITIONS: dict[str, RoleDefinition] = {
    # slug → RoleDefinition(name, description, scopes)
    "workspace-intake": RoleDefinition(
        "Intake only",
        "Fill in and submit forms, no other workspace access",
        PRESET_ROLE_SCOPES["workspace-intake"],
    ),
    "workspace-viewer": RoleDefinition(
        "Workspace Viewer",
        "Read-only access to workspace resources",
        PRESET_ROLE_SCOPES["workspace-viewer"],
    ),
    "workspace-editor": RoleDefinition(
        "Workspace Editor",
        "Create and edit resources, no delete or admin access",
        PRESET_ROLE_SCOPES["workspace-editor"],
    ),
    "workspace-admin": RoleDefinition(
        "Workspace Admin",
        "Full workspace capabilities",
        PRESET_ROLE_SCOPES["workspace-admin"],
    ),
    "organization-owner": RoleDefinition(
        "Organization Owner",
        "Full organization control",
        PRESET_ROLE_SCOPES["organization-owner"],
    ),
    "organization-admin": RoleDefinition(
        "Organization Admin",
        "Organization admin without delete or billing update",
        PRESET_ROLE_SCOPES["organization-admin"],
    ),
    "organization-member": RoleDefinition(
        "Organization Member",
        "Basic organization membership",
        PRESET_ROLE_SCOPES["organization-member"],
    ),
}

_CUSTOM_SCOPE_BATCH_ROWS = 5_000


class ScopeInsertRow(TypedDict):
    id: UUID
    name: str
    resource: str
    action: str
    description: str
    source: ScopeSource
    source_ref: str
    organization_id: UUID | None


# =============================================================================
# Scope Seeding Functions
# =============================================================================


async def seed_system_scopes(session: AsyncSession) -> int:
    """Seed system scopes into the database.

    Uses PostgreSQL upsert (INSERT ... ON CONFLICT DO NOTHING) for idempotency.
    System scopes have organization_id=NULL and source='system'.

    Args:
        session: Database session

    Returns:
        Number of scopes inserted (0 if all already existed)
    """
    logger.info("Seeding system scopes", num_scopes=len(SYSTEM_SCOPE_DEFINITIONS))

    # Build values for bulk upsert
    values = [
        {
            "id": uuid4(),
            "name": name,
            "resource": resource,
            "action": action,
            "description": description,
            "source": ScopeSource.PLATFORM,
            "source_ref": None,
            "organization_id": None,
        }
        for name, resource, action, description in SYSTEM_SCOPE_DEFINITIONS
    ]

    # PostgreSQL upsert - do nothing on conflict (idempotent)
    stmt = pg_insert(Scope).values(values)
    stmt = stmt.on_conflict_do_nothing(
        index_elements=["name"], index_where=Scope.organization_id.is_(None)
    )

    result = await session.execute(stmt)
    await session.commit()

    inserted_count = result.rowcount or 0  # ty: ignore[missing-attribute]
    logger.info(
        "System scopes seeded",
        inserted=inserted_count,
        total=len(SYSTEM_SCOPE_DEFINITIONS),
    )
    return inserted_count


async def seed_registry_scopes(
    session: AsyncSession,
    action_keys: list[str],
) -> int:
    """Seed registry scopes.

    Current behavior seeds platform registry scopes only.
    """
    platform_inserted = await _seed_platform_registry_scopes(
        session,
        action_keys,
    )
    # Re-enable custom scope seeding when org-specific action keys differ from platform keys.
    # custom_inserted = await _seed_custom_registry_scopes(session, action_keys)
    return platform_inserted


async def _seed_platform_registry_scopes(
    session: AsyncSession,
    action_keys: list[str],
) -> int:
    """Seed platform registry action scopes in bulk."""
    if not action_keys:
        return 0

    logger.info(
        "Seeding registry scopes",
        num_actions=len(action_keys),
    )

    values = [
        _build_registry_scope_row(
            action_key=key,
            source=ScopeSource.PLATFORM,
            organization_id=None,
        )
        for key in action_keys
    ]

    return await _upsert_registry_scope_rows(
        session=session,
        values=values,
        source=ScopeSource.PLATFORM,
    )


def _build_registry_scope_row(
    *, action_key: str, source: ScopeSource, organization_id: UUID | None
) -> ScopeInsertRow:
    """Build a single scope insert row for a registry action key."""
    return {
        "id": uuid4(),
        "name": f"action:{action_key}:execute",
        "resource": "action",
        "action": "execute",
        "description": f"Execute {action_key} action",
        "source": source,
        "source_ref": action_key,
        "organization_id": organization_id,
    }


async def _upsert_registry_scope_rows(
    *,
    session: AsyncSession,
    values: list[ScopeInsertRow],
    source: ScopeSource,
) -> int:
    """Insert scope rows with conflict handling for platform vs org-scoped scopes."""
    if not values:
        return 0
    stmt = pg_insert(Scope).values(values)
    if source == ScopeSource.PLATFORM:
        stmt = stmt.on_conflict_do_nothing(
            index_elements=["name"], index_where=Scope.organization_id.is_(None)
        )
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=["organization_id", "name"])

    result = await session.execute(stmt)
    inserted_count = result.rowcount or 0  # ty: ignore[missing-attribute]

    logger.info(
        "Registry scopes seeded",
        inserted=inserted_count,
        total=len(values),
        source=source.value,
    )
    return inserted_count


# =============================================================================
# Role Seeding Functions
# =============================================================================


async def seed_system_roles_for_org(
    session: AsyncSession,
    org_id: UUID,
) -> None:
    """Seed system roles for a single organization.

    Upserts preset roles and reconciles their scope links to the definitions
    in code: missing links are added and extra links removed. Idempotent.

    Args:
        session: Database session
        org_id: Organization to seed roles for
    """
    logger.info("Seeding system roles for organization", organization_id=str(org_id))

    # 1) Upsert preset roles for this org.
    role_values = [
        {
            "id": uuid4(),
            "name": role_def.name,
            "slug": slug,
            "description": role_def.description,
            "organization_id": org_id,
            "created_by": None,
        }
        for slug, role_def in PRESET_ROLE_DEFINITIONS.items()
    ]

    role_insert_stmt = pg_insert(Role).values(role_values)
    role_insert_stmt = role_insert_stmt.on_conflict_do_update(
        index_elements=["organization_id", "slug"],
        set_={
            "name": role_insert_stmt.excluded.name,
            "description": role_insert_stmt.excluded.description,
        },
    )
    await session.execute(role_insert_stmt)

    # 2) Fetch all relevant global scopes.
    scope_stmt = select(Scope.id, Scope.name).where(Scope.organization_id.is_(None))
    scope_result = await session.execute(scope_stmt)
    scope_id_by_name: dict[str, UUID] = {
        scope_name: scope_id for scope_id, scope_name in scope_result.tuples().all()
    }

    # 3) Fetch preset roles for this org and insert role-scope links.
    role_stmt = select(Role.id, Role.slug).where(
        Role.organization_id == org_id,
        Role.slug.in_(PRESET_ROLE_DEFINITIONS),
    )
    role_result = await session.execute(role_stmt)

    role_scope_links: list[tuple[UUID, UUID]] = []
    preset_role_ids: list[UUID] = []
    missing_scope_count = 0
    for role_id, role_slug in role_result.tuples().all():
        if role_slug is None:
            continue
        role_def = PRESET_ROLE_DEFINITIONS.get(role_slug)
        if role_def is None:
            continue
        preset_role_ids.append(role_id)
        for scope_name in role_def.scopes:
            scope_id = scope_id_by_name.get(scope_name)
            if scope_id is None:
                logger.debug(
                    "Scope not found for system role",
                    scope_name=scope_name,
                    role_slug=role_slug,
                )
                missing_scope_count += 1
                continue
            role_scope_links.append((role_id, scope_id))

    if role_scope_links:
        role_scope_stmt = pg_insert(RoleScope).values(
            [
                {"role_id": role_id, "scope_id": scope_id}
                for role_id, scope_id in role_scope_links
            ]
        )
        role_scope_stmt = role_scope_stmt.on_conflict_do_nothing(
            index_elements=["role_id", "scope_id"]
        )
        await session.execute(role_scope_stmt)

    # 4) Remove links the definitions no longer carry. Preset role scopes are
    # not user-editable, so an extra link is always stale: a scope dropped from
    # a definition, or one an older app version re-seeded.
    removed_link_count = 0
    if preset_role_ids:
        stale_links_stmt = (
            delete(RoleScope)
            .where(RoleScope.role_id.in_(preset_role_ids))
            .returning(RoleScope.role_id)
        )
        if role_scope_links:
            stale_links_stmt = stale_links_stmt.where(
                tuple_(RoleScope.role_id, RoleScope.scope_id).not_in(role_scope_links)
            )
        result = await session.execute(stale_links_stmt)
        removed_link_count = len(result.all())

    logger.info(
        "System roles seeded for organization",
        organization_id=str(org_id),
        role_scope_count=len(role_scope_links),
        removed_link_count=removed_link_count,
        missing_scope_count=missing_scope_count,
    )


async def seed_system_roles_for_all_orgs(session: AsyncSession) -> list[UUID]:
    """Seed system roles for all existing organizations.

    This is called during app startup to ensure existing organizations
    have all system roles. Idempotent - will not create duplicate roles.

    Args:
        session: Database session

    Returns:
        List of organization IDs processed.
    """
    logger.info("Seeding system roles for all organizations")

    # Get all organizations
    org_stmt = select(Organization.id)
    org_result = await session.execute(org_stmt)
    org_ids = [row[0] for row in org_result.all()]

    if not org_ids:
        logger.info("No organizations found, skipping system role seeding")
        return []

    for org_id in org_ids:
        await seed_system_roles_for_org(session, org_id)

    await session.commit()

    logger.info(
        "System roles seeded for all organizations",
        num_orgs=len(org_ids),
    )
    return org_ids


async def seed_all_system_data(session: AsyncSession) -> dict[str, int]:
    """Seed all system scopes and roles.

    This is the main entry point for seeding during app startup.
    Seeds:
    1. System scopes (global, organization_id=NULL)
    2. System roles for all existing organizations

    Args:
        session: Database session

    Returns:
        Dict with counts of seeded items
    """
    logger.info("Starting system RBAC data seeding")

    # Seed system scopes first (roles reference scopes)
    scopes_created = await seed_system_scopes(session)

    # Seed system roles for all existing organizations
    processed_org_ids = await seed_system_roles_for_all_orgs(session)

    result = {
        "scopes_created": scopes_created,
        "orgs_processed": len(processed_org_ids),
    }

    logger.info("System RBAC data seeding complete", **result)
    return result
