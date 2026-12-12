import base64
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import WorkflowExecution, WorkflowExecutionStatus

import tracecat.agent.adapter.vercel
from tracecat import config
from tracecat.agent.schemas import AgentOutput
from tracecat.agent.types import ClaudeSDKMessageTA
from tracecat.audit.logger import emit_audit_event
from tracecat.auth.dependencies import (
    WorkspaceActorRouteRole,
    WorkspaceUserRouteRole,
)
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope, require_scope
from tracecat.case_types.service import (
    read_case_task_run_texts,
    record_case_task_run,
    render_case_task_run_text,
)
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import AgentPreset, CaseTask, ResponseAction, Workflow
from tracecat.dsl.common import (
    DSLInput,
    get_execution_type_from_search_attr,
    get_trigger_type_from_search_attr,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.identifiers import UserID
from tracecat.identifiers.workflow import (
    AnyWorkflowIDPath,
    OptionalAnyWorkflowIDQuery,
    WorkflowExecutionID,
    WorkflowExecutionSuffixID,
    WorkflowIDShort,
    WorkflowUUID,
    exec_id_to_parts,
)
from tracecat.logger import logger
from tracecat.observability.otel import (
    current_trace_id,
    set_current_span_attributes,
)
from tracecat.pagination import CursorPaginatedResponse, CursorPaginationParams
from tracecat.registry.lock.types import RegistryLock
from tracecat.response_actions.case_events import prepare_case_response_run
from tracecat.response_actions.revert_runs import revert_run_failed
from tracecat.response_actions.service import ResponseActionsService
from tracecat.settings.service import get_setting
from tracecat.storage import blob
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    InlineObject,
    StoredObjectValidator,
)
from tracecat.storage.utils import serialize_object
from tracecat.validation.service import validate_dsl
from tracecat.workflow.events.service import WorkflowEventsService
from tracecat.workflow.executions.correlation import (
    CASE_TASK_CORRELATION_KIND,
    build_case_task_correlation_id,
)
from tracecat.workflow.executions.dependencies import (
    UnquotedExecutionID,
    resolve_triggered_by_user_id,
)
from tracecat.workflow.executions.enums import (
    WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES,
    ExecutionType,
    TemporalSearchAttr,
    TriggerType,
)
from tracecat.workflow.executions.rerun import (
    WorkflowRerunPlan,
    WorkflowRerunRequest,
    WorkflowRerunResponse,
)
from tracecat.workflow.executions.schemas import (
    WorkflowExecutionBulkResetRequest,
    WorkflowExecutionBulkResetResponse,
    WorkflowExecutionCollectionPageItem,
    WorkflowExecutionCollectionPageItemKind,
    WorkflowExecutionCollectionPageRequest,
    WorkflowExecutionCollectionPageResponse,
    WorkflowExecutionCreate,
    WorkflowExecutionCreateResponse,
    WorkflowExecutionObjectDownloadResponse,
    WorkflowExecutionObjectPreviewResponse,
    WorkflowExecutionObjectRequest,
    WorkflowExecutionRead,
    WorkflowExecutionReadCompact,
    WorkflowExecutionReadMinimal,
    WorkflowExecutionRelationFilter,
    WorkflowExecutionResetPointRead,
    WorkflowExecutionResetRequest,
    WorkflowExecutionResetResponse,
    WorkflowExecutionStatusFilterMode,
    WorkflowExecutionStatusLiteral,
    WorkflowExecutionTerminate,
    WorkflowRunReadMinimal,
)
from tracecat.workflow.executions.service import (
    WorkflowExecutionNotFoundError,
    WorkflowExecutionResultMaskedError,
    WorkflowExecutionResultNotFoundError,
    WorkflowExecutionsService,
)
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.management import WorkflowsManagementService

router = APIRouter(prefix="/workflow-executions", tags=["workflow-executions"])
workflow_router = APIRouter(prefix="/workflows", tags=["workflow-executions"])
PREVIEW_MAX_BYTES = 256 * 1024  # 256 KB
COLLECTION_PAGE_PREVIEW_MAX_BYTES = 4 * 1024  # 4 KB per item preview in page responses


def _workflow_execution_search_pagination_params(
    limit: int = Query(
        default=config.TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_DEFAULT,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_MAX,
    ),
    cursor: str | None = Query(default=None),
    reverse: bool = Query(default=False),
) -> CursorPaginationParams:
    # Use workflow-execution specific bounds for search while keeping the
    # shared cursor pagination shape consumed by services.
    return CursorPaginationParams.model_construct(
        limit=limit,
        cursor=cursor,
        reverse=reverse,
    )


def _is_previewable_content_type(content_type: str) -> bool:
    lowered = content_type.lower()
    return lowered.startswith("text/") or "json" in lowered


def _suggest_download_filename(key: str, event_id: int, content_type: str) -> str:
    parts = key.split("/")
    if parts and parts[-1]:
        return parts[-1]

    suffix = ".json" if "json" in content_type.lower() else ".txt"
    return f"workflow-result-{event_id}{suffix}"


def _decode_preview_bytes(
    content_bytes: bytes,
) -> tuple[str, Literal["utf-8", "unknown"]]:
    try:
        return content_bytes.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return content_bytes.decode("utf-8", errors="replace"), "unknown"


def _inline_item_filename(event_id: int, collection_index: int | None) -> str:
    if collection_index is None:
        return f"workflow-result-{event_id}.json"
    return f"workflow-result-{event_id}-item-{collection_index}.json"


def _inline_data_url(content: bytes, content_type: str) -> str:
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


