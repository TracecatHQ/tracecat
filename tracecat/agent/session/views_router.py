"""Public API for the built-in agent session views, available on every tier."""

from fastapi import APIRouter, HTTPException, status

from tracecat.agent.session.builtin_views import BuiltinAgentSessionViewsService
from tracecat.agent.session.view_schemas import AgentSessionViewRead
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import require_scope
from tracecat.db.dependencies import AsyncDBSession
from tracecat.exceptions import TracecatAuthorizationError, TracecatNotFoundError
from tracecat.views.schemas import ViewPinUpdate

router = APIRouter(prefix="/agent/session-views", tags=["agent-session-views"])


@router.get("/builtins")
@require_scope("agent:read")
async def list_builtin_agent_session_views(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession
) -> list[AgentSessionViewRead]:
    """List the session views every workspace has, such as Approval required."""
    return await BuiltinAgentSessionViewsService(session, role).list_builtins()


@router.put("/builtins/{view_id}/pin")
@require_scope("agent:read")
async def pin_builtin_agent_session_view(
    *,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    view_id: str,
    params: ViewPinUpdate,
) -> AgentSessionViewRead:
    """Show a built-in session view in your sidebar."""
    try:
        return await BuiltinAgentSessionViewsService(session, role).pin(
            view_id, position=params.position
        )
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TracecatAuthorizationError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.delete("/builtins/{view_id}/pin", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:read")
async def unpin_builtin_agent_session_view(
    *, role: WorkspaceActorRouteRole, session: AsyncDBSession, view_id: str
) -> None:
    """Remove a built-in session view from your sidebar."""
    try:
        await BuiltinAgentSessionViewsService(session, role).unpin(view_id)
    except TracecatNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except TracecatAuthorizationError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
