"""RBAC scope definitions for Tracecat.

This module defines the default scope sets for preset roles.

Scopes follow the OAuth 2.0 format: `{resource}:{action}`

Standard actions (ordered by privilege):
- read: View/list resources
- create: Create new resources
- update: Modify existing resources
- delete: Remove resources
- execute: Run/trigger resources
"""

from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, cast, get_args

from tracecat.authz.enums import OrgRole, WorkspaceRole
from tracecat.identifiers import InternalServiceID

if TYPE_CHECKING:
    from tracecat.auth.types import Role

# Replaced by `workspace_sync:push` and `workspace_sync:pull`. They grant nothing
# in this version, but migrated custom roles and service accounts keep them
# until a contract migration drops them, and the previous app version still
# honors them. Grant ceilings treat them as held when the caller holds both
# replacements.
DEPRECATED_SYNC_SCOPES: frozenset[str] = frozenset(
    {"workflow:sync", "workspace_sync:sync"}
)
SYNC_REPLACEMENT_SCOPES: frozenset[str] = frozenset(
    {"workspace_sync:push", "workspace_sync:pull"}
)

# =============================================================================
# Workspace Role Scopes
# =============================================================================

# Intake-only users fill in forms and see nothing else in the workspace.
INTAKE_SCOPES: frozenset[str] = frozenset(
    {
        "form:read",
        "form:submit",
    }
)

VIEWER_SCOPES: frozenset[str] = frozenset(
    {
        "form:read",
        "form:submit",
        "form:submission:read",
        "workflow:read",
        "integration:read",
        "case:read",
        "table:read",
        "schedule:read",
        "trigger:read",
        "agent:read",
        "secret:read",
        "tag:read",
        "knowledge:read",
        "variable:read",
        "tunnel:read",
        "workspace:read",
        "workspace:member:read",
    }
)

EDITOR_SCOPES: frozenset[str] = VIEWER_SCOPES | frozenset(
    {
        "form:create",
        "form:update",
        "workspace_sync:push",
        "workflow:create",
        "workflow:update",
        "workflow:execute",
        "workflow:terminate",
        "integration:create",
        "integration:update",
        "case:create",
        "case:update",
        "table:create",
        "table:update",
        "schedule:create",
        "schedule:update",
        "trigger:create",
        "trigger:update",
        "trigger:delete",
        "agent:create",
        "agent:update",
        "agent:execute",
        "secret:create",
        "secret:update",
        "tag:create",
        "knowledge:create",
        "tag:update",
        "knowledge:update",
        "variable:create",
        "variable:update",
        "action:*:execute",
    }
)

ADMIN_SCOPES: frozenset[str] = EDITOR_SCOPES | frozenset(
    {
        # Pulling overwrites workspace resources from Git, so editors can only push.
        "workspace_sync:read",
        "workspace_sync:update",
        "workspace_sync:delete",
        "workspace_sync:pull",
        "form:delete",
        "form:submission:delete",
        "workflow:delete",
        "case:delete",
        # Import can write history, so it is not implied by case:create.
        "case:export",
        "case:import",
        "table:delete",
        "schedule:delete",
        "secret:delete",
        "tag:delete",
        "knowledge:delete",
        "variable:delete",
        "tunnel:create",
        "tunnel:update",
        "tunnel:delete",
        "agent:delete",
        "integration:delete",
        "workspace:update",
        "workspace:delete",
        "workspace:member:remove",
        # Send a notification to every workspace member
        "notification:broadcast",
        # Workspace RBAC visibility
        "workspace:rbac:read",
        # Workspace service account management
        "workspace:service_account:read",
        "workspace:service_account:create",
        "workspace:service_account:update",
        "workspace:service_account:disable",
        # Full action execution
        "action:*:execute",
    }
)

# =============================================================================
# Organization Role Scopes
# =============================================================================

# Org OWNER/ADMIN roles grant implicit access to ALL workspaces in the org.
# These scopes define WHAT they can do, not WHERE.