def _inline_preview_response(
    value: Any,
    *,
    content_type: str = "application/json",
    preview_limit: int = PREVIEW_MAX_BYTES,
) -> WorkflowExecutionObjectPreviewResponse:
    serialized = serialize_object(value)
    content_bytes = serialized[:preview_limit]
    content, encoding = _decode_preview_bytes(content_bytes)
    preview_size = len(content_bytes)
    return WorkflowExecutionObjectPreviewResponse(
        content=content,
        content_type=content_type,
        size_bytes=len(serialized),
        preview_bytes=preview_size,
        truncated=len(serialized) > preview_size,
        encoding=encoding,
    )


def _inline_download_response(
    value: Any,
    *,
    event_id: int,
    collection_index: int | None,
) -> WorkflowExecutionObjectDownloadResponse:
    serialized = serialize_object(value)
    content_type = "application/json"
    return WorkflowExecutionObjectDownloadResponse(
        download_url=_inline_data_url(serialized, content_type),
        file_name=_inline_item_filename(event_id, collection_index),
        content_type=content_type,
        size_bytes=len(serialized),
        expires_in_seconds=config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY,
    )


async def _external_download_response(
    external: ExternalObject,
    *,
    event_id: int,
) -> WorkflowExecutionObjectDownloadResponse:
    ref = external.ref
    if not await blob.file_exists(key=ref.key, bucket=ref.bucket):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Object not found: {ref.bucket}/{ref.key}",
        )

    expiry = config.TRACECAT__BLOB_STORAGE_PRESIGNED_URL_EXPIRY
    download_url = await blob.generate_presigned_download_url(
        key=ref.key,
        bucket=ref.bucket,
        expiry=expiry,
        force_download=True,
        override_content_type="application/octet-stream",
    )
    return WorkflowExecutionObjectDownloadResponse(
        download_url=download_url,
        file_name=_suggest_download_filename(ref.key, event_id, ref.content_type),
        content_type=ref.content_type,
        size_bytes=ref.size_bytes,
        expires_in_seconds=expiry,
    )


async def _external_preview_response(
    external: ExternalObject,
) -> WorkflowExecutionObjectPreviewResponse:
    ref = external.ref
    if not await blob.file_exists(key=ref.key, bucket=ref.bucket):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Object not found: {ref.bucket}/{ref.key}",
        )
    if not _is_previewable_content_type(ref.content_type):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Preview is not supported for content type: {ref.content_type}",
        )

    preview_limit = min(ref.size_bytes, PREVIEW_MAX_BYTES)
    content_bytes = b""
    if preview_limit > 0:
        try:
            content_bytes = await blob.download_file_range(
                key=ref.key,
                bucket=ref.bucket,
                start=0,
                end=preview_limit - 1,
            )
        except FileNotFoundError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Object not found: {ref.bucket}/{ref.key}",
            ) from e

    content, encoding = _decode_preview_bytes(content_bytes)
    preview_size = len(content_bytes)
    return WorkflowExecutionObjectPreviewResponse(
        content=content,
        content_type=ref.content_type,
        size_bytes=ref.size_bytes,
        preview_bytes=preview_size,
        truncated=ref.size_bytes > preview_size,
        encoding=encoding,
    )


def _normalize_search_term(search_term: str | None) -> str | None:
    if search_term is None:
        return None
    stripped = search_term.strip()
    if not stripped:
        return None
    return stripped


async def _resolve_workflow_ids_by_search_term(
    *,
    session: AsyncSession,
    role: Role,
    search_term: str,
) -> list[WorkflowUUID]:
    if role.workspace_id is None:
        return []
    like_term = f"%{search_term}%"
    statement = (
        select(Workflow.id)
        .where(Workflow.workspace_id == role.workspace_id)
        .where(
            or_(
                Workflow.title.ilike(like_term),
                Workflow.alias.ilike(like_term),
            )
        )
        .limit(5000)
    )
    # Action and agent runs use the response action's ID as their workflow ID.
    action_statement = (
        select(ResponseAction.id)
        .where(ResponseAction.workspace_id == role.workspace_id)
        .where(
            or_(
                ResponseAction.action_name.is_not(None),
                ResponseAction.agent_preset_id.is_not(None),
            )
        )
        .where(
            or_(
                ResponseAction.title.ilike(like_term),
                ResponseAction.action_name.ilike(like_term),
            )
        )
        .limit(5000)
    )
    rows = (await session.execute(statement.union(action_statement))).scalars().all()
    return [WorkflowUUID.new(workflow_id) for workflow_id in rows]


async def _load_workflow_metadata_map(
    *,
    session: AsyncSession,
    role: Role,
    workflow_ids: list[WorkflowUUID],
) -> dict[WorkflowIDShort, tuple[str, str | None]]:
    if role.workspace_id is None or not workflow_ids:
        return {}

    statement = select(Workflow).where(
        Workflow.workspace_id == role.workspace_id,
        Workflow.id.in_(workflow_ids),
    )
    workflows = (await session.execute(statement)).scalars().all()
    return {
        WorkflowUUID.new(workflow.id).short(): (workflow.title, workflow.alias)
        for workflow in workflows
    }


@dataclass(frozen=True, slots=True)
class _ActionRunMetadata:
    """Names of the actions and agents a response action runs as one-step workflows."""

    title: str
    action_name: str | None
    revert_action_name: str | None
    check_action_name: str | None
    agent: tuple[uuid.UUID, str] | None = None
    """ID and name of the agent it runs."""
    revert_agent: tuple[uuid.UUID, str] | None = None
    check_agent: tuple[uuid.UUID, str] | None = None


