"""Routes for agent model catalog."""

from uuid import UUID

from fastapi import APIRouter, Body, HTTPException, Query, status

from tracecat.agent.access.schemas import (
    WorkspaceAgentModelAccessRead,
    WorkspaceAgentModelAccessUpdate,
)
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.catalog.schemas import (
    AgentCatalogAdminListResponse,
    AgentCatalogAdminRead,
    AgentCatalogCreate,
    AgentCatalogListResponse,
    AgentCatalogRead,
    AgentCatalogTokenRates,
    AgentCatalogUpdate,
    WorkspaceAgentModelListResponse,
)
from tracecat.agent.catalog.service import (
    CUSTOMER_RATES_SCOPE,
    UNCHANGED,
    AgentCatalogService,
)
from tracecat.api.common import route_name_unique_id
from tracecat.auth.dependencies import (
    OrgActorRole,
    OrgUserRole,
    WorkspaceActorRouteRole,
)
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope, require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import AgentCatalog
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.pagination import CursorPaginationParams

router = APIRouter(generate_unique_id_function=route_name_unique_id)


def _can_manage_customer_rates(role: Role) -> bool:
    return role.scopes is not None and has_scope(role.scopes, CUSTOMER_RATES_SCOPE)


def _catalog_read(
    row: AgentCatalog,
    role: Role,
    *,
    customer_rates: AgentCatalogTokenRates | None = None,
) -> AgentCatalogAdminRead | AgentCatalogRead:
    """Serialize a catalog row, with customer rates only for org admins."""
    if _can_manage_customer_rates(role):
        return AgentCatalogAdminRead.from_catalog(row, customer_rates=customer_rates)
    return AgentCatalogRead.model_validate(row)


@router.get(
    "/organization/agent-catalog",
    tags=["agent-catalog"],
    response_model=AgentCatalogAdminListResponse | AgentCatalogListResponse,
)
@require_scope("agent:read")
async def list_catalog(
    role: OrgActorRole,
    session: AsyncDBSession,
    provider: str | None = Query(None),
    model_name: str | None = Query(None),
    cursor: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
) -> AgentCatalogAdminListResponse | AgentCatalogListResponse:
    """List catalog entries with optional filtering and pagination."""
    # Workspace-bound keys must use the workspace-effective model view instead.
    if role.type == "service_account" and role.bound_workspace_id is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    service = AgentCatalogService(session=session)
    try:
        params = CursorPaginationParams(cursor=cursor, limit=limit)
        rows, next_cursor = await service.list_catalog(
            org_id=role.organization_id,
            provider_filter=provider,
            model_name_filter=model_name,
            cursor_params=params,
        )
        if _can_manage_customer_rates(role):
            assert role.organization_id is not None  # OrgActorRole guarantees this
            rates_map = await service.get_customer_rates_map(
                org_id=role.organization_id,
                catalog_ids=[row.id for row in rows],
            )
            return AgentCatalogAdminListResponse(
                items=[
                    AgentCatalogAdminRead.from_catalog(
                        row, customer_rates=rates_map.get(row.id)
                    )
                    for row in rows
                ],
                next_cursor=next_cursor,
            )
        return AgentCatalogListResponse.model_validate(
            {"items": rows, "next_cursor": next_cursor}
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.get(
    "/organization/agent-catalog/{catalog_id}",
    tags=["agent-catalog"],
    response_model=AgentCatalogAdminRead | AgentCatalogRead,
)
@require_scope("agent:read")
async def get_catalog_entry(
    catalog_id: UUID,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> AgentCatalogAdminRead | AgentCatalogRead:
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
    customer_rates = (
        (
            await service.get_customer_rates_map(
                org_id=role.organization_id, catalog_ids=[row.id]
            )
        ).get(row.id)
        if _can_manage_customer_rates(role)
        else None
    )
    return _catalog_read(row, role, customer_rates=customer_rates)


@router.post(
    "/organization/agent-catalog",
    tags=["agent-catalog"],
    response_model=AgentCatalogAdminRead | AgentCatalogRead,
    status_code=status.HTTP_201_CREATED,
)
@require_scope("agent:create")
async def create_catalog_entry(
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentCatalogCreate = Body(...),
) -> AgentCatalogAdminRead | AgentCatalogRead:
    """Create an org-scoped catalog entry and auto-enable it at the org level."""
    assert role.organization_id is not None  # OrgUserRole guarantees this
    catalog_service = AgentCatalogService(session=session)
    access_service = AgentModelAccessService(session=session, role=role)
    metadata = params.model_dump(
        exclude={"model_provider", "model_name", "customer_rates"}
    )
    try:
        row = await catalog_service.create_catalog_entry(
            org_id=role.organization_id,
            model_provider=params.model_provider,
            model_name=params.model_name,
            metadata=metadata,
            customer_rates=params.customer_rates,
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
    stored_rates = (
        (
            await catalog_service.get_customer_rates_map(
                org_id=role.organization_id, catalog_ids=[row.id]
            )
        ).get(row.id)
        if _can_manage_customer_rates(role)
        else None
    )
    return _catalog_read(row, role, customer_rates=stored_rates)


@router.patch(
    "/organization/agent-catalog/{catalog_id}",
    tags=["agent-catalog"],
    response_model=AgentCatalogAdminRead | AgentCatalogRead,
)
@require_scope("agent:update")
async def update_catalog_entry(
    catalog_id: UUID,
    role: OrgUserRole,
    session: AsyncDBSession,
    params: AgentCatalogUpdate = Body(...),
) -> AgentCatalogAdminRead | AgentCatalogRead:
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
    metadata = params.model_dump(
        exclude={"model_provider", "customer_rates"}, exclude_unset=True
    )
    # Omitted keeps the stored rates; an explicit null clears them.
    customer_rates_arg = (
        params.customer_rates
        if "customer_rates" in params.model_fields_set
        else UNCHANGED
    )
    try:
        updated = await service.update_catalog_entry(
            row,
            org_id=role.organization_id,
            expected_provider=params.model_provider,
            metadata=metadata,
            customer_rates=customer_rates_arg,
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
    stored_rates = (
        (
            await service.get_customer_rates_map(
                org_id=role.organization_id, catalog_ids=[updated.id]
            )
        ).get(updated.id)
        if _can_manage_customer_rates(role)
        else None
    )
    return _catalog_read(updated, role, customer_rates=stored_rates)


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
