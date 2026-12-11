import uuid

from fastapi import APIRouter, HTTPException, Query, status

from tracecat import config
from tracecat.agent.folders.service import AgentFolderService
from tracecat.agent.preset.approvers import AgentPresetApproverService
from tracecat.agent.preset.schemas import (
    AgentPresetApproverRead,
    AgentPresetApproversUpdate,
    AgentPresetChannelToolsRead,
    AgentPresetCreate,
    AgentPresetMoveToFolder,
    AgentPresetRead,
    AgentPresetReadMinimal,
    AgentPresetToolPolicyPreview,
    AgentPresetToolPolicyRead,
    AgentPresetUpdate,
    AgentPresetValidationErrorResponse,
    AgentPresetVersionDiff,
    AgentPresetVersionRead,
    AgentPresetVersionReadMinimal,
    AgentPresetWorkflowReference,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.preset.workflow_references import (
    AgentPresetWorkflowReferenceService,
)
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import (
    CursorPaginatedResponse,
    CursorPaginationParams,
    PageParams,
)

router = APIRouter(prefix="/agent/presets", tags=["agent-presets"])


def _validation_error(exc: TracecatValidationError) -> HTTPException:
    detail = exc.detail if exc.detail is not None else str(exc)
    if isinstance(detail, dict) and "message" not in detail:
        detail = {**detail, "message": str(exc)}
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=detail,
    )


@router.get("", response_model=list[AgentPresetReadMinimal])
@require_scope("agent:read")
async def list_agent_presets(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    use_in_chat: bool | None = Query(default=None),
) -> list[AgentPresetReadMinimal]:
    """List all agent presets for the current workspace."""
    service = AgentPresetService(session, role=role)
    presets = await service.list_presets(use_in_chat=use_in_chat)
    return await service.build_preset_list_reads(presets)


