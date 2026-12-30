"""Agent Session API router for unified session management.

This router consolidates chat and session endpoints into a unified /agent/sessions API.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response, StreamingResponse
from redis.exceptions import RedisError
from temporalio.service import RPCError
from tenacity import RetryError
from tracecat_ee.workspace_chat.policy import (
    is_workspace_chat_entitled,
    require_workspace_chat_entitlement_for_entity,
)

from tracecat import config
from tracecat.agent.adapter import vercel
from tracecat.agent.approvals.policy import ApproverNotAllowedError
from tracecat.agent.approvals.schemas import APPROVER_NOT_ALLOWED_RESPONSES
from tracecat.agent.backends.access import can_use_backend
from tracecat.agent.backends.registry import (
    get_agent_backends,
)
from tracecat.agent.backends.types import (
    AgentControlRejected,
    AgentControlUncertain,
    SessionDispatchUncertain,
)
from tracecat.agent.channel_notifier import list_channel_destinations
from tracecat.agent.control.schemas import AgentControlReceipt, AgentControlRequest
from tracecat.agent.service import AgentManagementService
from tracecat.agent.session.channel_sync import (
    ChannelThreadUnavailable,
    get_channel_sync,
    get_channel_sync_enabled,
    set_channel_sync,
    with_channel_thread,
)
from tracecat.agent.session.retitle_workflow import (
    RetitleBrokenSessionsProgress,
    get_retitle_job_status,
    start_retitle_job,
)
from tracecat.agent.session.schemas import (
    AgentBackendRead,
    AgentSessionArtifactsRead,
    AgentSessionCancelRequest,
    AgentSessionCancelResponse,
    AgentSessionChannelDestinationsRead,
    AgentSessionChannelSyncRead,
    AgentSessionChannelSyncUpdate,
    AgentSessionCreate,
    AgentSessionForkRequest,
    AgentSessionPendingRead,
    AgentSessionRead,
    AgentSessionReadVercel,
    AgentSessionReadWithMessages,
    AgentSessionUpdate,
    RetitleJobRead,
)
from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.search_schemas import (
    AgentSessionPendingCount,
    AgentSessionSearchItem,
)
from tracecat.agent.session.service import (
    AgentSessionService,
    ImportedSessionReadOnlyError,
    SessionAwaitingApprovalsError,
    SubagentSessionReadOnlyError,
)
from tracecat.agent.session.types import (
    AgentSessionEntity,
    AgentSessionStatusGroup,
    TurnLifecycle,
    is_session_owner,
)
from tracecat.agent.session.views import build_session_read
from tracecat.agent.stream.artifacts import artifact_stream_event
from tracecat.agent.stream.connector import AgentStream
from tracecat.agent.stream.events import StreamFormat
from tracecat.agent.stream.feed import SessionFeed
from tracecat.artifacts.bindings import ArtifactSideEffect
from tracecat.artifacts.schemas import ArtifactType
from tracecat.auth.dependencies import WorkspaceActorRouteRole
from tracecat.authz.controls import check_scopes, require_scope
from tracecat.chat.schemas import (
    ChatRead,
    ChatReadMinimal,
    ChatReadVercel,
    ChatRequest,
    ContinueRunRequest,
)
from tracecat.db.dependencies import AsyncDBSession, ReleaseRequestSession
from tracecat.db.models import AgentSession
from tracecat.exceptions import (
    AgentProviderCredentialsNotFoundError,
    EntitlementRequired,
    PresetDefaultModelUnavailableError,
    ScopeDeniedError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.logger import logger
from tracecat.observability.otel import set_current_span_attributes
from tracecat.pagination import CursorPaginatedResponse

router = APIRouter(prefix="/agent/sessions", tags=["agent-sessions"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Transfer-Encoding": "chunked",
    "Connection": "keep-alive",
    "Keep-Alive": "timeout=120",
    "Pragma": "no-cache",
    "X-Accel-Buffering": "no",
}
VERCEL_SSE_HEADERS = {
    **SSE_HEADERS,
    "x-vercel-ai-ui-message-stream": "v1",
}


def _sse_headers(format: StreamFormat) -> dict[str, str]:
    """Return SSE headers for the requested stream format."""
    if format == "vercel":
        return dict(VERCEL_SSE_HEADERS)
    return dict(SSE_HEADERS)


def _bubble_id(session_id: uuid.UUID, curr_run_id: uuid.UUID | None) -> str | None:
    """Stable assistant-bubble id for a turn, if the turn is known.

    ``session_id:curr_run_id`` is stable for the whole run, so the AI SDK upserts
    the live assistant in place across reconnects instead of spawning a duplicate
    bubble.
    """
    return f"{session_id}:{curr_run_id}" if curr_run_id else None


def _require_session_access(
    allowed: bool, message: str = "Teammate sessions are read-only."
) -> None:
    """Reject an action the actor may not take on this session."""
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "session_read_only", "message": message},
        )


def _require_session_owner(
    role: WorkspaceActorRouteRole,
    agent_session: AgentSession,
) -> None:
    """Reject managing sessions owned by another workspace actor."""
    _require_session_access(
        is_session_owner(role, agent_session.created_by),
        "Only the session's creator can change it.",
    )


def _require_builder_edit_access(
    role: WorkspaceActorRouteRole, entity_type: AgentSessionEntity | str
) -> None:
    """A preset builder chat edits its preset, so creating or running one needs
    ``agent:update`` as well as ``agent:execute``."""
    if entity_type == AgentSessionEntity.AGENT_PRESET_BUILDER:
        check_scopes(role, "agent:update")


async def _require_workspace_chat_entitlement_for_session_tree(
    *,
    svc: AgentSessionService,
    session: AsyncDBSession,
    role: WorkspaceActorRouteRole,
    agent_session: Any,
) -> None:
    """Require Workspace Chat access for all related session sources."""
    seen: set[uuid.UUID] = set()
    pending = [agent_session]
    workspace_chat_verified = False
    while pending:
        current = pending.pop()
        if current.id in seen:
            continue
        seen.add(current.id)
        entity_type = AgentSessionEntity(current.entity_type)
        if not (
            workspace_chat_verified and entity_type == AgentSessionEntity.WORKSPACE_CHAT
        ):
            await require_workspace_chat_entitlement_for_entity(
                session=session,
                role=role,
                entity_type=entity_type,
            )
            if entity_type == AgentSessionEntity.WORKSPACE_CHAT:
                workspace_chat_verified = True
        for related_id in (
            current.spawned_by_session_id,
            current.forked_from_session_id,
        ):
            if related_id is not None:
                related = await svc.get_session(related_id)
                if related is None:
                    raise TracecatNotFoundError(
                        "Related session not found in workspace"
                    )
                pending.append(related)
    if workspace_chat_verified and isinstance(svc, AgentSessionService):
        svc.mark_workspace_chat_entitled()


async def _build_session_read_with_entitlement(
    *,
    svc: AgentSessionService,
    session: AsyncDBSession,
    role: WorkspaceActorRouteRole,
    agent_session: AgentSession,
) -> AgentSessionRead:
    """Keep existing history readable when execution is no longer entitled."""
    readonly = False
    if not await is_workspace_chat_entitled(session, role):
        readonly_ids = await svc.get_workspace_chat_session_ids([agent_session.id])
        readonly = agent_session.id in readonly_ids
    return build_session_read(
        agent_session,
        role,
        readonly=readonly,
        access=await svc.session_access(agent_session),
    )


async def _can_use_backend(
    *, session: AsyncDBSession, role: WorkspaceActorRouteRole, backend_id: str
) -> bool:
    if role.organization_id is None:
        return False
    # Lists backends for any surface; workflow actions are gated per session.
    return await can_use_backend(
        session, role.organization_id, backend_id, entity_type=None
    )


@router.get("/backends")
@require_scope("agent:read")
async def list_agent_backends(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> list[AgentBackendRead]:
    """List enabled installed backends this organization may start sessions on."""
    return [
        AgentBackendRead(id=key, name=backend.name)
        for key, backend in get_agent_backends().items()
        if backend.is_enabled()
        and await _can_use_backend(session=session, role=role, backend_id=key)
    ]


def _to_retitle_job_read(
    progress: RetitleBrokenSessionsProgress,
) -> RetitleJobRead:
    return RetitleJobRead(
        id=progress.id,
        status=progress.status,
        total=progress.total,
        processed=progress.processed,
        renamed=progress.renamed,
        skipped=progress.skipped,
        failed=progress.failed,
    )


@router.get("/retitle-jobs/current")
@require_scope("workspace:update", "agent:read")
async def get_current_retitle_job(
    role: WorkspaceActorRouteRole,
) -> RetitleJobRead:
    """Return the active or most recent chat retitle job for the workspace."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workspace context is required.",
        )
    try:
        progress = await get_retitle_job_status(role.workspace_id)
    except RPCError as exc:
        logger.warning(
            "Failed to query current retitle job status",
            workspace_id=str(role.workspace_id),
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background job service is temporarily unavailable.",
        ) from exc
    if progress is None:
        return RetitleJobRead(status="idle")
    return _to_retitle_job_read(progress)