async def _load_action_run_metadata_map(
    *,
    session: AsyncSession,
    role: Role,
    workflow_ids: list[WorkflowUUID],
) -> dict[WorkflowIDShort, _ActionRunMetadata]:
    """Names of the response actions behind action runs.

    A registry action or an agent that a response action runs, reverts with
    or checks with runs as a one-step workflow whose workflow ID is the
    response action's ID.
    """
    if role.workspace_id is None or not workflow_ids:
        return {}

    statement = select(ResponseAction).where(
        ResponseAction.workspace_id == role.workspace_id,
        ResponseAction.id.in_(workflow_ids),
        sa.or_(
            ResponseAction.action_name.is_not(None),
            ResponseAction.revert_action_name.is_not(None),
            ResponseAction.check_action_name.is_not(None),
            ResponseAction.agent_preset_id.is_not(None),
            ResponseAction.revert_agent_preset_id.is_not(None),
            ResponseAction.check_agent_preset_id.is_not(None),
        ),
    )
    response_actions = (await session.execute(statement)).scalars().all()
    agent_ids = {
        agent_preset_id
        for response_action in response_actions
        for agent_preset_id in (
            response_action.agent_preset_id,
            response_action.revert_agent_preset_id,
            response_action.check_agent_preset_id,
        )
        if agent_preset_id is not None
    }
    agent_names: dict[uuid.UUID, str] = {}
    if agent_ids:
        agent_rows = await session.execute(
            select(AgentPreset.id, AgentPreset.name).where(
                AgentPreset.workspace_id == role.workspace_id,
                AgentPreset.id.in_(agent_ids),
            )
        )
        agent_names = dict(agent_rows.tuples().all())

    def agent_of(agent_preset_id: uuid.UUID | None) -> tuple[uuid.UUID, str] | None:
        if agent_preset_id is None or agent_preset_id not in agent_names:
            return None
        return agent_preset_id, agent_names[agent_preset_id]

    return {
        WorkflowUUID.new(response_action.id).short(): _ActionRunMetadata(
            title=response_action.title
            or response_action.action_name
            or agent_names.get(response_action.agent_preset_id or uuid.UUID(int=0))
            or "",
            action_name=response_action.action_name,
            revert_action_name=response_action.revert_action_name,
            check_action_name=response_action.check_action_name,
            agent=agent_of(response_action.agent_preset_id),
            revert_agent=agent_of(response_action.revert_agent_preset_id),
            check_agent=agent_of(response_action.check_agent_preset_id),
        )
        for response_action in response_actions
    }


def _run_workflow_id(wf_exec_id: str) -> WorkflowIDShort | None:
    """Short ID of the workflow, or response action, an execution ID names."""
    try:
        wf_id, _ = exec_id_to_parts(wf_exec_id)
    except ValueError:
        return None
    return wf_id.short()


def _call_agent(
    item: WorkflowRunReadMinimal,
    action_metadata: dict[WorkflowIDShort, _ActionRunMetadata],
) -> tuple[uuid.UUID, str] | None:
    """ID and name of the agent a run of a response action ran, if it ran one."""
    try:
        wf_id, _ = exec_id_to_parts(item.id)
    except ValueError:
        return None
    if (metadata := action_metadata.get(wf_id.short())) is None:
        return None
    if item.check:
        return metadata.check_agent
    if item.reverts_wf_exec_id is not None:
        return metadata.revert_agent
    return metadata.agent


def _call_action_title(
    item: WorkflowRunReadMinimal,
    action_metadata: dict[WorkflowIDShort, _ActionRunMetadata],
) -> str | None:
    """Name of the action a revert or check run ran, if it ran one."""
    try:
        wf_id, _ = exec_id_to_parts(item.id)
    except ValueError:
        return None
    if (metadata := action_metadata.get(wf_id.short())) is None:
        return None
    if item.check:
        return metadata.check_action_name
    if item.reverts_wf_exec_id is not None:
        return metadata.revert_action_name
    return None


def _to_workflow_run_read_minimal(
    execution: WorkflowExecution,
    workflow_metadata: dict[WorkflowIDShort, tuple[str, str | None]],
    action_metadata: dict[WorkflowIDShort, _ActionRunMetadata] | None = None,
) -> WorkflowRunReadMinimal:
    workflow_id: WorkflowIDShort | None = None
    workflow_title: str | None = None
    workflow_alias: str | None = execution.typed_search_attributes.get(
        TemporalSearchAttr.ALIAS.key
    )
    try:
        wf_id, _ = exec_id_to_parts(execution.id)
        workflow_id = wf_id.short()
    except ValueError:
        workflow_id = None
    if workflow_id and (metadata := workflow_metadata.get(workflow_id)):
        workflow_title, alias = metadata
        if alias:
            workflow_alias = alias
    elif workflow_id and action_metadata and workflow_id in action_metadata:
        # An action run has no workflow to open: name it after the action
        # that ran and leave the workflow ID out
        metadata = action_metadata[workflow_id]
        if metadata.action_name is not None:
            workflow_title, workflow_alias = metadata.title, metadata.action_name
        elif metadata.agent is not None:
            workflow_title, workflow_alias = metadata.title, None
        workflow_id = None
    return WorkflowRunReadMinimal.from_dataclass(
        execution,
        workflow_id=workflow_id,
        workflow_title=workflow_title,
        workflow_alias=workflow_alias,
    )


