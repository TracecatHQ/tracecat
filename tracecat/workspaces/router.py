from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)
from sqlalchemy.exc import IntegrityError, NoResultFound

from tracecat import config
from tracecat.auth.credentials import RoleACL
from tracecat.auth.dependencies import OrgActorRole
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope, require_scope
from tracecat.authz.service import MembershipService
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import Workspace
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatManagementError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import UserID, WorkspaceID
from tracecat.logger import logger
from tracecat.pagination import CursorPaginatedResponse, PageParams, PaginationError
from tracecat.settings.service import workspace_allows_error_details
from tracecat.workspaces.schemas import (
    WorkspaceAssignee,
    WorkspaceCreate,
    WorkspaceMember,
    WorkspaceMembershipCreate,
    WorkspaceMembershipRead,
    WorkspaceRead,
    WorkspaceReadMinimal,
    WorkspaceSearch,
    WorkspaceSettingsRead,
    WorkspaceUpdate,
)
from tracecat.workspaces.service import _GIT_SYNC_SETTINGS_KEYS, WorkspaceService

router = APIRouter(prefix="/workspaces", tags=["workspaces"])

# Workspace role types for path-based workspace access
WorkspaceUserInPath = Annotated[
    Role,
    RoleACL(
        allow_user=True,
        allow_service=False,
        allow_api_key=True,
        require_workspace="yes",
        workspace_id_in_path=True,
    ),
]
# === Management === #


@router.get("")
@require_scope("org:read", "org:workspace:read", "workspace:read", require_all=False)
async def list_workspaces(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> list[WorkspaceReadMinimal]:
    """List workspaces the user has access to.

    Access
    ------
    - Org owners/admins (have `org:workspace:read` scope): See all workspaces in the org.
    - Org members (have `org:read` scope): See only workspaces where they are a member.
    - Workspace-bound service accounts: See only their bound workspace.

    Membership limits workspace-scoped access to the actor's workspaces.
    """
    service = WorkspaceService(session, role=role)
    try:
        workspaces = await service.list_accessible_workspaces()
    except TracecatAuthorizationError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e
    return [WorkspaceReadMinimal(id=ws.id, name=ws.name) for ws in workspaces]


@router.post("", status_code=status.HTTP_201_CREATED)
@require_scope("workspace:create")
async def create_workspace(
    *,
    role: OrgActorRole,
    params: WorkspaceCreate,
    session: AsyncDBSession,
) -> WorkspaceReadMinimal:
    """Create a new workspace.

    Authorization
    -------------
    - Admin: Can create a workspace for any user.
    """
    if role.type == "service_account" and role.bound_workspace_id is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    service = WorkspaceService(session, role=role)
    try:
        workspace = await service.create_workspace(params.name)
    except TracecatAuthorizationError as e:
        logger.warning(
            "User does not have the required scope",
            role=role,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e
    except IntegrityError as e:
        if not is_unique_violation(e, "uq_workspace_id"):
            raise
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Resource already exists"
        ) from e
    return WorkspaceReadMinimal(id=workspace.id, name=workspace.name)


# NOTE: This route must be defined before the route for getting a single workspace for both to work
@router.get("/search")
@require_scope("org:read", "org:workspace:read", "workspace:read", require_all=False)
async def search_workspaces(
    *,
    role: OrgActorRole,
    session: AsyncDBSession,
    params: WorkspaceSearch = Depends(),
) -> list[WorkspaceReadMinimal]:
    """Return Workflow as title, description, list of Action JSONs, adjacency list of Action IDs."""
    service = WorkspaceService(session, role=role)
    try:
        workspaces = await service.search_workspaces(params)
    except TracecatAuthorizationError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from e
    return [WorkspaceReadMinimal(id=ws.id, name=ws.name) for ws in workspaces]


def _can_read_full_workspace(role: Role) -> bool:
    return role.scopes is None or has_scope(role.scopes, "workspace:read")


def _workspace_read_for_role(
    workspace: Workspace,
    role: Role,
    *,
    unsafe_disable_secret_error_withholding_allowed: bool = False,
) -> WorkspaceRead:
    raw_settings = workspace.settings or {}
    if _can_read_full_workspace(role):
        return WorkspaceRead(
            id=workspace.id,
            name=workspace.name,
            settings=WorkspaceSettingsRead.model_validate(raw_settings),
            default_agent_preset_id=workspace.default_agent_preset_id,
            organization_id=workspace.organization_id,
            unsafe_disable_secret_error_withholding_allowed=(
                unsafe_disable_secret_error_withholding_allowed
            ),
        )
    git_only_settings = {
        key: value
        for key, value in raw_settings.items()
        if key in _GIT_SYNC_SETTINGS_KEYS
    }
    return WorkspaceRead(
        id=workspace.id,
        name=workspace.name,
        settings=WorkspaceSettingsRead.model_validate(git_only_settings),
        default_agent_preset_id=None,
        organization_id=workspace.organization_id,
        unsafe_disable_secret_error_withholding_allowed=False,
    )


@router.get("/{workspace_id}")
@require_scope(
    "workspace:read",
    "workspace_sync:read",
    "workspace_sync:update",
    "workspace_sync:delete",
    "workspace_sync:push",
    "workspace_sync:pull",
    require_all=False,
)
async def get_workspace(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    session: AsyncDBSession,
) -> WorkspaceRead:
    """Return workspace details (or Git sync connection fields for Git-sync-only roles)."""
    service = WorkspaceService(session, role=role)
    workspace = await service.get_workspace(workspace_id)
    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found"
        )

    allows_error_details = (
        await workspace_allows_error_details(
            organization_id=workspace.organization_id,
            workspace_id=workspace.id,
            session=session,
        )
        if _can_read_full_workspace(role)
        else False
    )
    return _workspace_read_for_role(
        workspace,
        role,
        unsafe_disable_secret_error_withholding_allowed=allows_error_details,
    )