@router.get(
    "/retitle-jobs/{job_id}",
    responses={
        404: {"description": "Retitle job not found in this workspace"},
        503: {"description": "Background job service is temporarily unavailable"},
    },
)
@require_scope("workspace:update", "agent:read")
async def get_retitle_job(
    job_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
) -> RetitleJobRead:
    """Return status and progress for a specific chat retitle job."""
    if role.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Workspace context is required.",
        )
    try:
        progress = await get_retitle_job_status(role.workspace_id, job_id=str(job_id))
    except RPCError as exc:
        logger.warning(
            "Failed to query retitle job status",
            workspace_id=str(role.workspace_id),
            job_id=str(job_id),
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background job service is temporarily unavailable.",
        ) from exc
    if progress is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Retitle job not found.",
        )
    return _to_retitle_job_read(progress)


@router.post(
    "/retitle-jobs",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        400: {"description": "No default model configured for this organization"},
        503: {"description": "Background job service is temporarily unavailable"},
    },
)
@require_scope("workspace:update", "agent:execute")
async def create_retitle_job(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    response: Response,
) -> RetitleJobRead:
    """Create (or attach to) a workspace background job that renames broken chat titles."""
    model_selection = await AgentManagementService(
        session, role
    ).get_default_model_selection()
    if model_selection is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Configure a default model before regenerating chat titles.",
        )

    try:
        progress = await start_retitle_job(role)
    except RPCError as exc:
        logger.warning(
            "Failed to create retitle job",
            workspace_id=str(role.workspace_id),
            error=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background job service is temporarily unavailable.",
        ) from exc
    if progress.id is not None:
        response.headers["Location"] = f"retitle-jobs/{progress.id}"
    return _to_retitle_job_read(progress)