@router.get(
    "/workflow-references",
    response_model=CursorPaginatedResponse[AgentPresetWorkflowReference],
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid cursor",
        },
    },
)
@require_scope("agent:read", "workflow:read")
async def list_agent_preset_workflow_references(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None, max_length=8192),
) -> CursorPaginatedResponse[AgentPresetWorkflowReference]:
    """Page through the workflows that run each agent preset."""
    service = AgentPresetWorkflowReferenceService(session, role=role)
    try:
        return await service.list_references(PageParams(limit=limit, cursor=cursor))
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.post(
    "/tool-policy",
    response_model=AgentPresetToolPolicyRead,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid tool policy selections",
        },
    },
)
@require_scope("agent:read")
async def preview_tool_policy(
    *,
    params: AgentPresetToolPolicyPreview,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetToolPolicyRead:
    """Evaluate unsaved tool selections without changing a preset."""
    try:
        return await AgentPresetService(session, role=role).preview_tool_policy(params)
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.post(
    "",
    response_model=AgentPresetRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid agent preset configuration",
        },
    },
)
@require_scope("agent:create")
async def create_agent_preset(
    *,
    params: AgentPresetCreate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetRead:
    """Create a new agent preset."""
    service = AgentPresetService(session, role=role)
    try:
        preset = await service.create_preset(params)
        return await service.build_preset_read(preset)
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.get(
    "/approver-options",
    response_model=CursorPaginatedResponse[AgentPresetApproverRead],
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid cursor",
        },
    },
)
@require_scope("agent:update", "workspace:member:read")
async def list_agent_preset_approver_options(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None, max_length=8192),
    search: str | None = Query(default=None, max_length=255),
) -> CursorPaginatedResponse[AgentPresetApproverRead]:
    """Page through the principals that already apply in this workspace."""
    service = AgentPresetApproverService(session, role=role)
    try:
        return await service.list_options(
            PageParams(limit=limit, cursor=cursor), search=search
        )
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.get(
    "/{preset_id}/approvers",
    response_model=CursorPaginatedResponse[AgentPresetApproverRead],
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid cursor",
        },
        status.HTTP_404_NOT_FOUND: {"description": "Agent preset not found"},
    },
)
@require_scope("agent:read")
async def list_agent_preset_approvers(
    *,
    preset_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None, max_length=8192),
) -> CursorPaginatedResponse[AgentPresetApproverRead]:
    """Page through who may approve the preset's tool calls; none = default rule."""
    if not await AgentPresetService(session, role=role).get_preset(preset_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset {preset_id} not found",
        )
    service = AgentPresetApproverService(session, role=role)
    try:
        return await service.list_approvers(
            preset_id, PageParams(limit=limit, cursor=cursor)
        )
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.post(
    "/{preset_id}/approvers",
    response_model=list[AgentPresetApproverRead],
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Approvers outside the workspace, or over the cap",
        },
        status.HTTP_404_NOT_FOUND: {"description": "Agent preset not found"},
    },
)
@require_scope("agent:update")
async def add_agent_preset_approvers(
    *,
    preset_id: uuid.UUID,
    params: AgentPresetApproversUpdate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> list[AgentPresetApproverRead]:
    """Add who may approve the preset's tool calls; idempotent, applies at once."""
    service = AgentPresetApproverService(session, role=role)
    try:
        return await service.add_approvers(preset_id, params.approvers)
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.delete(
    "/{preset_id}/approvers",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={status.HTTP_404_NOT_FOUND: {"description": "Agent preset not found"}},
)
@require_scope("agent:update")
async def remove_agent_preset_approvers(
    *,
    preset_id: uuid.UUID,
    params: AgentPresetApproversUpdate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> None:
    """Remove approvers; idempotent. Removing the last restores the default rule."""
    service = AgentPresetApproverService(session, role=role)
    try:
        await service.remove_approvers(preset_id, params.approvers)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.get("/{preset_id}", response_model=AgentPresetRead)
@require_scope("agent:read")
async def get_agent_preset(
    *,
    preset_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetRead:
    """Retrieve an agent preset by ID."""
    service = AgentPresetService(session, role=role)
    if not (preset := await service.get_preset(preset_id)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset with ID '{preset_id}' not found",
        )
    return await service.build_preset_read(preset)


@router.get("/by-slug/{slug}", response_model=AgentPresetRead)
@require_scope("agent:read")
async def get_agent_preset_by_slug(
    *,
    slug: str,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetRead:
    """Retrieve an agent preset by slug."""
    service = AgentPresetService(session, role=role)
    if not (preset := await service.get_preset_by_slug(slug)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset with slug '{slug}' not found",
        )
    return await service.build_preset_read(preset)


@router.get("/{preset_id}/channel-tools", response_model=AgentPresetChannelToolsRead)
@require_scope("agent:read")
async def list_agent_preset_channel_tools(
    *,
    preset_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetChannelToolsRead:
    """List the tools the agent's channel connections grant; approvals live in `tool_approvals`."""
    service = AgentPresetService(session, role=role)
    try:
        return await service.list_channel_tools(preset_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc


@router.patch(
    "/{preset_id}",
    response_model=AgentPresetRead,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid agent preset configuration",
        },
    },
)
@require_scope("agent:update")
async def update_agent_preset(
    *,
    preset_id: uuid.UUID,
    params: AgentPresetUpdate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetRead:
    """Update an existing agent preset."""
    service = AgentPresetService(session, role=role)
    if not (preset := await service.get_preset(preset_id)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset {preset_id} not found",
        )
    try:
        preset = await service.update_preset(preset, params)
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc
    except TracecatNotFoundError as e:
        # The preset can be soft-deleted between the lookup above and the
        # service's row lock; surface that race as a 404, not a 500.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return await service.build_preset_read(preset)


@router.delete(
    "/{preset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "description": "Agent preset is the default agent of an installed channel app"
        },
        status.HTTP_404_NOT_FOUND: {"description": "Agent preset not found"},
    },
)
@require_scope("agent:delete")
async def delete_agent_preset(
    *,
    preset_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> None:
    """Delete an agent preset."""
    service = AgentPresetService(session, role=role)
    if not (preset := await service.get_preset(preset_id)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset {preset_id} not found",
        )
    try:
        await service.delete_preset(preset)
    except TracecatNotFoundError as e:
        # The preset can be soft-deleted between the lookup above and the
        # service's row lock; surface that race as a 404, not a 500.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except TracecatValidationError as e:
        raise _validation_error(e) from e


@router.get(
    "/{preset_id}/versions",
    response_model=CursorPaginatedResponse[AgentPresetVersionReadMinimal],
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid agent preset configuration",
        },
    },
)
@require_scope("agent:read")
async def list_agent_preset_versions(
    *,
    preset_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None),
    reverse: bool = Query(default=False),
) -> CursorPaginatedResponse[AgentPresetVersionReadMinimal]:
    """List immutable versions for an agent preset."""
    service = AgentPresetService(session, role=role)
    if not await service.get_preset(preset_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset {preset_id} not found",
        )
    try:
        return await service.list_versions(
            preset_id,
            CursorPaginationParams(limit=limit, cursor=cursor, reverse=reverse),
        )
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.get(
    "/{preset_id}/versions/{version_id}",
    response_model=AgentPresetVersionRead,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid agent preset configuration",
        },
    },
)
@require_scope("agent:read")
async def get_agent_preset_version(
    *,
    preset_id: uuid.UUID,
    version_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetVersionRead:
    """Retrieve an immutable agent preset version."""
    service = AgentPresetService(session, role=role)
    version = await service.get_active_version(
        preset_id=preset_id,
        version_id=version_id,
    )
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset version '{version_id}' not found",
        )
    try:
        return await service.build_version_read(version)
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.get(
    "/{preset_id}/versions/{version_id}/compare",
    response_model=AgentPresetVersionDiff,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid agent preset configuration",
        },
    },
)
@require_scope("agent:read")
async def compare_agent_preset_versions(
    *,
    preset_id: uuid.UUID,
    version_id: uuid.UUID,
    compare_to: uuid.UUID = Query(..., description="Version ID to compare against"),
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetVersionDiff:
    """Compare two preset versions belonging to the same preset."""
    service = AgentPresetService(session, role=role)
    base_version = await service.get_active_version(
        preset_id=preset_id,
        version_id=version_id,
    )
    compare_version = await service.get_active_version(
        preset_id=preset_id,
        version_id=compare_to,
    )
    if base_version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset version '{version_id}' not found",
        )
    if compare_version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset version '{compare_to}' not found",
        )
    try:
        return await service.compare_versions(base_version, compare_version)
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc


