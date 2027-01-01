from __future__ import annotations

from tracecat.authz.enums import ScopeSource

WORKSPACE_SERVICE_ACCOUNT_ASSIGNABLE_SCOPES: frozenset[str] = frozenset(
    {
        "agent:read",
        "agent:create",
        "agent:update",
        "agent:delete",
        "agent:execute",
        "case:read",
        "case:create",
        "case:update",
        "case:delete",
        "form:read",
        "form:create",
        "form:update",
        "form:delete",
        "form:submit",
        "form:submission:read",
        "form:submission:delete",
        "integration:read",
        "integration:create",
        "integration:update",
        "integration:delete",
        "schedule:read",
        "schedule:create",
        "schedule:update",
        "schedule:delete",
        "trigger:read",
        "trigger:create",
        "trigger:update",
        "trigger:delete",
        "secret:read",
        "secret:create",
        "secret:update",
        "secret:delete",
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
        "workflow:read",
        "workspace_sync:read",
        "workspace_sync:update",
        "workspace_sync:delete",
        "workspace_sync:push",
        "workspace_sync:pull",
        # Deprecated: grant nothing since the push/pull split. Still accepted so
        # service accounts migrated with them can be edited until they are dropped.
        "workflow:sync",
        "workspace_sync:sync",
        "workflow:create",
        "workflow:update",
        "workflow:delete",
        "workflow:execute",
        "workflow:terminate",
        "workspace:read",
        "workspace:update",
        "workspace:delete",
        "workspace:member:read",
        "workspace:member:invite",
        "workspace:member:remove",
    }
)

ORG_SERVICE_ACCOUNT_ASSIGNABLE_SCOPES: frozenset[str] = (
    WORKSPACE_SERVICE_ACCOUNT_ASSIGNABLE_SCOPES
    | frozenset(
        {
            "org:read",
            # Lets access-review tools list organization members.
            "org:member:read",
            "org:secret:read",
            "org:secret:create",
            "org:secret:update",
            "org:secret:delete",
            "org:settings:read",
            "org:settings:update",
            "org:settings:delete",
            "org:vcs:read",
            "org:vcs:update",
            "org:vcs:delete",
            "org:workspace:read",
            "workspace:create",
            # Lets CI pipelines look up and sync custom registry repositories.
            "org:registry:read",
            "org:registry:update",
            # RBAC management — lets a service account mirror user/role
            # assignments across workspaces (e.g. membership-sync principals).
            "org:rbac:read",
            "org:rbac:create",
            "org:rbac:update",
            "org:rbac:delete",
        }
    )
)


def is_platform_action_execute_scope(name: str) -> bool:
    return name.startswith("action:") and name.endswith(":execute")


def is_org_service_account_assignable_scope(
    *,
    name: str,
    source: ScopeSource,
    organization_id_present: bool,
) -> bool:
    if organization_id_present or source != ScopeSource.PLATFORM:
        return False
    return (
        name in ORG_SERVICE_ACCOUNT_ASSIGNABLE_SCOPES
        or is_platform_action_execute_scope(name)
    )


def is_workspace_service_account_assignable_scope(
    *,
    name: str,
    source: ScopeSource,
    organization_id_present: bool,
) -> bool:
    if organization_id_present or source != ScopeSource.PLATFORM:
        return False
    return (
        name in WORKSPACE_SERVICE_ACCOUNT_ASSIGNABLE_SCOPES
        or is_platform_action_execute_scope(name)
    )