@router.get("")
@require_scope("workflow:read")
async def list_workflow_executions(
    role: WorkspaceActorRouteRole,
    # Filters
    workflow_id: OptionalAnyWorkflowIDQuery,
    trigger_types: set[TriggerType] | None = Query(None, alias="trigger"),
    triggered_by_user_id: UserID | None = Depends(resolve_triggered_by_user_id),
    limit: int | None = Query(
        None,
        ge=config.TRACECAT__LIMIT_MIN,
        le=config.TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_MAX,
    ),
) -> list[WorkflowExecutionReadMinimal]:
    """List all workflow executions."""
    service = await WorkflowExecutionsService.connect(role=role)
    configured_limit = await get_setting("app_executions_query_limit")
    effective_limit = limit if limit is not None else configured_limit
    if effective_limit is None:
        effective_limit = config.TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_DEFAULT
    try:
        effective_limit = int(effective_limit)
    except (TypeError, ValueError):
        effective_limit = config.TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_DEFAULT
    effective_limit = max(
        config.TRACECAT__LIMIT_MIN,
        min(effective_limit, config.TRACECAT__LIMIT_WORKFLOW_EXECUTIONS_MAX),
    )
    executions = await service.list_executions(
        workflow_id=workflow_id,
        trigger_types=trigger_types,
        triggered_by_user_id=triggered_by_user_id,
        exclude_workflow_types=set(WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES),
        limit=effective_limit,
    )
    return [
        WorkflowExecutionReadMinimal.from_dataclass(execution)
        for execution in executions
    ]


@router.get("/search")
@require_scope("workflow:read")
async def search_workflow_executions(
    role: WorkspaceActorRouteRole,
    session: AsyncDBSession,
    workflow_id: OptionalAnyWorkflowIDQuery,
    pagination: CursorPaginationParams = Depends(
        _workflow_execution_search_pagination_params
    ),
    trigger_types: set[TriggerType] | None = Query(default=None, alias="trigger"),
    triggered_by_user_id: UserID | None = Depends(resolve_triggered_by_user_id),
    statuses: set[WorkflowExecutionStatusLiteral] | None = Query(
        default=None,
        alias="status",
    ),
    status_mode: WorkflowExecutionStatusFilterMode = Query(
        default=WorkflowExecutionStatusFilterMode.INCLUDE,
    ),
    start_time_from: datetime | None = Query(default=None),
    start_time_to: datetime | None = Query(default=None),
    close_time_from: datetime | None = Query(default=None),
    close_time_to: datetime | None = Query(default=None),
    duration_gte_seconds: int | None = Query(default=None, ge=0),
    duration_lte_seconds: int | None = Query(default=None, ge=0),
    search_term: str | None = Query(
        default=None,
        description="Filter by workflow title or alias.",
    ),
    relation: WorkflowExecutionRelationFilter = Query(
        default=WorkflowExecutionRelationFilter.ALL
    ),
    case_task_id: uuid.UUID | None = Query(
        default=None,
        description="Filter by the case task that started the run.",
    ),
    from_case_task: bool = Query(
        default=False,
        description=(
            "Only runs started from a case task: response action runs, with "
            "their reverts and checks."
        ),
    ),
) -> CursorPaginatedResponse[WorkflowRunReadMinimal]:
    if start_time_from and start_time_to and start_time_from > start_time_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start_time_from must be before start_time_to",
        )
    if close_time_from and close_time_to and close_time_from > close_time_to:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="close_time_from must be before close_time_to",
        )
    if (
        duration_gte_seconds is not None
        and duration_lte_seconds is not None
        and duration_gte_seconds > duration_lte_seconds
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="duration_gte_seconds must be <= duration_lte_seconds",
        )

    normalized_search_term = _normalize_search_term(search_term)
    workflow_ids: list[WorkflowUUID] | None = None
    if normalized_search_term is not None:
        workflow_ids = await _resolve_workflow_ids_by_search_term(
            session=session,
            role=role,
            search_term=normalized_search_term,
        )
        if not workflow_ids:
            return CursorPaginatedResponse(
                items=[],
                next_cursor=None,
                prev_cursor=None,
                has_more=False,
                has_previous=False,
                total_estimate=None,
            )

    service = await WorkflowExecutionsService.connect(role=role)
    try:
        page = await service.list_executions_paginated(
            pagination=pagination,
            workflow_id=workflow_id,
            workflow_ids=workflow_ids,
            trigger_types=trigger_types,
            triggered_by_user_id=triggered_by_user_id,
            statuses=statuses,
            status_mode=status_mode,
            execution_types={ExecutionType.PUBLISHED},
            exclude_workflow_types=set(WORKFLOW_RUN_EXCLUDED_WORKFLOW_TYPES),
            start_time_from=start_time_from,
            start_time_to=start_time_to,
            close_time_from=close_time_from,
            close_time_to=close_time_to,
            duration_gte_seconds=duration_gte_seconds,
            duration_lte_seconds=duration_lte_seconds,
            relation=relation,
            correlation_id=(
                build_case_task_correlation_id(case_task_id)
                if case_task_id is not None
                else None
            ),
            correlation_kind=CASE_TASK_CORRELATION_KIND if from_case_task else None,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    page_workflow_ids: list[WorkflowUUID] = []
    for execution in page.items:
        try:
            wf_id, _ = exec_id_to_parts(execution.id)
            page_workflow_ids.append(wf_id)
        except ValueError:
            continue

    workflow_metadata = await _load_workflow_metadata_map(
        session=session,
        role=role,
        workflow_ids=page_workflow_ids,
    )
    action_metadata = await _load_action_run_metadata_map(
        session=session,
        role=role,
        workflow_ids=page_workflow_ids,
    )
    items = [
        _to_workflow_run_read_minimal(execution, workflow_metadata, action_metadata)
        for execution in page.items
    ]
    if role.workspace_id is not None:
        response_actions = ResponseActionsService(session, role=role)
        agent_runs = await response_actions.agent_run_sessions(
            # Runs of an action or agent target are not runs of a workflow.
            # Not narrowed to targets that are an agent today: the target may
            # have changed since the run.
            [
                item.id
                for item in items
                if _run_workflow_id(item.id) not in workflow_metadata
            ]
        )
        revert_states = await response_actions.revert_states(
            {(item.id, item.run_id) for item in items}
        )
        for item in items:
            state = revert_states[item.id, item.run_id]
            item.reverts_wf_exec_id = state.reverts
            item.reverts_run_id = state.reverts_run_id
            item.reverted_by_wf_exec_id = state.reverted_by
            item.check = state.is_check
            item.response_action_id = state.response_action_id
            if call_title := _call_action_title(item, action_metadata):
                item.workflow_title = item.workflow_alias = call_title
            if (agent_run := agent_runs.get(item.id)) is not None:
                item.agent_session_id = agent_run.session_id
                item.awaiting_approval = (
                    agent_run.awaiting_approval
                    and item.status == WorkflowExecutionStatus.RUNNING
                )
                item.agent_preset_id = agent_run.agent_preset_id
                item.agent_name = agent_run.agent_name
            elif item.status == WorkflowExecutionStatus.RUNNING and (
                agent := _call_agent(item, action_metadata)
            ):
                # The agent has not started yet, so no session names it
                item.agent_preset_id, item.agent_name = agent
            if item.agent_name is not None and (
                item.check or item.reverts_wf_exec_id is not None
            ):
                item.workflow_title, item.workflow_alias = item.agent_name, None
            if item.status != WorkflowExecutionStatus.COMPLETED:
                continue
            item.checkable = state.has_check
            if not state.has_revert:
                continue
            if state.revert_started_at is None:
                item.revertible = True
            else:
                # A revert that failed can be tried again
                item.revertible = await revert_run_failed(
                    service, state.reverted_by, state.revert_started_at
                )
    if (
        case_task_id is not None
        and role.workspace_id is not None
        and has_scope(role.scopes or frozenset(), "case:read")
    ):
        # Runs of a case type task carry the task text they started with,
        # which holds case field and table values.
        texts = await read_case_task_run_texts(
            session, role.workspace_id, [item.id for item in items]
        )
        for item in items:
            if (text := texts.get(item.id)) is not None:
                item.case_task_title = text.title
                item.case_task_description = text.description
    return CursorPaginatedResponse(
        items=items,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
        has_more=page.has_more,
        has_previous=page.has_previous,
        total_estimate=None,
    )


@router.get("/{execution_id:path}/reset-points")
@require_scope("workflow:read")
async def list_workflow_execution_reset_points(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[WorkflowExecutionResetPointRead]:
    service = await WorkflowExecutionsService.connect(role=role)
    try:
        return await service.list_reset_points(execution_id, limit=limit)
    except WorkflowExecutionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post("/{execution_id:path}/reset")
@require_scope("workflow:terminate")
async def reset_workflow_execution(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowExecutionResetRequest,
) -> WorkflowExecutionResetResponse:
    service = await WorkflowExecutionsService.connect(role=role)
    try:
        new_run_id = await service.reset_workflow_execution(
            execution_id,
            event_id=params.event_id,
            reason=params.reason,
            reapply_type=params.reapply_type,
        )
    except WorkflowExecutionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return WorkflowExecutionResetResponse(
        execution_id=execution_id, new_run_id=new_run_id
    )


async def _rerun_workflow_execution(
    role: WorkspaceActorRouteRole,
    execution_id: WorkflowExecutionID,
    params: WorkflowRerunRequest,
    *,
    dry_run: bool,
) -> WorkflowRerunPlan | WorkflowRerunResponse:
    try:
        async with WorkflowsManagementService.with_session(role=role) as service:
            return await service.rerun_workflow_execution(
                execution_id,
                use_draft=params.use_draft,
                version=params.version,
                fixed_action_refs=params.fixed_action_refs,
                rerun_from_ref=params.rerun_from_ref,
                dry_run=dry_run,
            )
    except TracecatNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "type": "TracecatValidationError",
                "message": str(e),
                "detail": e.detail,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)
        ) from e