ORG_OWNER_SCOPES: frozenset[str] = frozenset(
    {
        # Org settings
        "org:read",
        "org:update",
        "org:delete",  # OWNER-only
        # Org member management
        "org:member:read",
        "org:member:invite",
        "org:member:remove",
        "org:member:update",
        # Billing (OWNER-only for updates)
        "org:billing:read",
        "org:billing:update",
        # Owner assignment (owner-only: delegate owner role)
        "org:owner:assign",
        # RBAC management
        "org:rbac:read",
        "org:rbac:create",
        "org:rbac:update",
        "org:rbac:delete",
        # SCIM provisioning administration
        "org:scim:manage",
        "org:scim:token",  # OWNER-only
        # Service account management
        "org:service_account:read",
        "org:service_account:create",
        "org:service_account:update",
        "org:service_account:disable",
        # Org settings management
        "org:settings:read",
        "org:settings:update",
        "org:settings:delete",
        # Org VCS provider credentials management
        "org:vcs:read",
        "org:vcs:update",
        "org:vcs:delete",
        # Registry management (org-level custom actions)
        "org:registry:read",
        "org:registry:create",
        "org:registry:update",
        "org:registry:delete",
        # Org-level workspace enumeration (list all workspaces in the org)
        "org:workspace:read",
        # Full workspace control across the org
        "workspace:read",
        "workspace:create",
        "workspace:update",
        "workspace:delete",
        "workspace:member:read",
        "workspace:member:remove",
        # Send a notification to every workspace member
        "notification:broadcast",
        # Workspace RBAC visibility
        "workspace:rbac:read",
        "workspace:service_account:read",
        "workspace:service_account:create",
        "workspace:service_account:update",
        "workspace:service_account:disable",
        # Full resource control
        "form:read",
        "form:create",
        "form:update",
        "form:delete",
        "form:submit",
        "form:submission:read",
        "form:submission:delete",
        "workflow:read",
        "workspace_sync:read",
        "workspace_sync:update",
        "workspace_sync:delete",
        "workspace_sync:push",
        "workspace_sync:pull",
        "workflow:create",
        "workflow:update",
        "workflow:delete",
        "workflow:execute",
        "workflow:terminate",
        "integration:read",
        "integration:create",
        "integration:update",
        "integration:delete",
        "case:read",
        "case:create",
        "case:update",
        "case:delete",
        # Import can write history, so it is not implied by case:create.
        "case:export",
        "case:import",
        "table:read",
        "table:create",
        "table:update",
        "table:delete",
        "tag:read",
        "knowledge:read",
        "tag:create",
        "knowledge:create",
        "tag:update",
        "knowledge:update",
        "tag:delete",
        "knowledge:delete",
        "variable:read",
        "variable:create",
        "variable:update",
        "variable:delete",
        "tunnel:read",
        "tunnel:create",
        "tunnel:update",
        "tunnel:delete",
        "schedule:read",
        "schedule:create",
        "schedule:update",
        "schedule:delete",
        "trigger:read",
        "trigger:create",
        "trigger:update",
        "trigger:delete",
        "agent:read",
        "agent:create",
        "agent:update",
        "agent:delete",
        "agent:execute",
        "secret:read",
        "secret:create",
        "secret:update",
        "secret:delete",
        # Organization secrets (org-scoped, not workspace-scoped)
        "org:secret:read",
        "org:secret:create",
        "org:secret:update",
        "org:secret:delete",
        # Full action execution
        "action:*:execute",
    }
)