@router.post(
    "",
    responses={
        403: {
            "description": "Workspace Chat or agent backend entitlement, or parent session write access required"
        },
        404: {"description": "Parent session not found in this workspace"},
    },
)
@require_scope("agent:execute")
async def create_session(
    request: AgentSessionCreate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionRead:
    """Create a new agent session associated with an entity."""
    _require_builder_edit_access(role, request.entity_type)
    await require_workspace_chat_entitlement_for_entity(
        session=session,
        role=role,
        entity_type=request.entity_type,
    )
    svc = AgentSessionService(session, role)
    try:
        if request.spawned_by_session_id is not None:
            parent = await svc.get_session(request.spawned_by_session_id)
            if parent is None:
                raise TracecatNotFoundError("Parent session not found in workspace")
            _require_session_owner(role, parent)
            await _require_workspace_chat_entitlement_for_session_tree(
                svc=svc, session=session, role=role, agent_session=parent
            )
        agent_session = await svc.create_session(request)
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except TracecatNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    return build_session_read(
        agent_session, role, access=await svc.session_access(agent_session)
    )


async def _resolve_fork_source(
    forked_from_session_id: uuid.UUID | None = Query(
        None, description="Filter by history source session ID"
    ),
    parent_session_id: uuid.UUID | None = Query(
        None, description="Legacy alias for forked_from_session_id", deprecated=True
    ),
) -> uuid.UUID | None:
    """Resolve the history source filter across old and new API clients."""
    if (
        forked_from_session_id is not None
        and parent_session_id is not None
        and forked_from_session_id != parent_session_id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="parent_session_id and forked_from_session_id must match",
        )
    return forked_from_session_id or parent_session_id


@router.get(
    "",
    responses={
        400: {
            "description": "Conflicting parent_session_id and forked_from_session_id filters"
        }
    },
)
@require_scope("agent:read")
async def list_sessions(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    forked_from_session_id: Annotated[uuid.UUID | None, Depends(_resolve_fork_source)],
    entity_type: AgentSessionEntity | None = Query(
        None, description="Filter by entity type"
    ),
    entity_id: uuid.UUID | None = Query(None, description="Filter by entity ID"),
    created_by: uuid.UUID | None = Query(
        None,
        description="Filter by session creator. Omit to list the entire workspace.",
    ),
    exclude_entity_types: list[AgentSessionEntity] | None = Query(
        None, description="Entity types to exclude from results"
    ),
    spawned_by_session_id: uuid.UUID | None = Query(
        None, description="Filter by spawning parent session ID"
    ),
    include_children: bool = Query(
        False, description="Include spawned children without a parent filter"
    ),
    participating: bool = Query(
        False,
        description=(
            "Only your chats: copilot sessions you created, and copilot or "
            "channel sessions you sent a message in."
        ),
    ),
    limit: int = Query(
        config.TRACECAT__LIMIT_AGENT_SESSIONS_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
        description="Maximum number of sessions to return",
    ),
) -> list[AgentSessionRead | ChatReadMinimal]:
    """List agent sessions for the current workspace with optional filtering.

    Returns root sessions by default, including standalone history forks and
    legacy chats. Filter by spawned_by_session_id to find spawned children.
    Legacy chats have is_readonly=True.
    """
    svc = AgentSessionService(session, role)
    return await svc.list_sessions(
        created_by=created_by,
        entity_type=entity_type,
        entity_id=entity_id,
        exclude_entity_types=exclude_entity_types,
        spawned_by_session_id=spawned_by_session_id,
        forked_from_session_id=forked_from_session_id,
        include_children=include_children,
        participating=participating,
        limit=limit,
    )


@router.get("/pending-count")
@require_scope("agent:read")
async def get_pending_session_count(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionPendingCount:
    """Get the number of sessions waiting on an approval."""
    svc = AgentSessionSearchService(session, role)
    return AgentSessionPendingCount(count=await svc.count_pending_items())


@router.get("/search")
@require_scope("agent:read")
async def search_sessions(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    limit: int = Query(
        default=config.TRACECAT__LIMIT_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_CURSOR_MAX,
    ),
    cursor: str | None = Query(default=None),
    reverse: bool = Query(default=False),
    order_by: Literal["created_at", "updated_at"] | None = Query(
        default=None,
        description="Column to order by. Defaults to created_at.",
    ),
    sort: Literal["asc", "desc"] | None = Query(
        default=None, description="Sort direction. Defaults to desc."
    ),
    search: str | None = Query(
        default=None,
        max_length=200,
        description="Case-insensitive search on session title",
    ),
    case_id: uuid.UUID | None = Query(
        default=None,
        description="Only root sessions associated with this case",
    ),
    statuses: set[AgentSessionStatusGroup] | None = Query(
        default=None,
        alias="status",
        description="Only sessions in one of these statuses",
    ),
    entity_type: AgentSessionEntity | None = Query(
        default=None,
        description="Only sessions of this entity type",
    ),
    created_by: uuid.UUID | None = Query(
        default=None,
        description="Only sessions created by this user",
    ),
    participating: bool = Query(
        default=False,
        description=(
            "Only your chats: copilot sessions you created, and copilot or "
            "channel sessions you sent a message in."
        ),
    ),
    agent_preset_id: uuid.UUID | None = Query(
        default=None,
        description="Only sessions that run this agent preset",
    ),
    created_after: datetime | None = Query(
        default=None,
        description="Only sessions created at or after this time (ISO 8601)",
    ),
    updated_after: datetime | None = Query(
        default=None,
        description="Only sessions updated at or after this time (ISO 8601)",
    ),
    created_before: datetime | None = Query(
        default=None,
        description="Only sessions created at or before this time (ISO 8601)",
    ),
    updated_before: datetime | None = Query(
        default=None,
        description="Only sessions updated at or before this time (ISO 8601)",
    ),
) -> CursorPaginatedResponse[AgentSessionSearchItem]:
    """Search the sessions shown on the Sessions page, with cursor pagination."""
    svc = AgentSessionSearchService(session, role)
    try:
        return await svc.list_items(
            limit=limit,
            cursor=cursor,
            reverse=reverse,
            order_by=order_by,
            sort=sort,
            search=(search.strip() or None) if search else None,
            case_id=case_id,
            statuses=statuses,
            entity_type=entity_type,
            created_by=created_by,
            participating=participating,
            agent_preset_id=agent_preset_id,
            created_after=created_after,
            updated_after=updated_after,
            created_before=created_before,
            updated_before=updated_before,
        )
    except ValueError as e:
        logger.warning("Invalid session search request", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.get("/{session_id}")
@require_scope("agent:read")
async def get_session(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionReadWithMessages | ChatRead:
    """Get an agent session or legacy chat with its message history.

    Legacy chats have is_readonly=True.
    """
    svc = AgentSessionService(session, role)

    # Try AgentSession first
    agent_session = await svc.get_session(session_id)
    if agent_session:
        session_read = await _build_session_read_with_entitlement(
            svc=svc,
            session=session,
            role=role,
            agent_session=agent_session,
        )
        messages = await svc.list_messages(session_id, with_authors=True)
        logger.info("Session read", session_id=agent_session.id, messages=len(messages))
        return AgentSessionReadWithMessages(
            **session_read.model_dump(),
            messages=messages,
        )

    # Try legacy Chat (user_id remains for legacy Chat model)
    legacy_chat = await svc.get_legacy_chat(session_id)
    if legacy_chat:
        messages = await svc.list_messages(session_id)
        logger.info(
            "Legacy chat read", session_id=legacy_chat.id, messages=len(messages)
        )
        return ChatRead(
            id=legacy_chat.id,
            title=legacy_chat.title,
            user_id=legacy_chat.user_id,
            entity_type=AgentSessionEntity(legacy_chat.entity_type),
            entity_id=legacy_chat.entity_id,
            tools=legacy_chat.tools or [],
            agent_preset_id=legacy_chat.agent_preset_id,
            agent_preset_version_id=None,
            created_at=legacy_chat.created_at,
            updated_at=legacy_chat.updated_at,
            last_stream_id=legacy_chat.last_stream_id,
            messages=messages,
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Session not found",
    )


@router.get("/{session_id}/vercel")
@require_scope("agent:read")
async def get_session_vercel(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionReadVercel | ChatReadVercel:
    """Get an agent session or legacy chat with message history in Vercel format.

    Legacy chats have is_readonly=True.
    """
    svc = AgentSessionService(session, role)

    # Try AgentSession first
    agent_session = await svc.get_session(session_id)
    if agent_session:
        session_read = await _build_session_read_with_entitlement(
            svc=svc,
            session=session,
            role=role,
            agent_session=agent_session,
        )
        messages = await svc.list_messages(session_id, with_authors=True)
        ui_messages = vercel.convert_chat_messages_to_ui(messages)
        return AgentSessionReadVercel(
            **session_read.model_dump(),
            messages=ui_messages,
        )

    # Try legacy Chat (user_id remains for legacy Chat model)
    legacy_chat = await svc.get_legacy_chat(session_id)
    if legacy_chat:
        messages = await svc.list_messages(session_id)
        ui_messages = vercel.convert_chat_messages_to_ui(messages)
        return ChatReadVercel(
            id=legacy_chat.id,
            title=legacy_chat.title,
            user_id=legacy_chat.user_id,
            entity_type=AgentSessionEntity(legacy_chat.entity_type),
            entity_id=legacy_chat.entity_id,
            tools=legacy_chat.tools or [],
            agent_preset_id=legacy_chat.agent_preset_id,
            agent_preset_version_id=None,
            created_at=legacy_chat.created_at,
            updated_at=legacy_chat.updated_at,
            last_stream_id=legacy_chat.last_stream_id,
            messages=ui_messages,
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Session not found",
    )


@router.patch("/{session_id}")
@require_scope("agent:execute")
async def update_session(
    session_id: uuid.UUID,
    params: AgentSessionUpdate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionRead:
    """Update session properties."""
    svc = AgentSessionService(session, role)

    # Check if this is a legacy chat (read-only)
    if await svc.is_legacy_session(session_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Legacy chat sessions are read-only and cannot be modified",
        )

    agent_session = await svc.get_session(session_id)
    if not agent_session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )

    _require_session_owner(role, agent_session)
    _require_builder_edit_access(role, agent_session.entity_type)

    await _require_workspace_chat_entitlement_for_session_tree(
        session=session,
        role=role,
        svc=svc,
        agent_session=agent_session,
    )

    try:
        updated = await svc.update_session(agent_session, params=params)
    except TracecatValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return build_session_read(updated, role, access=await svc.session_access(updated))


@router.delete("/{session_id}/artifacts/{artifact_type}/{artifact_id}")
@require_scope("agent:execute")
async def remove_session_artifact(
    session_id: uuid.UUID,
    artifact_type: ArtifactType,
    artifact_id: str,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionArtifactsRead:
    """Remove one artifact from a session's persisted artifact projection."""
    svc = AgentSessionService(session, role)

    if await svc.is_legacy_session(session_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Legacy chat sessions do not support artifacts",
        )

    try:
        agent_session = await svc.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session {session_id} not found")
        _require_session_owner(role, agent_session)
        await _require_workspace_chat_entitlement_for_session_tree(
            session=session,
            role=role,
            svc=svc,
            agent_session=agent_session,
        )
        artifacts = await svc.remove_artifact(
            session_id,
            artifact_type=artifact_type,
            artifact_id=artifact_id,
        )
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e

    return AgentSessionArtifactsRead(artifacts=artifacts)


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_scope("agent:execute")
async def delete_session(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> None:
    """Delete an agent session."""
    svc = AgentSessionService(session, role)

    # Check if this is a legacy chat (read-only)
    if await svc.is_legacy_session(session_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Legacy chat sessions are read-only and cannot be deleted",
        )

    agent_session = await svc.get_session(session_id)
    if not agent_session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )

    _require_session_owner(role, agent_session)

    await _require_workspace_chat_entitlement_for_session_tree(
        session=session,
        role=role,
        svc=svc,
        agent_session=agent_session,
    )

    await svc.delete_session(agent_session)


@router.post(
    "/{session_id}/messages",
    dependencies=[ReleaseRequestSession],
    responses=APPROVER_NOT_ALLOWED_RESPONSES,
)
@require_scope("agent:execute")
async def send_message(
    session_id: uuid.UUID,
    request: ChatRequest,
    role: WorkspaceActorRouteRole,
    http_request: Request,
    session: AsyncDBSession,
) -> StreamingResponse:
    """Send a message to the agent session with streaming response.

    This endpoint combines message sending with streaming response,
    compatible with Vercel's AI SDK useChat hook. It:
    1. Accepts Vercel UI message format or continuation requests
    2. Starts the agent execution
    3. Streams the response back in Vercel's data protocol format
    """
    try:
        workspace_id = role.workspace_id
        if workspace_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Workspace access required",
            )
        set_current_span_attributes(
            {
                "tracecat.organization.id": role.organization_id,
                "tracecat.workspace.id": workspace_id,
                "tracecat.agent.session.id": session_id,
            }
        )

        message_id: str | None = None
        # Reuse the request session that auth already opened and scoped with
        # RLS; ReleaseRequestSession returns it to the pool before SSE starts.
        async with AgentSessionService.with_session(role=role, session=session) as svc:
            try:
                agent_session = await svc.validate_turn_request(
                    session_id=session_id,
                    request=request,
                )
            except TracecatNotFoundError:
                # Only probe legacy chats when no agent_session row matched.
                if await svc.is_legacy_session(session_id):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Legacy chat sessions are read-only and cannot receive new messages",
                    ) from None
                raise
            access = await svc.session_access(agent_session)
            _require_session_access(
                access.decide if isinstance(request, ContinueRunRequest) else access.act
            )
            _require_builder_edit_access(role, agent_session.entity_type)
            await _require_workspace_chat_entitlement_for_session_tree(
                svc=svc,
                session=svc.session,
                role=role,
                agent_session=agent_session,
            )

            is_first_prompt: bool | None = None
            if isinstance(request, ContinueRunRequest):
                turn_response = await svc.run_turn(
                    session_id=session_id,
                    request=request,
                    active_stream_id=None,
                    validated_session=agent_session,
                )
                rotated_stream_id = (
                    turn_response.active_stream_id
                    if turn_response is not None
                    else None
                )

                run_id = (
                    turn_response.curr_run_id
                    if turn_response is not None
                    else agent_session.curr_run_id
                )
                set_current_span_attributes({"tracecat.agent.run.id": run_id})
                message_id = _bubble_id(session_id, run_id)

                if rotated_stream_id is None:
                    logger.info(
                        "No-op continuation; returning finished stream",
                        session_id=session_id,
                    )
                    return StreamingResponse(
                        AgentStream.finished_sse(
                            format="vercel", message_id=message_id
                        ),
                        media_type="text/event-stream",
                        headers=_sse_headers("vercel"),
                    )

                stream = await AgentStream.new(
                    session_id=session_id,
                    workspace_id=workspace_id,
                    stream_id=rotated_stream_id,
                )
            else:
                stream_id = uuid.uuid4()
                stream = await AgentStream.new(
                    session_id=session_id,
                    workspace_id=workspace_id,
                    stream_id=stream_id,
                )
                is_first_prompt = await svc.is_first_prompt_for_session(session_id)
                if is_first_prompt and (
                    artifact := await svc.build_initial_artifact(agent_session)
                ):
                    await svc.apply_artifact_side_effects(
                        session_id,
                        [ArtifactSideEffect(op="upsert", artifact=artifact)],
                    )
                    await stream.append(artifact_stream_event("upsert", artifact))

                try:
                    turn_response = await svc.run_turn(
                        session_id=session_id,
                        request=request,
                        active_stream_id=stream_id,
                        is_first_prompt=is_first_prompt,
                        validated_session=agent_session,
                    )
                except SessionDispatchUncertain:
                    # The workflow may already be producing a reply. Preserve
                    # both its reservation and stream so reconnect can resume it.
                    raise
                except Exception as turn_exc:
                    logger.warning(
                        "Failed to start agent turn",
                        session_id=session_id,
                        error=str(turn_exc),
                    )
                    try:
                        await stream.error(
                            f"Failed to start agent turn for session {session_id}"
                        )
                        await stream.done()
                        await svc.clear_active_turn(
                            session_id, expected_stream_id=stream_id
                        )
                    except Exception as rollback_exc:
                        logger.warning(
                            "Failed to clear stream state after turn startup failure",
                            session_id=session_id,
                            error=str(rollback_exc),
                        )
                    raise

                if turn_response is None:
                    raise RuntimeError(
                        "New agent turn completed without a stream response"
                    )
                set_current_span_attributes(
                    {"tracecat.agent.run.id": turn_response.curr_run_id}
                )
                message_id = _bubble_id(session_id, turn_response.curr_run_id)

        logger.info(
            "Starting Vercel streaming session",
            session_id=session_id,
            start_id="0-0",
        )

        # Create stream and return with Vercel format
        return StreamingResponse(
            stream.sse(
                http_request.is_disconnected,
                last_id="0-0",
                format="vercel",
                message_id=message_id,
            ),
            media_type="text/event-stream",
            headers=_sse_headers("vercel"),
        )
    except AgentProviderCredentialsNotFoundError as e:
        # The session exists, but its model can't run until the provider is
        # configured; the message tells the user what to set up.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except PresetDefaultModelUnavailableError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatConflictError as e:
        # A decision contradicting one already recorded: the client is acting on
        # stale state and should refresh, not retry.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.detail or str(e),
        ) from e
    except (ValueError, TracecatValidationError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except (EntitlementRequired, ScopeDeniedError, ApproverNotAllowedError):
        raise
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Failed to start streaming session",
            session_id=session_id,
            error=str(e),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to start streaming session",
        ) from e


@router.get("/{session_id}/stream", dependencies=[ReleaseRequestSession])
@require_scope("agent:read")
async def stream_session_events(
    role: WorkspaceActorRouteRole,
    request: Request,
    session_id: uuid.UUID,
    format: StreamFormat = Query(
        default="vercel", description="Streaming format (e.g. 'vercel')"
    ),
):
    """Stream session events via Server-Sent Events (SSE).

    This endpoint provides real-time streaming of AI agent execution steps
    using Server-Sent Events. It supports automatic reconnection via the
    Last-Event-ID header.
    """
    workspace_id = role.workspace_id
    if workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace access required",
        )

    headers = _sse_headers(format)

    last_event_id = request.headers.get("Last-Event-ID")

    # Resolve the turn lifecycle. Temporal owns it: we describe the current run
    # live rather than reading a cached DB status. Don't fail if the session row
    # doesn't exist yet (the frontend may connect before it is created).
    async with AgentSessionService.with_session(role=role) as svc:
        agent_session = await svc.get_session(session_id)
        if agent_session is None:
            # Legacy chat fallback: no Temporal workflow / per-turn key. Keep the
            # old per-session behaviour driven by the stored cursor.
            legacy_chat = await svc.get_legacy_chat(session_id)
            if legacy_chat is None:
                return Response(status_code=status.HTTP_204_NO_CONTENT)
            last_stream_id = legacy_chat.last_stream_id
            if last_stream_id is None and not last_event_id:
                return Response(status_code=status.HTTP_204_NO_CONTENT)
            start_id = last_event_id or last_stream_id or "0-0"
            legacy_stream = await AgentStream.new(
                session_id=session_id, workspace_id=workspace_id
            )
            return StreamingResponse(
                legacy_stream.sse(
                    request.is_disconnected, last_id=start_id, format=format
                ),
                media_type="text/event-stream",
                headers=headers,
            )

        stream_state = await svc.get_stream_resume_state(agent_session)

    message_id = _bubble_id(session_id, stream_state.curr_run_id)

    # FAILED | TERMINATED (incl. failed-to-start) | CANCELLED: the workflow will
    # not produce a terminal frame, so emit one ourselves and let the client
    # refetch DB history.
    if stream_state.lifecycle in (TurnLifecycle.FAILED, TurnLifecycle.CANCELLED):
        return StreamingResponse(
            AgentStream.finished_sse(format=format, message_id=message_id),
            media_type="text/event-stream",
            headers=headers,
        )

    # No live run, or the run is already COMPLETED: nothing to attach to. The
    # canonical assistant message is in DB history; the client refetches.
    if not stream_state.has_live_stream:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # RUNNING: join the per-turn Redis stream and always replay the whole active
    # turn from the start. The mid-turn DB load hides the active run's rows, so
    # Redis is the sole source for the live assistant; a partial (Last-Event-ID)
    # resume would drop everything before the cursor. Full 0-0 replay keeps the
    # bubble whole at the cost of re-streaming the in-flight turn on reconnect.
    # (Cursor/frame-precise resume is intentionally not used here; revisit if we
    # reconcile committed partial rows with the live stream id.)
    stream = await AgentStream.new(
        session_id=session_id,
        workspace_id=workspace_id,
        stream_id=stream_state.active_stream_id,
    )
    start_id = "0-0"
    resume_from: str | None = None

    logger.info(
        "Starting session stream",
        last_id=start_id,
        session_id=session_id,
    )
    return StreamingResponse(
        stream.sse(
            request.is_disconnected,
            last_id=start_id,
            format=format,
            message_id=message_id,
            resume_from=resume_from,
        ),
        media_type="text/event-stream",
        headers=headers,
    )


@router.get("/{session_id}/feed", dependencies=[ReleaseRequestSession])
@require_scope("agent:read")
async def stream_session_feed(
    role: WorkspaceActorRouteRole,
    request: Request,
    session_id: uuid.UUID,
) -> StreamingResponse:
    """Stream the session's run state changes via Server-Sent Events (SSE).

    Sends a snapshot of the current run first, then ``run.started``,
    ``run.paused``, ``run.resumed`` and ``run.finished``. Clients attach to a
    run's output through ``/stream``. A reconnect gets a fresh snapshot, so
    there is no resume cursor.
    """
    workspace_id = role.workspace_id
    if workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace access required",
        )
    try:
        feed = await SessionFeed.new(workspace_id=workspace_id, session_id=session_id)
        # Read the feed position before the row, so a change between them is replayed.
        after_id = await feed.latest_id()
    except (RedisError, RuntimeError, RetryError) as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session feed is unavailable",
        ) from e
    async with AgentSessionService.with_session(role=role) as svc:
        snapshot = await svc.get_feed_snapshot(session_id)
    if snapshot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session with ID {session_id} not found",
        )
    return StreamingResponse(
        feed.sse(snapshot, after_id, request.is_disconnected),
        media_type="text/event-stream",
        headers=dict(SSE_HEADERS),
    )