@router.post("/{execution_id:path}/rerun/preview")
@require_scope("workflow:execute")
async def preview_workflow_execution_rerun(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowRerunRequest,
) -> WorkflowRerunPlan:
    """Match a past run's successful action results against a rerun target."""
    plan = await _rerun_workflow_execution(role, execution_id, params, dry_run=True)
    assert isinstance(plan, WorkflowRerunPlan)
    return plan


@router.post("/{execution_id:path}/rerun")
@require_scope("workflow:execute")
async def rerun_workflow_execution(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowRerunRequest,
) -> WorkflowRerunResponse:
    """Rerun a past run, reusing results of its successful actions."""
    response = await _rerun_workflow_execution(
        role, execution_id, params, dry_run=False
    )
    assert isinstance(response, WorkflowRerunResponse)
    return response


@router.post("/reset/bulk")
@require_scope("workflow:terminate")
async def bulk_reset_workflow_executions(
    role: WorkspaceActorRouteRole,
    params: WorkflowExecutionBulkResetRequest,
) -> WorkflowExecutionBulkResetResponse:
    service = await WorkflowExecutionsService.connect(role=role)
    results = await service.bulk_reset_workflow_executions(
        params.execution_ids,
        event_id=params.event_id,
        reason=params.reason,
        reapply_type=params.reapply_type,
    )
    return WorkflowExecutionBulkResetResponse(results=results)


