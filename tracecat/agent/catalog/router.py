"""Routes for agent model catalog."""

from uuid import UUID

from fastapi import APIRouter, Body, HTTPException, Query, status

from tracecat.agent.access.schemas import (
    WorkspaceAgentModelAccessRead,
    WorkspaceAgentModelAccessUpdate,
)
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.catalog.cloud_resolution import (
    load_cloud_model_probe,
    probe_cloud_customer_model_id,
)
from tracecat.agent.catalog.match_service import AgentCatalogMatchService
from tracecat.agent.catalog.schemas import (
    AgentCatalogCreate,
    AgentCatalogListResponse,
    AgentCatalogRead,
    AgentCatalogUpdate,
    CatalogModelMatchRead,
    CatalogModelMatchUpdate,
    WorkspaceAgentModelListResponse,
)
from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.api.common import route_name_unique_id
from tracecat.auth.dependencies import (
    OrgActorRole,
    OrgUserRole,
    WorkspaceActorRouteRole,
)
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import CursorPaginationParams

router = APIRouter(generate_unique_id_function=route_name_unique_id)


@router.get(
    "/organization/agent-catalog",
    tags=["agent-catalog"],
    response_model=AgentCatalogListResponse,
)
@require_scope("agent:read")
async def list_catalog(
    role: OrgActorRole,
    session: AsyncDBSession,
    provider: str | None = Query(None),
    model_name: str | None = Query(None),
    cursor: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
) -> AgentCatalogListResponse:
    """List catalog entries with optional filtering and pagination."""
    # Workspace-bound keys must use the workspace-effective model view instead.
    if role.type == "service_account" and role.bound_workspace_id is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    service = AgentCatalogService(session=session)
    try:
        params = CursorPaginationParams(cursor=cursor, limit=limit)
        items, next_cursor = await service.list_catalog(
            org_id=role.organization_id,
            provider_filter=provider,
            model_name_filter=model_name,
            cursor_params=params,
        )
        return AgentCatalogListResponse(items=items, next_cursor=next_cursor)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.get(
    "/organization/agent-catalog/{catalog_id}",
    tags=["agent-catalog"],
    response_model=AgentCatalogRead,
)
@require_scope("agent:read")
async def get_catalog_entry(
    catalog_id: UUID,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> AgentCatalogRead:
    """Get a specific catalog entry."""
    assert role.organization_id is not None  # OrgActorRole guarantees this
    # Workspace-bound keys must use the workspace-effective model view instead.
    if role.type == "service_account" and role.bound_workspace_id is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    service = AgentCatalogService(session=session)
    try:
        row = await service.get_catalog_entry(
            org_id=role.organization_id,
            catalog_id=catalog_id,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    return AgentCatalogRead.model_validate(row)


@router.post(
    "/organization/agent-catalog",
    tags=["agent-catalog"],
    response_model=AgentCatalogRead,
    status_code=status.HTTP_201_CREATED,
)
@require_scope("agent:create")
async def create_catalog_entry(
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentCatalogCreate = Body(...),
) -> AgentCatalogRead:
    """Create an org-scoped catalog entry and auto-enable it at the org level."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    catalog_service = AgentCatalogService(session=session)
    access_service = AgentModelAccessService(session=session, role=role)
    metadata = params.model_dump(exclude={"model_provider", "model_name"})
    probe = await load_cloud_model_probe(
        session,
        role=role,
        model_provider=params.model_provider,
        metadata=metadata,
    )
    if probe is not None:
        # Release the read transaction before making the outbound cloud probe.
        await session.rollback()
        if resolved := await probe_cloud_customer_model_id(probe):
            metadata[resolved[0]] = resolved[1]
    try:
        row = await catalog_service.create_catalog_entry(
            org_id=role.organization_id,
            model_provider=params.model_provider,
            model_name=params.model_name,
            metadata=metadata,
        )
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    try:
        await access_service.enable_model(row.id)
    except TracecatValidationError:
        # Already enabled — ignore duplicate access row
        pass
    return AgentCatalogRead.model_validate(row)


@router.patch(
    "/organization/agent-catalog/{catalog_id}",
    tags=["agent-catalog"],
    response_model=AgentCatalogRead,
)
@require_scope("agent:update")
async def update_catalog_entry(
    catalog_id: UUID,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentCatalogUpdate = Body(...),
) -> AgentCatalogRead:
    """Update metadata on an org-scoped catalog entry."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    service = AgentCatalogService(session=session)
    try:
        row = await service.get_catalog_entry(
            org_id=role.organization_id,
            catalog_id=catalog_id,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    existing_metadata = dict(row.model_metadata or {})
    metadata = params.model_dump(exclude={"model_provider"}, exclude_unset=True)
    probe = await load_cloud_model_probe(
        session,
        role=role,
        model_provider=params.model_provider,
        metadata=metadata,
        existing_metadata=existing_metadata,
    )
    try:
        if probe is not None:
            # Release the read transaction before probing, then reload the row.
            await session.rollback()
            if resolved := await probe_cloud_customer_model_id(probe):
                metadata[resolved[0]] = resolved[1]
            row = await service.get_catalog_entry(
                org_id=role.organization_id,
                catalog_id=catalog_id,
            )
        updated = await service.update_catalog_entry(
            row,
            org_id=role.organization_id,
            expected_provider=params.model_provider,
            metadata=metadata,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return AgentCatalogRead.model_validate(updated)


@router.delete(
    "/organization/agent-catalog/{catalog_id}",
    tags=["agent-catalog"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("agent:delete")
async def delete_catalog_entry(
    catalog_id: UUID,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> None:
    """Delete an org-scoped catalog entry."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    service = AgentCatalogService(session=session)
    try:
        row = await service.get_catalog_entry(
            org_id=role.organization_id,
            catalog_id=catalog_id,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    try:
        await service.delete_catalog_entry(row, org_id=role.organization_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e


@router.get(
    "/organization/agent-catalog/{catalog_id}/model-match",
    tags=["agent-catalog"],
    response_model=CatalogModelMatchRead,
)
@require_scope("agent:read")
async def get_catalog_model_match(
    catalog_id: UUID,
    role: OrgUserRole,
    session: AsyncDBSession,
    query: str | None = Query(None, max_length=200),
    limit: int = Query(20, ge=1, le=100),
) -> CatalogModelMatchRead:
    """Return an org-scoped catalog row's active bundled match and ranked override options."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    service = AgentCatalogMatchService(session=session)
    try:
        return await service.suggest_catalog_model_match(
            org_id=role.organization_id,
            catalog_id=catalog_id,
            query=query,
            limit=limit,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.put(
    "/organization/agent-catalog/{catalog_id}/model-match",
    tags=["agent-catalog"],
    response_model=AgentCatalogRead,
)
@require_scope("agent:update")
async def set_catalog_model_match(
    catalog_id: UUID,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: CatalogModelMatchUpdate = Body(...),
) -> AgentCatalogRead:
    """Set a persistent bundled model match override on an org-scoped catalog row."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    service = AgentCatalogMatchService(session=session)
    try:
        updated = await service.set_catalog_model_match(
            org_id=role.organization_id,
            catalog_id=catalog_id,
            match_id=params.match_id,
        )
        await session.commit()
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return AgentCatalogRead.model_validate(updated)


@router.delete(
    "/organization/agent-catalog/{catalog_id}/model-match",
    tags=["agent-catalog"],
    response_model=AgentCatalogRead,
)
@require_scope("agent:update")
async def clear_catalog_model_match(
    catalog_id: UUID,
    role: OrgUserRole,
    session: AsyncDBSession,
) -> AgentCatalogRead:
    """Override an org-scoped catalog row to unmatched / no price."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    service = AgentCatalogMatchService(session=session)
    try:
        updated = await service.clear_catalog_model_match(
            org_id=role.organization_id,
            catalog_id=catalog_id,
        )
        await session.commit()
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return AgentCatalogRead.model_validate(updated)


@router.get(
    "/workspaces/{workspace_id}/agent-models",
    tags=["agent-model-access"],
    response_model=WorkspaceAgentModelListResponse,
)
@require_scope("agent:read")
async def get_workspace_models(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> WorkspaceAgentModelListResponse:
    """Get models accessible to a workspace, and its default model.

    Returns the full effective set; the list is bounded by org enablement
    and is expected to be small, so pagination is not used here. The default
    is the organization's default model, if it is enabled for this workspace.
    """
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )

    access_service = AgentModelAccessService(session=session, role=role)
    try:
        return await access_service.list_workspace_models(workspace_id=workspace_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e


@router.get(
    "/workspaces/{workspace_id}/agent-model-access",
    tags=["agent-model-access"],
    response_model=WorkspaceAgentModelAccessRead,
)
@require_scope("agent:read")
async def get_workspace_model_access(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> WorkspaceAgentModelAccessRead:
    """Get a workspace's model subset and the organization models it can use."""
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )

    access_service = AgentModelAccessService(session=session, role=role)
    return await access_service.get_workspace_model_access(workspace_id=workspace_id)


@router.put(
    "/workspaces/{workspace_id}/agent-model-access",
    tags=["agent-model-access"],
    response_model=WorkspaceAgentModelAccessRead,
)
@require_scope("agent:update")
async def update_workspace_model_access(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: WorkspaceAgentModelAccessUpdate = Body(...),
) -> WorkspaceAgentModelAccessRead:
    """Replace a workspace's model subset, or clear it to inherit the org's models.

    Every catalog ID must be enabled for the organization.
    """
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )

    access_service = AgentModelAccessService(session=session, role=role)
    try:
        return await access_service.set_workspace_model_access(
            workspace_id=workspace_id, params=params
        )
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