@router.get("/{session_id}/pending")
@require_scope("agent:read")
async def list_pending_messages(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionPendingRead:
    """List the user messages the model has not read yet, in send order.

    Covers steers waiting to join the running turn and messages queued for a
    later turn. The list is short-lived and small, so it is not paginated. Only
    actors who may act on the session see it.
    """
    svc = AgentSessionService(session, role)
    try:
        agent_session = await svc.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")
        _require_session_access((await svc.session_access(agent_session)).act)
        return await svc.list_pending(session_id)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e


@router.get("/{session_id}/channel-sync")
@require_scope("agent:read")
async def get_session_channel_sync(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionChannelSyncRead:
    """Whether the session syncs with a channel thread, and whether the actor can
    turn that on or off."""
    svc = AgentSessionService(session, role)
    agent_session = await svc.get_session(session_id)
    if agent_session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )
    if not (await svc.session_access(agent_session)).act:
        enabled = await get_channel_sync_enabled(svc, session_id)
        return await with_channel_thread(
            svc,
            session_id,
            AgentSessionChannelSyncRead(
                available=False, enabled=bool(enabled), linked=enabled is not None
            ),
        )
    return await get_channel_sync(svc, session_id)


@router.get("/{session_id}/channel-sync/destinations")
@require_scope("agent:execute")
async def list_session_channel_destinations(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionChannelDestinationsRead:
    """Where the actor can open the thread of a session that has none. One bounded
    list, not paged: the picker filters it in the browser."""
    svc = AgentSessionService(session, role)
    agent_session = await svc.get_session(session_id)
    if agent_session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )
    _require_session_access((await svc.session_access(agent_session)).act)
    if await get_channel_sync_enabled(svc, session_id) is not None:
        return AgentSessionChannelDestinationsRead(items=[])
    # End the read transaction: no connection sits idle across the Slack calls.
    await session.commit()
    return AgentSessionChannelDestinationsRead(
        items=await list_channel_destinations(role, session_id)
    )


@router.put("/{session_id}/channel-sync")
@require_scope("agent:execute")
async def update_session_channel_sync(
    session_id: uuid.UUID,
    params: AgentSessionChannelSyncUpdate,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentSessionChannelSyncRead:
    """Turn channel sync on or off. Turning it on for a session without a thread
    opens one in the agent's channel; only later messages are synced."""
    svc = AgentSessionService(session, role)
    agent_session = await svc.get_session(session_id)
    if agent_session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Session not found"
        )
    _require_session_access((await svc.session_access(agent_session)).act)
    await _require_workspace_chat_entitlement_for_session_tree(
        session=session,
        role=role,
        svc=svc,
        agent_session=agent_session,
    )
    try:
        return await set_channel_sync(
            svc, session_id, enabled=params.enabled, destination=params.destination
        )
    except ChannelThreadUnavailable as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e


@router.post("/{session_id}/fork")
@require_scope("agent:execute")
async def fork_session(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    request: AgentSessionForkRequest | None = None,
) -> AgentSessionRead:
    """Fork an existing session to continue conversation post-decision.

    Creates a new session linked to a history source, allowing users
    to ask the agent for context after making approval decisions.

    Set entity_type to 'approval' for inbox forks to hide from main chat list.
    """
    try:
        svc = AgentSessionService(session, role)
        parent_session = await svc.get_session(session_id)
        if parent_session is None:
            raise TracecatNotFoundError(
                f"Parent session with ID {session_id} not found"
            )
        # The inbox follows up on a workflow session by forking it.
        _require_session_access((await svc.session_access(parent_session)).act)
        await _require_workspace_chat_entitlement_for_session_tree(
            svc=svc,
            session=session,
            role=role,
            agent_session=parent_session,
        )
        entity_type = request.entity_type if request else None
        if entity_type is None:
            entity_type = AgentSessionEntity(parent_session.entity_type)
        _require_builder_edit_access(role, entity_type)
        await require_workspace_chat_entitlement_for_entity(
            session=session,
            role=role,
            entity_type=entity_type,
        )
        spawning_parent_id = request.spawned_by_session_id if request else None
        if spawning_parent_id is not None:
            spawning_parent = await svc.get_session(spawning_parent_id)
            if spawning_parent is None:
                raise TracecatNotFoundError("Parent session not found in workspace")
            _require_session_owner(role, spawning_parent)
            await _require_workspace_chat_entitlement_for_session_tree(
                svc=svc, session=session, role=role, agent_session=spawning_parent
            )
        forked = await svc.fork_session(
            session_id,
            entity_type=entity_type,
            spawned_by_session_id=spawning_parent_id,
        )
        # The forker owns the fork.
        return build_session_read(forked, role, access=await svc.session_access(forked))
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except (ImportedSessionReadOnlyError, TracecatValidationError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post("/{session_id}/cancel", deprecated=True)
@require_scope("agent:execute")
async def cancel_session(
    session_id: uuid.UUID,
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    request: AgentSessionCancelRequest | None = None,
) -> AgentSessionCancelResponse:
    """Request graceful cancellation for the active agent session turn.

    Deprecated: send a `cancel` control to `/control` instead.
    """
    svc = AgentSessionService(session, role)
    reason = request.reason if request else "user_cancel"
    try:
        agent_session = await svc.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")
        _require_session_access((await svc.session_access(agent_session)).act)
        await _require_workspace_chat_entitlement_for_session_tree(
            svc=svc,
            session=session,
            role=role,
            agent_session=agent_session,
        )
        return await svc.request_cancel(session_id, reason=reason)
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except TracecatConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=e.detail or str(e),
        ) from e
    except AgentControlUncertain as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Cancel outcome is unknown; retry",
        ) from e