async def _get_workflow_execution_response(
    role: WorkspaceActorRouteRole,
    execution_id: WorkflowExecutionID,
    session: AsyncDBSession,
) -> WorkflowExecutionRead:
    logger.debug("Getting workflow execution", execution_id=execution_id)
    service = await WorkflowExecutionsService.connect(role=role)
    execution = await service.get_execution(execution_id)
    if not execution:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow execution not found",
        )
    logger.debug("Getting workflow execution events", execution_id=execution.id)
    events = await service.list_workflow_execution_events(execution.id)
    return WorkflowExecutionRead(
        id=execution.id,
        run_id=execution.run_id,
        start_time=execution.start_time,
        execution_time=execution.execution_time,
        close_time=execution.close_time,
        status=execution.status,
        workflow_type=execution.workflow_type,
        task_queue=execution.task_queue,
        history_length=execution.history_length,
        events=events,
        trigger_type=get_trigger_type_from_search_attr(
            execution.typed_search_attributes, execution.id
        ),
        execution_type=get_execution_type_from_search_attr(
            execution.typed_search_attributes
        ),
    )


@workflow_router.get("/{workflow_id}/executions/{execution_id}")
@require_scope("workflow:read")
async def get_workflow_execution_by_workflow_id(
    role: WorkspaceActorRouteRole,
    workflow_id: AnyWorkflowIDPath,
    execution_id: WorkflowExecutionSuffixID,
    session: AsyncDBSession,
) -> WorkflowExecutionRead:
    """Get a workflow execution by workflow ID and execution suffix."""
    full_execution_id: WorkflowExecutionID = f"{workflow_id.short()}/{execution_id}"
    return await _get_workflow_execution_response(
        role=role,
        execution_id=full_execution_id,
        session=session,
    )


@router.get("/{execution_id}")
@require_scope("workflow:read")
async def get_workflow_execution(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    session: AsyncDBSession,
) -> WorkflowExecutionRead:
    """Get a workflow execution."""
    return await _get_workflow_execution_response(
        role=role,
        execution_id=execution_id,
        session=session,
    )


async def _record_run_view(
    *, role: Role, session: AsyncSession, execution_id: str
) -> None:
    """Record a deduped run view and its audit event; failures never fail the read."""
    try:
        wf_id, _ = exec_id_to_parts(execution_id)
        recorded = await WorkflowEventsService(session, role=role).record_run_viewed(
            wf_id, execution_id
        )
        if not recorded:
            return
        await session.commit()
    except Exception:
        await session.rollback()
        logger.exception("Failed to record run view", wf_exec_id=execution_id)
        return
    await emit_audit_event(
        resource_type="workflow_execution",
        action="read",
        data={"workflow_id": str(wf_id), "wf_exec_id": execution_id},
        role=role,
        session=session,
    )


@router.get("/{execution_id:path}/compact")
@require_scope("workflow:read")
async def get_workflow_execution_compact(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    session: AsyncDBSession,
    run_id: uuid.UUID | None = Query(
        default=None,
        description=(
            "Temporal run ID of the attempt to read after a reset. "
            "When omitted, reads the latest run of the execution."
        ),
    ),
    track_view: bool = Query(
        default=False, description="Record that the current user viewed this run."
    ),
) -> WorkflowExecutionReadCompact[Any, AgentOutput | Any, Any]:
    """Get a workflow execution."""
    selected_run_id = str(run_id) if run_id is not None else None
    service = await WorkflowExecutionsService.connect(role=role)
    execution = await service.get_execution(execution_id, run_id=selected_run_id)
    if not execution:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow execution not found",
        )
    if track_view:
        await _record_run_view(role=role, session=session, execution_id=execution_id)

    compact_events = await service.list_workflow_execution_events_compact(
        execution_id, run_id=selected_run_id
    )

    for event in compact_events:
        # Project AgentOutput to UIMessages only in the compact workflow execution view
        if event.session is not None and event.action_result is not None:
            logger.trace("Transforming AgentOutput to UIMessages")
            try:
                # Successful validation asserts this is an AgentOutput
                output = AgentOutput.model_validate(event.action_result)
                if output.message_history:
                    # Re-deserialize the message field for each ChatMessage.
                    # When data round-trips through Temporal, ChatMessage.message
                    # becomes a raw dict instead of a typed ClaudeSDKMessage.
                    # We need to re-validate it so convert_chat_messages_to_ui
                    # can use isinstance() checks on the message types.
                    for chat_msg in output.message_history:
                        if chat_msg.message is not None and isinstance(
                            chat_msg.message, dict
                        ):
                            chat_msg.message = ClaudeSDKMessageTA.validate_python(
                                chat_msg.message
                            )
                    event.session.events = (
                        tracecat.agent.adapter.vercel.convert_chat_messages_to_ui(
                            output.message_history
                        )
                    )
            except Exception as e:
                logger.error("Error transforming AgentOutput to UIMessages", error=e)

    return WorkflowExecutionReadCompact(
        id=execution.id,
        parent_wf_exec_id=execution.parent_id,
        run_id=execution.run_id,
        start_time=execution.start_time,
        execution_time=execution.execution_time,
        close_time=execution.close_time,
        status=execution.status,
        workflow_type=execution.workflow_type,
        task_queue=execution.task_queue,
        history_length=execution.history_length,
        events=compact_events,
        trigger_type=get_trigger_type_from_search_attr(
            execution.typed_search_attributes, execution.id
        ),
        execution_type=get_execution_type_from_search_attr(
            execution.typed_search_attributes
        ),
    )


