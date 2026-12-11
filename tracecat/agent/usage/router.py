"""REST routes for agent LLM budgets and usage reporting."""

from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Body, HTTPException, Query, status

from tracecat.agent.usage.budget_service import AgentBudgetService
from tracecat.agent.usage.enums import AgentBudgetPeriod, AgentBudgetScope
from tracecat.agent.usage.reporting import AgentUsageReportingService
from tracecat.agent.usage.schemas import (
    AgentBudgetListResponse,
    AgentBudgetMutationResponse,
    AgentBudgetRead,
    AgentBudgetUpsert,
    OrganizationAgentUsageRead,
    SessionAgentUsageRead,
    WorkspaceAgentUsageRead,
)
from tracecat.api.common import route_name_unique_id
from tracecat.auth.dependencies import OrgActorRole, WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import CursorPaginationParams

router = APIRouter(generate_unique_id_function=route_name_unique_id)
workspace_router = APIRouter(generate_unique_id_function=route_name_unique_id)


def _reject_workspace_bound_service_account(role: OrgActorRole) -> None:
    if role.type == "service_account" and role.bound_workspace_id is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


# ---------------------------------------------------------------------------
# Organization-level budgets and usage
# ---------------------------------------------------------------------------


@router.get(
    "/organization/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetListResponse,
)
@require_scope("org:settings:read")
async def list_organization_agent_budgets(
    role: OrgActorRole,
    session: AsyncDBSession,
    scope_type: AgentBudgetScope | None = Query(None),
    scope_id: UUID | None = Query(None),
    workspace_id: UUID | None = Query(None),
    period: AgentBudgetPeriod | None = Query(None),
    include_disabled: bool = Query(False),
    cursor: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
) -> AgentBudgetListResponse:
    """List organization agent LLM budgets with current-period spend."""
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    try:
        items, next_cursor = await service.list_budgets(
            workspace_id=workspace_id,
            scope_type=scope_type,
            scope_id=scope_id,
            period=period,
            include_disabled=include_disabled,
            cursor_params=CursorPaginationParams(cursor=cursor, limit=limit),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return AgentBudgetListResponse(items=items, next_cursor=next_cursor)


@router.put(
    "/organization/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetMutationResponse,
)
@require_scope("org:settings:update")
async def upsert_organization_agent_budget(
    role: OrgActorRole,
    session: AsyncDBSession,
    params: AgentBudgetUpsert = Body(...),
) -> AgentBudgetMutationResponse:
    """Create or update an agent LLM budget at any scope in the organization."""
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    try:
        result = await service.upsert_budget(params)
        await session.commit()
    except TracecatValidationError as e:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatAuthorizationError as e:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except TracecatNotFoundError as e:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return result


@router.get(
    "/organization/agent-budgets/{budget_id}",
    tags=["agent-budgets"],
    response_model=AgentBudgetRead,
)
@require_scope("org:settings:read")
async def get_organization_agent_budget(
    budget_id: UUID,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> AgentBudgetRead:
    """Get one agent LLM budget with its current-period spend."""
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    try:
        return await service.get_budget(budget_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.delete(
    "/organization/agent-budgets/{budget_id}",
    tags=["agent-budgets"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("org:settings:delete")
async def delete_organization_agent_budget(
    budget_id: UUID,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> None:
    """Delete an agent LLM budget."""
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    try:
        await service.delete_budget(budget_id)
        await session.commit()
    except TracecatNotFoundError as e:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get(
    "/organization/agent-usage",
    tags=["agent-usage"],
    response_model=OrganizationAgentUsageRead,
)
@require_scope("org:read")
async def get_organization_agent_usage(
    role: OrgActorRole,
    session: AsyncDBSession,
    period: AgentBudgetPeriod = Query(AgentBudgetPeriod.MONTHLY),
    month: date | None = Query(None),
) -> OrganizationAgentUsageRead:
    """Get organization LLM usage totals and breakdowns by workspace, key, preset, and model."""
    _reject_workspace_bound_service_account(role)
    service = AgentUsageReportingService(session=session, role=role)
    return await service.get_organization_usage(period=period, month=month)


# ---------------------------------------------------------------------------
# Workspace-level budgets, usage, and session rollups
# ---------------------------------------------------------------------------


@router.get(
    "/workspaces/{workspace_id}/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetListResponse,
)
@require_scope("agent:read")
async def list_workspace_agent_budgets(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    scope_type: AgentBudgetScope | None = Query(None),
    scope_id: UUID | None = Query(None),
    period: AgentBudgetPeriod | None = Query(None),
    include_disabled: bool = Query(False),
    cursor: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
) -> AgentBudgetListResponse:
    """List workspace, preset, and session budgets in this workspace."""
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )
    service = AgentBudgetService(session=session, role=role)
    try:
        items, next_cursor = await service.list_budgets(
            workspace_id=workspace_id,
            scope_type=scope_type,
            scope_id=scope_id,
            period=period,
            include_disabled=include_disabled,
            cursor_params=CursorPaginationParams(cursor=cursor, limit=limit),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    return AgentBudgetListResponse(items=items, next_cursor=next_cursor)


@router.put(
    "/workspaces/{workspace_id}/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetMutationResponse,
)
@require_scope("agent:update")
async def upsert_workspace_agent_budget(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: AgentBudgetUpsert = Body(...),
) -> AgentBudgetMutationResponse:
    """Create or update a workspace, preset, or session LLM budget."""
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )
    service = AgentBudgetService(session=session, role=role)
    try:
        result = await service.upsert_budget(params, workspace_id=workspace_id)
        await session.commit()
    except TracecatValidationError as e:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatAuthorizationError as e:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e)) from e
    except TracecatNotFoundError as e:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    return result


@router.delete(
    "/workspaces/{workspace_id}/agent-budgets/{budget_id}",
    tags=["agent-budgets"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("agent:delete")
async def delete_workspace_agent_budget(
    workspace_id: UUID,
    budget_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> None:
    """Delete a workspace, preset, or session LLM budget."""
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )
    service = AgentBudgetService(session=session, role=role)
    try:
        await service.delete_budget(budget_id, workspace_id=workspace_id)
        await session.commit()
    except TracecatNotFoundError as e:
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get(
    "/workspaces/{workspace_id}/agent-usage",
    tags=["agent-usage"],
    response_model=WorkspaceAgentUsageRead,
)
@require_scope("agent:read")
async def get_workspace_agent_usage(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    period: AgentBudgetPeriod = Query(AgentBudgetPeriod.MONTHLY),
    month: date | None = Query(None),
) -> WorkspaceAgentUsageRead:
    """Get workspace LLM usage totals and breakdowns by key, preset, and model."""
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )
    service = AgentUsageReportingService(session=session, role=role)
    try:
        return await service.get_workspace_usage(
            workspace_id, period=period, month=month
        )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@workspace_router.get(
    "/agent/sessions/{session_id}/usage",
    tags=["agent-usage"],
    response_model=SessionAgentUsageRead,
)
@require_scope("agent:read")
async def get_session_agent_usage(
    session_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> SessionAgentUsageRead:
    """Get an agent session's cumulative LLM usage including its subagents."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No workspace context"
        )
    service = AgentUsageReportingService(session=session, role=role)
    try:
        return await service.get_session_usage(role.workspace_id, session_id)
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