@router.post("/{session_id}/control")
@require_scope("agent:execute")
async def control_session(
    session_id: uuid.UUID,
    request: Annotated[AgentControlRequest, Body()],
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
) -> AgentControlReceipt:
    """Steer, withdraw from, or cancel the active turn without waiting for it."""
    logger.info(
        "Agent session control requested",
        session_id=str(session_id),
        control_type=request.type,
        control_id=str(request.id),
    )
    svc = AgentSessionService(session, role)
    try:
        agent_session = await svc.get_session(session_id)
        if agent_session is None:
            raise TracecatNotFoundError(f"Session with ID {session_id} not found")
        _require_session_access((await svc.session_access(agent_session)).act)
        # Cancelling skips agent:update, so a revoked scope can still stop a run.
        if request.type != "cancel":
            _require_builder_edit_access(role, agent_session.entity_type)
        await _require_workspace_chat_entitlement_for_session_tree(
            svc=svc,
            session=session,
            role=role,
            agent_session=agent_session,
        )
        return await svc.control(session_id, request)
    except AgentProviderCredentialsNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except TracecatNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except (
        SessionAwaitingApprovalsError,
        SubagentSessionReadOnlyError,
        TracecatValidationError,
    ) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TracecatConflictError as e:
        # The message, which the composer shows as the reason.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except AgentControlRejected as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The turn is no longer running",
        ) from e
    except (AgentControlUncertain, SessionDispatchUncertain) as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Control outcome is unknown; retry with the same ID",
        ) from e