@router.patch("/{workspace_id}", status_code=status.HTTP_200_OK)
@require_scope(
    "workspace:update",
    "workspace_sync:update",
    "workspace_sync:delete",
    require_all=False,
)
async def update_workspace(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    params: WorkspaceUpdate,
    session: AsyncDBSession,
) -> WorkspaceRead:
    """Update a workspace."""
    service = WorkspaceService(session, role=role)
    workspace = await service.get_workspace(workspace_id)
    if workspace is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found"
        )
    logger.info("Updating workspace", params=params)
    try:
        updated = await service.update_workspace(workspace, params=params)
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return _workspace_read_for_role(updated, role)


@router.delete(
    "/{workspace_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("workspace:delete")
async def delete_workspace(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    session: AsyncDBSession,
) -> None:
    """Delete a workspace."""

    service = WorkspaceService(session, role=role)
    try:
        await service.delete_workspace(workspace_id)
    except NoResultFound as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found"
        ) from e
    except TracecatManagementError as e:
        raise HTTPException(
            detail=str(e),
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from e


# === Memberships === #
@router.get("/{workspace_id}/members")
@require_scope("workspace:member:read")
async def list_workspace_members(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    session: AsyncDBSession,
) -> list[WorkspaceMember]:
    """List members of a workspace."""
    service = MembershipService(session, role=role)
    memberships = await service.list_workspace_members(workspace_id)
    return memberships


@router.get(
    "/{workspace_id}/assignees",
    response_model=CursorPaginatedResponse[WorkspaceAssignee],
    responses={
        status.HTTP_400_BAD_REQUEST: {"description": "Invalid pagination cursor."},
    },
)
@require_scope("workspace:member:read")
async def list_workspace_assignees(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    session: AsyncDBSession,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum items per page",
    ),
    cursor: str | None = Query(
        default=None,
        max_length=8192,
        description="Opaque continuation cursor from a previous page",
    ),
    search: str | None = Query(
        default=None,
        max_length=255,
        description="Case-insensitive substring match against name or email",
    ),
) -> CursorPaginatedResponse[WorkspaceAssignee]:
    """Page through active users assignable to cases or tasks in a workspace."""
    service = MembershipService(session, role=role)
    try:
        return await service.list_workspace_assignees(
            workspace_id,
            PageParams(limit=limit, cursor=cursor),
            search=search,
        )
    except PaginationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.detail or str(exc),
        ) from exc


@router.get("/{workspace_id}/memberships")
@require_scope("workspace:member:read")
async def list_workspace_memberships(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    session: AsyncDBSession,
) -> list[WorkspaceMembershipRead]:
    """List memberships of a workspace."""
    service = MembershipService(session, role=role)
    memberships = await service.list_memberships(workspace_id)
    return [
        WorkspaceMembershipRead(
            user_id=membership.user_id,
            workspace_id=membership.workspace_id,
        )
        for membership in memberships
    ]


@router.post(
    "/{workspace_id}/memberships",
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "User is not a member of the organization."
        },
        status.HTTP_409_CONFLICT: {
            "description": "User is already a member of the workspace."
        },
    },
)
# Org inviters can already grant workspace roles through invitations; the
# scope ceiling in create_membership still bounds the role granted.
@require_scope("workspace:member:invite", "org:member:invite", require_all=False)
async def create_workspace_membership(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    params: WorkspaceMembershipCreate,
    session: AsyncDBSession,
) -> WorkspaceMembershipRead:
    """Create a workspace membership for a user."""
    logger.info(
        f"User {role.user_id} requesting to create membership for {params.user_id} in workspace {workspace_id}"
    )
    service = MembershipService(session, role=role)
    try:
        # TracecatAuthorizationError intentionally propagates: the API-wide
        # handler maps it to 403, which is correct for a scope-ceiling denial.
        await service.create_membership(workspace_id, params=params)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except IntegrityError as e:
        if not is_unique_violation(
            e,
            "uq_user_role_assignment_user_id_workspace_id",
            "pk_membership",
        ):
            raise
        logger.error("INTEGRITY ERROR", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User is already a member of workspace.",
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return WorkspaceMembershipRead(user_id=params.user_id, workspace_id=workspace_id)


@router.get("/{workspace_id}/memberships/{user_id}")
@require_scope("workspace:member:read")
async def get_workspace_membership(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    user_id: UserID,
    session: AsyncDBSession,
) -> WorkspaceMembershipRead:
    """Get a workspace membership for a user."""
    service = MembershipService(session, role=role)
    membership = await service.get_membership(workspace_id, user_id=user_id)
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found",
        )
    return WorkspaceMembershipRead(
        user_id=membership.user_id,
        workspace_id=membership.workspace_id,
    )


@router.delete(
    "/{workspace_id}/memberships/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_409_CONFLICT: {
            "description": "User remains a member through a group."
        }
    },
)
@require_scope("workspace:member:remove")
async def delete_workspace_membership(
    *,
    role: WorkspaceUserInPath,
    workspace_id: WorkspaceID,
    user_id: UserID,
    session: AsyncDBSession,
) -> None:
    """Delete a workspace membership."""
    service = MembershipService(session, role=role)
    try:
        await service.delete_membership(workspace_id, user_id=user_id)
    except TracecatConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