@router.post("/{execution_id:path}/objects/download")
@require_scope("workflow:read")
async def get_workflow_execution_object_download(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowExecutionObjectRequest,
) -> WorkflowExecutionObjectDownloadResponse:
    """Generate a presigned download URL for a workflow execution result object."""
    if params.field != "action_result":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported field: {params.field}",
        )

    run_id = str(params.run_id) if params.run_id is not None else None
    service = await WorkflowExecutionsService.connect(role=role)
    execution = await service.get_execution(execution_id, run_id=run_id)
    if not execution:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow execution not found",
        )

    try:
        if params.collection_index is None:
            external = await service.get_external_action_result(
                execution_id,
                params.event_id,
                run_id=run_id,
            )
            return await _external_download_response(external, event_id=params.event_id)

        item = await service.get_collection_item_for_object_ops(
            execution_id,
            params.event_id,
            index=params.collection_index,
            run_id=run_id,
        )
        match item:
            case ExternalObject() as external:
                return await _external_download_response(
                    external, event_id=params.event_id
                )
            case InlineObject(data=data):
                return _inline_download_response(
                    data,
                    event_id=params.event_id,
                    collection_index=params.collection_index,
                )
            case CollectionObject() as collection:
                return _inline_download_response(
                    collection.model_dump(mode="json"),
                    event_id=params.event_id,
                    collection_index=params.collection_index,
                )
            case _:
                return _inline_download_response(
                    item,
                    event_id=params.event_id,
                    collection_index=params.collection_index,
                )
    except WorkflowExecutionResultNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except WorkflowExecutionResultMaskedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except IndexError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TypeError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


@router.post("/{execution_id:path}/objects/preview")
@require_scope("workflow:read")
async def get_workflow_execution_object_preview(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowExecutionObjectRequest,
) -> WorkflowExecutionObjectPreviewResponse:
    """Fetch a bounded text preview for a workflow execution result object."""
    if params.field != "action_result":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported field: {params.field}",
        )

    run_id = str(params.run_id) if params.run_id is not None else None
    service = await WorkflowExecutionsService.connect(role=role)
    execution = await service.get_execution(execution_id, run_id=run_id)
    if not execution:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow execution not found",
        )

    try:
        if params.collection_index is None:
            external = await service.get_external_action_result(
                execution_id,
                params.event_id,
                run_id=run_id,
            )
            return await _external_preview_response(external)

        item = await service.get_collection_item_for_object_ops(
            execution_id,
            params.event_id,
            index=params.collection_index,
            run_id=run_id,
        )
        match item:
            case ExternalObject() as external:
                return await _external_preview_response(external)
            case InlineObject(data=data):
                return _inline_preview_response(data)
            case CollectionObject() as collection:
                return _inline_preview_response(collection.model_dump(mode="json"))
            case _:
                return _inline_preview_response(item)
    except WorkflowExecutionResultNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except WorkflowExecutionResultMaskedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except IndexError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TypeError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


@router.post("/{execution_id:path}/objects/collection/page")
@require_scope("workflow:read")
async def get_workflow_execution_collection_page(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowExecutionCollectionPageRequest,
) -> WorkflowExecutionCollectionPageResponse:
    """Fetch a bounded page of collection item descriptors."""
    if params.field != "action_result":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported field: {params.field}",
        )

    run_id = str(params.run_id) if params.run_id is not None else None
    service = await WorkflowExecutionsService.connect(role=role)
    execution = await service.get_execution(execution_id, run_id=run_id)
    if not execution:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Workflow execution not found",
        )

    try:
        collection, page_items = await service.get_collection_page(
            execution_id,
            params.event_id,
            offset=params.offset,
            limit=params.limit,
            run_id=run_id,
        )
    except WorkflowExecutionResultNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    except WorkflowExecutionResultMaskedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except TypeError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e

    response_items: list[WorkflowExecutionCollectionPageItem] = []
    if collection.element_kind == "stored_object":
        for i, raw_item in enumerate(page_items, start=params.offset):
            try:
                stored = StoredObjectValidator.validate_python(raw_item)
            except ValidationError as e:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Collection item at index {i} is not a valid StoredObject"
                    ),
                ) from e
            response_items.append(
                WorkflowExecutionCollectionPageItem(
                    index=i,
                    kind=WorkflowExecutionCollectionPageItemKind.STORED_OBJECT_REF,
                    stored=stored,
                )
            )
    else:
        for i, value in enumerate(page_items, start=params.offset):
            serialized = serialize_object(value)
            preview_bytes = serialized[:COLLECTION_PAGE_PREVIEW_MAX_BYTES]
            preview_text, _ = _decode_preview_bytes(preview_bytes)
            response_items.append(
                WorkflowExecutionCollectionPageItem(
                    index=i,
                    kind=WorkflowExecutionCollectionPageItemKind.INLINE_VALUE,
                    value_preview=preview_text,
                    value_size_bytes=len(serialized),
                    truncated=len(serialized) > len(preview_bytes),
                )
            )

    next_offset = params.offset + len(page_items)
    if next_offset >= collection.count:
        next_offset = None

    return WorkflowExecutionCollectionPageResponse(
        collection=collection,
        offset=params.offset,
        limit=params.limit,
        next_offset=next_offset,
        items=response_items,
    )


def _annotate_execution_trace(
    role: Role, response: WorkflowExecutionCreateResponse
) -> None:
    """Correlate the request span with the execution it started and hand the
    caller a reference for opening that trace."""
    set_current_span_attributes(
        {
            "tracecat.organization.id": role.organization_id,
            "tracecat.workspace.id": role.workspace_id,
            "tracecat.workflow.id": response["wf_id"],
            "tracecat.workflow.execution.id": response["wf_exec_id"],
            "tracecat.trigger.type": TriggerType.MANUAL,
        }
    )
    if trace_id := current_trace_id():
        response["trace_id"] = trace_id


