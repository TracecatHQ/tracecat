"""REST routes for agent LLM budgets and usage reporting."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from uuid import UUID

from fastapi import APIRouter, Body, HTTPException, Query, status

from tracecat.agent.usage.budget_service import (
    BUDGET_ACTION_SCOPES,
    AgentBudgetService,
)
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
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import PageParams

router = APIRouter(generate_unique_id_function=route_name_unique_id)
workspace_router = APIRouter(generate_unique_id_function=route_name_unique_id)


def _reject_workspace_bound_service_account(role: OrgActorRole) -> None:
    if role.type == "service_account" and role.bound_workspace_id is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


def _require_matching_workspace(
    role: WorkspaceActorRouteRole, workspace_id: UUID
) -> None:
    if role.workspace_id != workspace_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this workspace",
        )


@asynccontextmanager
async def _budget_http_errors(
    session: AsyncDBSession, *, write: bool = False
) -> AsyncIterator[None]:
    """Translate validation/not-found errors to 400/404; auth errors use app-wide 403."""
    try:
        yield
        if write:
            await session.commit()
    except (ValueError, TracecatValidationError) as e:
        if write:
            await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatNotFoundError as e:
        if write:
            await session.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except Exception:
        if write:
            await session.rollback()
        raise


# ---------------------------------------------------------------------------
# Organization-level budgets and usage
# ---------------------------------------------------------------------------


@router.get(
    "/organization/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetListResponse,
)
@require_scope(BUDGET_ACTION_SCOPES["read"][0])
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
    async with _budget_http_errors(session):
        return await service.list_budgets(
            workspace_id=workspace_id,
            scope_type=scope_type,
            scope_id=scope_id,
            period=period,
            include_disabled=include_disabled,
            page=PageParams(cursor=cursor, limit=limit),
        )


@router.put(
    "/organization/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetMutationResponse,
)
@require_scope(BUDGET_ACTION_SCOPES["update"][0])
async def upsert_organization_agent_budget(
    role: OrgActorRole,
    session: AsyncDBSession,
    params: AgentBudgetUpsert = Body(...),
) -> AgentBudgetMutationResponse:
    """Create or update an agent LLM budget at any scope in the organization.

    Subagent spend counts against the root session and the root session's preset,
    not against a preset used only as a subagent.
    """
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    async with _budget_http_errors(session, write=True):
        return await service.upsert_budget(params)


@router.get(
    "/organization/agent-budgets/{budget_id}",
    tags=["agent-budgets"],
    response_model=AgentBudgetRead,
)
@require_scope(BUDGET_ACTION_SCOPES["read"][0])
async def get_organization_agent_budget(
    budget_id: UUID,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> AgentBudgetRead:
    """Get one agent LLM budget with its current-period spend."""
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    async with _budget_http_errors(session):
        return await service.get_budget(budget_id)


@router.delete(
    "/organization/agent-budgets/{budget_id}",
    tags=["agent-budgets"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope(BUDGET_ACTION_SCOPES["delete"][0])
async def delete_organization_agent_budget(
    budget_id: UUID,
    role: OrgActorRole,
    session: AsyncDBSession,
) -> None:
    """Delete an organization-level agent LLM budget."""
    _reject_workspace_bound_service_account(role)
    service = AgentBudgetService(session=session, role=role)
    async with _budget_http_errors(session, write=True):
        await service.delete_budget(budget_id)


@router.get(
    "/organization/agent-usage",
    tags=["agent-usage"],
    response_model=OrganizationAgentUsageRead,
)
@require_scope("org:settings:read")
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
@require_scope(*BUDGET_ACTION_SCOPES["read"], require_all=False)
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
    _require_matching_workspace(role, workspace_id)
    service = AgentBudgetService(session=session, role=role)
    async with _budget_http_errors(session):
        return await service.list_budgets(
            workspace_id=workspace_id,
            scope_type=scope_type,
            scope_id=scope_id,
            period=period,
            include_disabled=include_disabled,
            page=PageParams(cursor=cursor, limit=limit),
        )


@router.put(
    "/workspaces/{workspace_id}/agent-budgets",
    tags=["agent-budgets"],
    response_model=AgentBudgetMutationResponse,
)
@require_scope(*BUDGET_ACTION_SCOPES["update"], require_all=False)
async def upsert_workspace_agent_budget(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    params: AgentBudgetUpsert = Body(...),
) -> AgentBudgetMutationResponse:
    """Create or update a workspace-level preset or root-session LLM budget.

    Organization, credential, and workspace budgets are managed on organization
    endpoints; workspace-level rows cannot overwrite or disable org-level rows.
    Subagent spend counts against the root session and the root session's preset,
    not against a preset used only as a subagent.
    """
    _require_matching_workspace(role, workspace_id)
    service = AgentBudgetService(session=session, role=role)
    async with _budget_http_errors(session, write=True):
        return await service.upsert_budget(params, workspace_id=workspace_id)


@router.delete(
    "/workspaces/{workspace_id}/agent-budgets/{budget_id}",
    tags=["agent-budgets"],
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope(*BUDGET_ACTION_SCOPES["delete"], require_all=False)
async def delete_workspace_agent_budget(
    workspace_id: UUID,
    budget_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> None:
    """Delete a workspace-level preset or session LLM budget."""
    _require_matching_workspace(role, workspace_id)
    service = AgentBudgetService(session=session, role=role)
    async with _budget_http_errors(session, write=True):
        await service.delete_budget(budget_id, workspace_id=workspace_id)


@router.get(
    "/workspaces/{workspace_id}/agent-usage",
    tags=["agent-usage"],
    response_model=WorkspaceAgentUsageRead,
)
@require_scope("agent:read", "org:settings:read", require_all=False)
async def get_workspace_agent_usage(
    workspace_id: UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    period: AgentBudgetPeriod = Query(AgentBudgetPeriod.MONTHLY),
    month: date | None = Query(None),
) -> WorkspaceAgentUsageRead:
    """Get workspace LLM usage totals and breakdowns by key, preset, and model."""
    _require_matching_workspace(role, workspace_id)
    service = AgentUsageReportingService(session=session, role=role)
    async with _budget_http_errors(session):
        return await service.get_workspace_usage(
            workspace_id, period=period, month=month
        )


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
    async with _budget_http_errors(session):
        return await service.get_session_usage(role.workspace_id, session_id)