@router.post(
    "/{preset_id}/versions/{version_id}/restore",
    response_model=AgentPresetRead,
    responses={
        status.HTTP_400_BAD_REQUEST: {
            "model": AgentPresetValidationErrorResponse,
            "description": "Invalid agent preset configuration",
        },
    },
)
@require_scope("agent:update")
async def restore_agent_preset_version(
    *,
    preset_id: uuid.UUID,
    version_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentPresetRead:
    """Restore a historical preset version as current."""
    service = AgentPresetService(session, role=role)
    preset = await service.get_preset(preset_id)
    if preset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset {preset_id} not found",
        )
    version = await service.get_version(version_id)
    if version is None or version.preset_id != preset_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent preset version '{version_id}' not found",
        )
    try:
        restored = await service.restore_version(preset, version)
    except TracecatNotFoundError as exc:
        # The preset can be soft-deleted between the lookup above and the
        # service's row lock; surface that race as a 404, not a 500.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TracecatValidationError as exc:
        raise _validation_error(exc) from exc
    return await service.build_preset_read(restored)


@router.post(
    "/{preset_id}/move",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["agent-presets"],
)
@require_scope("agent:update")
async def move_agent_preset_to_folder(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    preset_id: uuid.UUID,
    params: AgentPresetMoveToFolder,
) -> None:
    """Move an agent preset to a folder."""
    folder_service = AgentFolderService(session, role=role)
    if params.folder_path and params.folder_path != "/":
        folder = await folder_service.get_folder_by_path(params.folder_path)
        if not folder:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Folder with path '{params.folder_path}' not found",
            )
    else:
        folder = None

    try:
        await folder_service.move_preset(preset_id, folder)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