@router.post("")
@require_scope("workflow:execute")
async def create_workflow_execution(
    role: WorkspaceActorRouteRole,
    params: WorkflowExecutionCreate,
    session: AsyncDBSession,
) -> WorkflowExecutionCreateResponse:
    """Create and schedule a workflow execution."""
    # Get the dslinput from the workflow definition scoped to the caller's
    # workspace. The request body workflow_id is user-controlled, so a raw lookup
    # by workflow_id would allow one workspace to execute another's workflow.
    wf_id = WorkflowUUID.new(params.workflow_id)
    defn_service = WorkflowDefinitionsService(session, role=role)
    defn = await defn_service.get_definition_by_workflow_id(
        wf_id, load_relationships=False
    )
    if not defn:
        logger.error("Invalid workflow ID", workflow_id=wf_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Invalid workflow ID"
        )
    correlation_id: str | None = None
    task: CaseTask | None = None
    if params.case_task_id is not None:
        task = await session.scalar(
            select(CaseTask).where(
                CaseTask.workspace_id == role.workspace_id,
                CaseTask.id == params.case_task_id,
            )
        )
        if task is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Case task not found"
            )
        correlation_id = build_case_task_correlation_id(task.id)
    dsl_input = DSLInput(**defn.content)
    run_text = (
        await render_case_task_run_text(session, role, task)
        if task is not None
        else None
    )
    try:
        service = await WorkflowExecutionsService.connect(role=role)
        execution_id = None
        if (
            task is not None
            and task.response_action_id is not None
            and task.workflow_id == wf_id
        ):
            execution_id = await prepare_case_response_run(
                session, role, wf_id, task.case_id, task.response_action_id
            )
        response = service.create_workflow_execution_nowait(
            correlation_id=correlation_id,
            dsl=dsl_input,
            wf_id=wf_id,
            wf_exec_id=execution_id,
            payload=params.inputs,
            time_anchor=params.time_anchor,
            # For regular workflow executions, use the registry lock from the workflow definition
            registry_lock=(
                RegistryLock.model_validate(defn.registry_lock)
                if defn.registry_lock
                else None
            ),
        )
        _annotate_execution_trace(role, response)
        if task is not None:
            await record_case_task_run(session, task, response["wf_exec_id"], run_text)
        return response
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "type": "TracecatValidationError",
                "message": str(e),
                "detail": e.detail,
            },
        ) from e


@router.post("/draft")
@require_scope("workflow:execute")
async def create_draft_workflow_execution(
    role: WorkspaceUserRouteRole,
    params: WorkflowExecutionCreate,
    session: AsyncDBSession,
) -> WorkflowExecutionCreateResponse:
    """Create and schedule a draft workflow execution.

    Draft executions run the current draft workflow graph (not the committed definition).
    Child workflows using aliases will resolve to the latest draft aliases, not committed aliases.
    """

    service = await WorkflowExecutionsService.connect(role=role)
    wf_id = WorkflowUUID.new(params.workflow_id)

    # Build DSL from the draft workflow, not from committed definition
    async with WorkflowsManagementService.with_session(role=role) as mgmt_service:
        workflow = await mgmt_service.get_workflow(wf_id)
        if not workflow:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Workflow not found"
            )
        try:
            dsl_input = await mgmt_service.build_dsl_from_workflow(workflow)
            fixed_action_results = await mgmt_service.locked_action_results(
                wf_id, dsl_input
            )
        except TracecatValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "type": "TracecatValidationError",
                    "message": str(e),
                    "detail": e.detail,
                },
            ) from e
        except ValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "type": "ValidationError",
                    "message": str(e),
                    "detail": e.errors(),
                },
            ) from e

    # Run the same tiered DSL validator used at commit time.
    if val_errors := await validate_dsl(session=session, dsl=dsl_input, role=role):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "type": "TracecatValidationError",
                "message": f"Workflow validation failed with {len(val_errors)} error(s)",
                "detail": [err.root.model_dump(mode="json") for err in val_errors],
            },
        )

    try:
        response = service.create_draft_workflow_execution_nowait(
            dsl=dsl_input,
            wf_id=wf_id,
            payload=params.inputs,
            time_anchor=params.time_anchor,
            # For draft workflow executions, pass None to dynamically resolve the registry lock
            fixed_action_results=fixed_action_results,
        )
        _annotate_execution_trace(role, response)
        return response
    except TracecatValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "type": "TracecatValidationError",
                "message": str(e),
                "detail": e.detail,
            },
        ) from e


@router.post(
    "/{execution_id}/cancel",
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("workflow:terminate")
async def cancel_workflow_execution(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
) -> None:
    """Get a workflow execution."""
    service = await WorkflowExecutionsService.connect(role=role)
    try:
        await service.cancel_workflow_execution(execution_id)
    except WorkflowExecutionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e


@router.post(
    "/{execution_id}/terminate",
    status_code=status.HTTP_204_NO_CONTENT,
)
@require_scope("workflow:terminate")
async def terminate_workflow_execution(
    role: WorkspaceActorRouteRole,
    execution_id: UnquotedExecutionID,
    params: WorkflowExecutionTerminate,
) -> None:
    """Get a workflow execution."""
    service = await WorkflowExecutionsService.connect(role=role)
    try:
        await service.terminate_workflow_execution(execution_id, reason=params.reason)
    except WorkflowExecutionNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