ORG_ADMIN_SCOPES: frozenset[str] = frozenset(
    {
        # Org settings (no org delete)
        "org:read",
        "org:update",
        # Org member management
        "org:member:read",
        "org:member:invite",
        "org:member:remove",
        "org:member:update",
        # Billing (read only for admin)
        "org:billing:read",
        # RBAC management
        "org:rbac:read",
        "org:rbac:create",
        "org:rbac:update",
        "org:rbac:delete",
        # SCIM provisioning administration
        "org:scim:manage",
        # Service account management
        "org:service_account:read",
        "org:service_account:create",
        "org:service_account:update",
        "org:service_account:disable",
        # Org settings management
        "org:settings:read",
        "org:settings:update",
        "org:settings:delete",
        # Org VCS provider credentials management
        "org:vcs:read",
        "org:vcs:update",
        "org:vcs:delete",
        # Registry management (org-level custom actions)
        "org:registry:read",
        "org:registry:create",
        "org:registry:update",
        "org:registry:delete",
        # Org-level workspace enumeration (list all workspaces in the org)
        "org:workspace:read",
        # Full workspace control across the org
        "workspace:read",
        "workspace:create",
        "workspace:update",
        "workspace:delete",
        "workspace:member:read",
        "workspace:member:remove",
        # Send a notification to every workspace member
        "notification:broadcast",
        # Workspace RBAC visibility
        "workspace:rbac:read",
        "workspace:service_account:read",
        "workspace:service_account:create",
        "workspace:service_account:update",
        "workspace:service_account:disable",
        # Full resource control
        "form:read",
        "form:create",
        "form:update",
        "form:delete",
        "form:submit",
        "form:submission:read",
        "form:submission:delete",
        "workflow:read",
        "workspace_sync:read",
        "workspace_sync:update",
        "workspace_sync:delete",
        "workspace_sync:push",
        "workspace_sync:pull",
        "workflow:create",
        "workflow:update",
        "workflow:delete",
        "workflow:execute",
        "workflow:terminate",
        "integration:read",
        "integration:create",
        "integration:update",
        "integration:delete",
        "case:read",
        "case:create",
        "case:update",
        "case:delete",
        # Import can write history, so it is not implied by case:create.
        "case:export",
        "case:import",
        "table:read",
        "table:create",
        "table:update",
        "table:delete",
        "tag:read",
        "knowledge:read",
        "tag:create",
        "knowledge:create",
        "tag:update",
        "knowledge:update",
        "tag:delete",
        "knowledge:delete",
        "variable:read",
        "variable:create",
        "variable:update",
        "variable:delete",
        "tunnel:read",
        "tunnel:create",
        "tunnel:update",
        "tunnel:delete",
        "schedule:read",
        "schedule:create",
        "schedule:update",
        "schedule:delete",
        "trigger:read",
        "trigger:create",
        "trigger:update",
        "trigger:delete",
        "agent:read",
        "agent:create",
        "agent:update",
        "agent:delete",
        "agent:execute",
        "secret:read",
        "secret:create",
        "secret:update",
        "secret:delete",
        # Organization secrets (org-scoped, not workspace-scoped)
        "org:secret:read",
        "org:secret:create",
        "org:secret:update",
        "org:secret:delete",
        # Full action execution
        "action:*:execute",
    }
)

ORG_MEMBER_SCOPES: frozenset[str] = frozenset(
    {
        # Baseline org access; workspace/resource access, agents included,
        # requires a workspace role
        "org:read",
        "org:member:read",
        "org:registry:read",
        "org:secret:read",
    }
)

# Presence alone carries these; the preset role is granted implicitly, never
# assigned, so the floor and the role's scope set stay identical.
ORG_MEMBER_FLOOR_SCOPES: frozenset[str] = ORG_MEMBER_SCOPES

# The role row outlives its grants because legacy assignments reference it, but
# it is never listed, assigned or shown.
ORG_MEMBER_ROLE_SLUG = "organization-member"

# =============================================================================
# Preset Role -> Scope Set Mapping
# =============================================================================

PRESET_ROLE_SCOPES: dict[str, frozenset[str]] = {
    # Workspace roles
    "workspace-intake": INTAKE_SCOPES,
    "workspace-viewer": VIEWER_SCOPES,
    "workspace-editor": EDITOR_SCOPES,
    "workspace-admin": ADMIN_SCOPES,
    # Organization roles
    "organization-owner": ORG_OWNER_SCOPES,
    "organization-admin": ORG_ADMIN_SCOPES,
    "organization-member": ORG_MEMBER_SCOPES,
}


def is_org_level_role(scope_names: Iterable[str]) -> bool:
    """Return whether a role's scopes make it an organization-level role.

    Any ``org:*`` scope pins a role to org-wide grants. Every other role is a
    workspace role, granted on one workspace or org-wide for all of them.
    """
    return any(name.startswith("org:") for name in scope_names)


# Platform-owned roots with authorization meaning: role level and workspace
# administration. Custom scopes cannot claim them. action: stays open so custom
# registry actions can be granted.
RESERVED_SCOPE_ROOTS: frozenset[str] = frozenset({"org", "workspace"})


def is_reserved_scope_name(name: str) -> bool:
    """Return whether a custom scope name claims a platform-owned root.

    Scope matching is fnmatch-based, so a wildcard root such as ``*`` or ``o*``
    that matches a reserved root claims it too.
    """
    root = name.split(":", 1)[0]
    return any(fnmatchcase(reserved, root) for reserved in RESERVED_SCOPE_ROOTS)


# =============================================================================
# Service Principal Scope Allowlist
# =============================================================================

