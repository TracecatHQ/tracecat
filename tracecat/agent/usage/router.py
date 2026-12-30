"""REST routes for agent LLM usage reporting."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from tracecat.agent.usage.enums import AgentUsagePeriod
from tracecat.agent.usage.reporting import AgentUsageReportingService
from tracecat.agent.usage.schemas import (
    OrganizationAgentUsageRead,
    SessionAgentUsageRead,
    WorkspaceAgentUsageRead,
)
from tracecat.api.common import route_name_unique_id
from tracecat.auth.dependencies import OrgActorRole, WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError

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


@contextmanager
def _usage_http_errors() -> Iterator[None]:
    """Translate an out-of-range month to 400 and a missing resource to 404."""
    try:
        yield
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e


@router.get(
    "/organization/agent-usage",
    tags=["agent-usage"],
    response_model=OrganizationAgentUsageRead,
)
@require_scope("org:settings:read")
async def get_organization_agent_usage(
    role: OrgActorRole,
    session: AsyncDBSession,
    period: AgentUsagePeriod = Query(AgentUsagePeriod.MONTHLY),
    month: date | None = Query(None),
) -> OrganizationAgentUsageRead:
    """Get organization LLM usage totals and breakdowns by workspace, key, preset, and model."""
    _reject_workspace_bound_service_account(role)
    service = AgentUsageReportingService(session=session, role=role)
    with _usage_http_errors():
        return await service.get_organization_usage(period=period, month=month)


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
    period: AgentUsagePeriod = Query(AgentUsagePeriod.MONTHLY),
    month: date | None = Query(None),
) -> WorkspaceAgentUsageRead:
    """Get workspace LLM usage totals and breakdowns by key, preset, and model."""
    _require_matching_workspace(role, workspace_id)
    service = AgentUsageReportingService(session=session, role=role)
    with _usage_http_errors():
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
    with _usage_http_errors():
        return await service.get_session_usage(role.workspace_id, session_id)