WORKSPACE_OPERATIONAL_SCOPES: frozenset[str] = frozenset(
    {
        # No form:submit or form:delete: workflows read and edit forms and
        # manage submissions, but never submit or remove a form.
        "form:read",
        "form:create",
        "form:update",
        "form:submission:read",
        "form:submission:delete",
        "workflow:read",
        "workspace_sync:read",
        "workspace_sync:push",
        "workspace_sync:pull",
        "workflow:create",
        "workflow:update",
        "workflow:delete",
        "workflow:execute",
        "workflow:terminate",
        "integration:read",
        "integration:create",
        "integration:update",
        "integration:delete",
        "case:read",
        "case:create",
        "case:update",
        "case:delete",
        "table:read",
        "table:create",
        "table:update",
        "table:delete",
        "variable:read",
        "variable:create",
        "variable:update",
        "variable:delete",
        "tunnel:read",
        "secret:read",
        "secret:create",
        "secret:update",
        "secret:delete",
        "agent:read",
        "agent:create",
        "agent:update",
        "agent:delete",
        "agent:execute",
        "schedule:read",
        "schedule:create",
        "schedule:update",
        "schedule:delete",
        "tag:read",
        "knowledge:read",
        "tag:create",
        "knowledge:create",
        "tag:update",
        "knowledge:update",
        "tag:delete",
        "knowledge:delete",
        "workspace:read",
        "workspace:create",
        "workspace:delete",
        "workspace:member:read",
        "deduplicate:create",
        "action:*:execute",
        "org:secret:read",
    }
)

# Grant baseline operational scopes to all known internal service IDs.
# Fine-grained admission is still enforced by service-role authentication.
SERVICE_PRINCIPAL_SCOPES: dict[InternalServiceID, frozenset[str]] = {
    cast(InternalServiceID, service_id): WORKSPACE_OPERATIONAL_SCOPES
    for service_id in get_args(InternalServiceID)
}


# =============================================================================
# Legacy Role Scope Backfill
# =============================================================================

_LEGACY_ORG_ROLE_TO_PRESET_SLUG: dict[OrgRole, str] = {
    OrgRole.OWNER: "organization-owner",
    OrgRole.ADMIN: "organization-admin",
    OrgRole.MEMBER: "organization-member",
}

_LEGACY_WORKSPACE_ROLE_TO_PRESET_SLUG: dict[WorkspaceRole, str] = {
    WorkspaceRole.ADMIN: "workspace-admin",
    WorkspaceRole.EDITOR: "workspace-editor",
    WorkspaceRole.VIEWER: "workspace-viewer",
}


def backfill_legacy_role_scopes(role: Role) -> Role:
    """Backfill scopes on a Role that was serialized before RBAC migration.

    During the RBAC migration, Temporal workflow histories may contain Role
    objects with scopes=None or scopes=frozenset() (the pre-migration defaults).
    These roles will fail scope checks on the new code paths.

    This function derives scopes from the role's existing fields:
    - Service roles: use SERVICE_PRINCIPAL_SCOPES
    - User roles: derive from workspace_role and org_role (same logic as
      the legacy membership fallback in compute_effective_scopes)

    Returns the role unchanged if it already has scopes populated.
    """
    if role.scopes:
        # Already has scopes — nothing to backfill
        return role

    scopes: set[str] = set()

    if role.type == "service" and role.service_id:
        service_scopes = SERVICE_PRINCIPAL_SCOPES.get(role.service_id)
        if service_scopes:
            scopes.update(service_scopes)
    elif role.type == "user":
        # Legacy Role objects from Temporal histories may carry org_role / workspace_role
        # as extra fields (Role has extra="allow"). Use getattr since they're not declared.
        org_role = getattr(role, "org_role", None)
        if org_role is not None:
            slug = _LEGACY_ORG_ROLE_TO_PRESET_SLUG.get(org_role)
            if slug is not None:
                scopes.update(PRESET_ROLE_SCOPES[slug])
        workspace_role = getattr(role, "workspace_role", None)
        if workspace_role is not None:
            slug = _LEGACY_WORKSPACE_ROLE_TO_PRESET_SLUG.get(workspace_role)
            if slug is not None:
                scopes.update(PRESET_ROLE_SCOPES[slug])

    if not scopes:
        return role

    # Role fields are frozen, so we need model_copy to set scopes
    return role.model_copy(update={"scopes": frozenset(scopes)})
