import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any, Literal, TypeGuard

import orjson
import temporalio.api.common.v1
from pydantic import BaseModel, TypeAdapter, ValidationError
from temporalio.api.enums.v1 import EventType
from temporalio.api.history.v1 import HistoryEvent

from tracecat.admission.types import NotAdmitted, parse_not_admitted
from tracecat.dsl.action import DSLActivities
from tracecat.executor.activities import ExecutorActivities
from tracecat.executor.outcomes import (
    PendingResultPersistence,
    parse_pending_result_persistence,
)
from tracecat.identifiers import ScheduleUUID, UserID, WorkflowID, WorkspaceID
from tracecat.logger import logger
from tracecat.storage.object import (
    CollectionObject,
    ExternalObject,
    InlineObject,
    StoredObject,
)
from tracecat.temporal.codec import TemporalPayloadCodecError, decode_payloads
from tracecat.workflow.executions.correlation import CorrelationKind
from tracecat.workflow.executions.enums import (
    TEMPORAL_SCHEDULED_BY_ID,
    ExecutionType,
    TemporalSearchAttr,
    TriggerType,
    WorkflowEventType,
    WorkflowExecutionStatusLiteral,
)

SCHEDULED_EVENT_TYPES = (
    EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
    EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED,
)

_WORKFLOW_EXECUTION_STATUS_TO_TEMPORAL_VALUE: dict[
    WorkflowExecutionStatusLiteral, str
] = {
    "RUNNING": "Running",
    "COMPLETED": "Completed",
    "FAILED": "Failed",
    "CANCELED": "Canceled",
    "TERMINATED": "Terminated",
    "CONTINUED_AS_NEW": "ContinuedAsNew",
    "TIMED_OUT": "TimedOut",
}

START_EVENT_TYPES = (
    EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED,  # This is both a start and a scheduled event
)

CLOSE_EVENT_TYPES = (
    EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED,
)

ERROR_EVENT_TYPES = (
    EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_REJECTED,
)

HISTORY_TO_WF_EVENT_TYPE = {
    # Activity Task
    EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED: WorkflowEventType.ACTIVITY_TASK_SCHEDULED,
    EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED: WorkflowEventType.ACTIVITY_TASK_STARTED,
    EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED: WorkflowEventType.ACTIVITY_TASK_COMPLETED,
    EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED: WorkflowEventType.ACTIVITY_TASK_FAILED,
    EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT: WorkflowEventType.ACTIVITY_TASK_TIMED_OUT,
    EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED: WorkflowEventType.ACTIVITY_TASK_CANCELED,
    # Child Workflow
    EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED: WorkflowEventType.START_CHILD_WORKFLOW_EXECUTION_INITIATED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED: WorkflowEventType.CHILD_WORKFLOW_EXECUTION_STARTED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED: WorkflowEventType.CHILD_WORKFLOW_EXECUTION_COMPLETED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED: WorkflowEventType.CHILD_WORKFLOW_EXECUTION_FAILED,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_TIMED_OUT: WorkflowEventType.CHILD_WORKFLOW_EXECUTION_TIMED_OUT,
    EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_CANCELED: WorkflowEventType.CHILD_WORKFLOW_EXECUTION_CANCELED,
    # Workflow
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED: WorkflowEventType.WORKFLOW_EXECUTION_STARTED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED: WorkflowEventType.WORKFLOW_EXECUTION_COMPLETED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED: WorkflowEventType.WORKFLOW_EXECUTION_FAILED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED: WorkflowEventType.WORKFLOW_EXECUTION_TERMINATED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCELED: WorkflowEventType.WORKFLOW_EXECUTION_CANCELED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW: WorkflowEventType.WORKFLOW_EXECUTION_CONTINUED_AS_NEW,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TIMED_OUT: WorkflowEventType.WORKFLOW_EXECUTION_TIMED_OUT,
    # Workflow Update
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_ACCEPTED: WorkflowEventType.WORKFLOW_EXECUTION_UPDATE_ACCEPTED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED: WorkflowEventType.WORKFLOW_EXECUTION_UPDATE_COMPLETED,
    EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_REJECTED: WorkflowEventType.WORKFLOW_EXECUTION_UPDATE_REJECTED,
}


# Activities that use action schemas (allowlist approach)
# These activities can be associated with action_ref in event history
# - execute_action_activity and noop_gather_action_activity use RunActionInput
# - noop_loop_start_activity and noop_loop_end_activity use RunActionInput
# - handle_scatter_input_activity uses ScatterActionInput
ACTION_ACTIVITIES = {
    ExecutorActivities.execute_action_activity.__name__,
    DSLActivities.noop_gather_action_activity.__name__,
    DSLActivities.noop_loop_start_activity.__name__,
    DSLActivities.noop_loop_end_activity.__name__,
    DSLActivities.handle_scatter_input_activity.__name__,
}


class UnreadableTemporalPayload(BaseModel):
    """Structured placeholder for Temporal payloads that cannot be decoded."""

    error: Literal["unreadable_temporal_payload"] = "unreadable_temporal_payload"
    error_type: str
    encoding: str
    payload_size_bytes: int


def is_unreadable_temporal_payload(
    value: Any,
) -> TypeGuard[UnreadableTemporalPayload]:
    return isinstance(value, UnreadableTemporalPayload)


def is_scheduled_event(event: HistoryEvent) -> bool:
    return event.event_type in SCHEDULED_EVENT_TYPES


def is_start_event(event: HistoryEvent) -> bool:
    return event.event_type in START_EVENT_TYPES


def is_close_event(event: HistoryEvent) -> bool:
    return event.event_type in CLOSE_EVENT_TYPES


def is_error_event(event: HistoryEvent) -> bool:
    return event.event_type in ERROR_EVENT_TYPES


def is_action_activity(activity_name: str) -> bool:
    """Check if the activity uses RunActionInput schema."""
    return activity_name in ACTION_ACTIVITIES


async def unwrap_action_result(task_result: StoredObject) -> Any:
    """Unwrap TaskResult and materialize StoredObject for display.

    With uniform envelope design, action results in Temporal history are stored as:
    TaskResult(result=StoredObject, result_typename=..., error=..., ...)

    This function extracts the actual data for UI display:
    - Validates StoredObject using TypeAdapter with discriminated union
    - For InlineObject: extracts 'data' directly
    - For ExternalObject: returns metadata for deferred retrieval
    - For CollectionObject: returns metadata (don't materialize huge collections)

    Returns the original value unchanged if it doesn't match TaskResult structure.
    """

    match task_result:
        case InlineObject(data=data):
            return data

        case ExternalObject():
            return task_result

        case CollectionObject():
            return task_result


_stored_object_validator: TypeAdapter[StoredObject] = TypeAdapter(StoredObject)


async def get_result(
    event: HistoryEvent,
    *,
    detect_not_admitted: bool = False,
    detect_pending_persistence: bool = False,
) -> Any:
    """Extract and unwrap result from a completed workflow history event.

    For activity completions, this unwraps TaskResult/StoredObject to return
    the raw result data for UI display. Falls back to raw result for backward
    compatibility with pre-TaskResult workflow history.

    Args:
        event: A completed event.
        detect_not_admitted: Return a ``NotAdmitted`` when the executor did
            not admit the attempt. Pass it only for ``execute_action_activity`` completions
            (see ``schedules_executor_action``): other activities can return
            user-shaped values.
        detect_pending_persistence: Return a ``PendingResultPersistence`` when
            ``execute_action_activity`` deferred result persistence inline. Pass
            it only for ``execute_action_activity`` completions.
    """
    match event.event_type:
        case EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED:
            payload = event.workflow_execution_completed_event_attributes.result
        case EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            payload = event.activity_task_completed_event_attributes.result
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED:
            payload = event.child_workflow_execution_completed_event_attributes.result
        case EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED:
            payload = event.workflow_execution_update_completed_event_attributes.outcome.success
        case _:
            raise ValueError("Event is not a completed event")

    result = await extract_first(payload)
    # Checked before unwrapping, so an action whose own output looks like an
    # executor control outcome is never mistaken for one.
    if detect_not_admitted and (not_admitted := parse_not_admitted(result)) is not None:
        return not_admitted
    if (
        detect_pending_persistence
        and (pending := parse_pending_result_persistence(result)) is not None
    ):
        return pending
    return await _unwrap_result(result)


EXECUTOR_ACTION_ACTIVITY = ExecutorActivities.execute_action_activity.__name__
"""The only activity whose result can be an executor's control outcome."""

PERSIST_ACTION_RESULT_ACTIVITY = (
    ExecutorActivities.persist_action_result_activity.__name__
)
"""Write-only activity that persists an inline ``PendingResultPersistence`` result."""


def schedules_executor_action(event: HistoryEvent) -> bool:
    """Whether a history event schedules ``execute_action_activity``.

    Control outcomes count only for these: other activities (an expression
    evaluation, say) can return arbitrary user-shaped values.
    """
    return (
        event.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == EXECUTOR_ACTION_ACTIVITY
    )


def schedules_persist_action_result(event: HistoryEvent) -> bool:
    """Whether a history event schedules ``persist_action_result_activity``."""
    return (
        event.event_type is EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == PERSIST_ACTION_RESULT_ACTIVITY
    )


async def get_persist_action_result_key(event: HistoryEvent) -> str | None:
    """Extract the storage key from a scheduled ``persist_action_result_activity`` event."""
    if not schedules_persist_action_result(event):
        return None
    payload = await extract_first(event.activity_task_scheduled_event_attributes.input)
    if isinstance(payload, dict) and isinstance(key := payload.get("key"), str):
        return key
    return None


async def get_not_admitted(event: HistoryEvent) -> NotAdmitted | None:
    """The executor's not-admitted answer in a completed activity, if it is one."""
    if event.event_type is not EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
        return None
    result = await extract_first(event.activity_task_completed_event_attributes.result)
    return parse_not_admitted(result)


async def get_pending_result_persistence(
    event: HistoryEvent,
) -> PendingResultPersistence | None:
    """The executor's deferred-persistence outcome in a completed activity, if it is one."""
    if event.event_type is not EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
        return None
    result = await extract_first(event.activity_task_completed_event_attributes.result)
    return parse_pending_result_persistence(result)


async def _unwrap_result(result: Any) -> Any:
    # Try to unwrap TaskResult/StoredObject for display
    # Fall back to raw result for backward compatibility
    logger.debug("Unwrapping result", result=result, type=type(result).__name__)
    try:
        task_result = _stored_object_validator.validate_python(result)
        return await unwrap_action_result(task_result)
    except ValidationError:
        # Pre-TaskResult format or non-action result - return as-is
        return result


async def get_stored_result(event: HistoryEvent) -> StoredObject | None:
    """Extract StoredObject from a completed workflow history event.

    Returns None when the event result cannot be validated as StoredObject
    (e.g. pre-uniform-envelope history entries).
    """
    match event.event_type:
        case EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED:
            payload = event.workflow_execution_completed_event_attributes.result
        case EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            payload = event.activity_task_completed_event_attributes.result
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED:
            payload = event.child_workflow_execution_completed_event_attributes.result
        case EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED:
            payload = event.workflow_execution_update_completed_event_attributes.outcome.success
        case _:
            raise ValueError("Event is not a completed event")

    result = await extract_first(payload)
    try:
        return _stored_object_validator.validate_python(result)
    except ValidationError:
        return None


def get_source_event_id(event: HistoryEvent) -> int | None:
    match event.event_type:
        case EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED:
            return event.activity_task_started_event_attributes.scheduled_event_id
        case EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED:
            return event.activity_task_completed_event_attributes.scheduled_event_id
        case EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED:
            return event.activity_task_failed_event_attributes.scheduled_event_id
        case EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT:
            return event.activity_task_timed_out_event_attributes.scheduled_event_id
        case EventType.EVENT_TYPE_ACTIVITY_TASK_CANCELED:
            return event.activity_task_canceled_event_attributes.scheduled_event_id
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED:
            return event.child_workflow_execution_started_event_attributes.initiated_event_id
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_CANCELED:
            return event.child_workflow_execution_canceled_event_attributes.initiated_event_id
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_COMPLETED:
            return event.child_workflow_execution_completed_event_attributes.initiated_event_id
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED:
            return event.child_workflow_execution_failed_event_attributes.initiated_event_id
        case EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_TIMED_OUT:
            return event.child_workflow_execution_timed_out_event_attributes.initiated_event_id
        case EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED:
            return event.workflow_execution_update_completed_event_attributes.accepted_event_id
        case _:
            return None


async def extract_payload(
    payload: temporalio.api.common.v1.Payloads, index: int = 0
) -> Any:
    """Extract the first payload from a workflow history event."""
    payload_obj = payload.payloads[index]
    try:
        payload_obj = (await decode_payloads([payload_obj]))[0]
    except TemporalPayloadCodecError as e:
        encoding = payload_obj.metadata.get("encoding", b"").decode(
            "utf-8", errors="replace"
        )
        logger.warning(
            "Failed to decode Temporal payload; returning unreadable payload sentinel",
            error=type(e).__name__,
            encoding=encoding,
            payload_size_bytes=len(payload_obj.data),
        )
        return UnreadableTemporalPayload(
            error_type=type(e).__name__,
            encoding=encoding,
            payload_size_bytes=len(payload_obj.data),
        )

    encoding = payload_obj.metadata.get("encoding", b"").decode(
        "utf-8", errors="replace"
    )
    # Temporal's NullPayloadConverter encodes `None` as binary/null with no data.
    if encoding == "binary/null":
        logger.debug("Decoded binary/null payload; returning None")
        return None

    raw_data = payload_obj.data
    # Empty payload bytes should round-trip to Python None, not an empty string
    if not raw_data:
        logger.debug("Decoded payload is empty; returning None")
        return None
    try:
        return orjson.loads(raw_data)
    except orjson.JSONDecodeError as e:
        logger.debug(
            "Failed to decode JSON data, attemping to decode as string",
            raw_data=raw_data,
            e=e,
        )

    try:
        text = raw_data.decode()
        if text.strip() == "" or text.strip().lower() == "null":
            return None
        return text
    except UnicodeDecodeError:
        logger.debug("Failed to decode data as string, returning raw bytes")
        return raw_data


async def extract_first(input_or_result: temporalio.api.common.v1.Payloads) -> Any:
    """Extract the first payload from a workflow history event."""
    return await extract_payload(input_or_result, index=0)


def build_query(
    workspace_id: WorkspaceID,
    workflow_id: WorkflowID | None = None,
    trigger_types: set[TriggerType] | None = None,
    triggered_by_user_id: UserID | None = None,
    statuses: Collection[str] | None = None,
    status_mode: Literal["include", "exclude"] = "include",
    execution_types: Collection[ExecutionType] | None = None,
    exclude_workflow_types: Collection[str] | None = None,
    start_time_from: datetime | None = None,
    start_time_to: datetime | None = None,
    close_time_from: datetime | None = None,
    close_time_to: datetime | None = None,
    duration_gte_seconds: int | None = None,
    duration_lte_seconds: int | None = None,
    correlation_id: str | None = None,
    correlation_kind: CorrelationKind | None = None,
    trigger_id: uuid.UUID | None = None,
    scheduled_by: ScheduleUUID | None = None,
    workflow_types: Collection[str] | None = None,
    _include_legacy: bool = True,
) -> str:
    query = []

    def _format_temporal_datetime(value: datetime) -> str:
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    query.append(f"{TemporalSearchAttr.WORKSPACE_ID.value} = '{workspace_id}'")
    if workflow_id:
        short_id = workflow_id.short()
        wf_id_query = f"WorkflowId STARTS_WITH '{short_id}'"
        if _include_legacy:
            # NOTE(COMPAT): Include legacy workflow ID for backwards compatibility
            legacy_wf_id = workflow_id.to_legacy()
            wf_id_query += f" OR WorkflowId STARTS_WITH '{legacy_wf_id}'"
        query.append(f"({wf_id_query})")
    if trigger_types:
        trigger_type_query = [
            f"({TemporalSearchAttr.TRIGGER_TYPE.value} = '{trigger_type.value}')"
            for trigger_type in sorted(trigger_types, key=lambda value: value.value)
        ]
        if trigger_type_query:
            query.append(f"({' OR '.join(trigger_type_query)})")

    if triggered_by_user_id is not None:
        query.append(
            f"{TemporalSearchAttr.TRIGGERED_BY_USER_ID.value} = '{str(triggered_by_user_id)}'"
        )

    if statuses:
        temporal_status_values = [
            _WORKFLOW_EXECUTION_STATUS_TO_TEMPORAL_VALUE[status_name]
            for status_name in sorted(statuses)
            if status_name in _WORKFLOW_EXECUTION_STATUS_TO_TEMPORAL_VALUE
        ]
        if temporal_status_values:
            if status_mode == "exclude":
                status_comparator = "!="
                status_joiner = " AND "
            else:
                status_comparator = "="
                status_joiner = " OR "
            status_query = status_joiner.join(
                [
                    f"ExecutionStatus {status_comparator} '{status_value}'"
                    for status_value in temporal_status_values
                ]
            )
            query.append(f"({status_query})")

    if execution_types:
        execution_type_clauses = [
            f"{TemporalSearchAttr.EXECUTION_TYPE.value} = '{execution_type.value}'"
            for execution_type in sorted(execution_types, key=lambda value: value.value)
        ]
        # Backward compatibility: older published runs may not have
        # TracecatExecutionType indexed at all.
        if (
            ExecutionType.PUBLISHED in execution_types
            and ExecutionType.DRAFT not in execution_types
        ):
            execution_type_clauses.append(
                f"{TemporalSearchAttr.EXECUTION_TYPE.value} IS NULL"
            )
        execution_type_query = " OR ".join(execution_type_clauses)
        if execution_type_query:
            query.append(f"({execution_type_query})")

    if correlation_id is not None:
        if "'" in correlation_id or "\\" in correlation_id:
            raise ValueError("Invalid correlation ID")
        query.append(f"{TemporalSearchAttr.CORRELATION_ID.value} = '{correlation_id}'")

    if correlation_kind is not None:
        # Correlation IDs read `<kind>:<value>`.
        query.append(
            f"{TemporalSearchAttr.CORRELATION_ID.value} "
            f"STARTS_WITH '{correlation_kind}:'"
        )

    trigger_clause = (
        f"{TemporalSearchAttr.TRIGGER_ID.value} = '{trigger_id}'"
        if trigger_id is not None
        else None
    )
    # The schedule's Temporal ID, as the schedules bridge creates it.
    scheduled_clause = (
        f"{TEMPORAL_SCHEDULED_BY_ID.name} = '{scheduled_by.to_legacy()}'"
        if scheduled_by is not None
        else None
    )
    if trigger_clause and scheduled_clause:
        # A schedule's runs: started by its action, or by the starter
        # workflow on its trigger's behalf.
        query.append(f"({scheduled_clause} OR {trigger_clause})")
    elif trigger_clause:
        query.append(trigger_clause)
    elif scheduled_clause:
        query.append(scheduled_clause)

    if workflow_types:
        if any("'" in t or "\\" in t for t in workflow_types):
            raise ValueError("Invalid workflow type")
        include_type_query = " OR ".join(
            f"WorkflowType = '{workflow_type}'"
            for workflow_type in sorted(workflow_types)
        )
        query.append(f"({include_type_query})")

    if exclude_workflow_types:
        workflow_type_query = " AND ".join(
            [
                f"WorkflowType != '{workflow_type}'"
                for workflow_type in sorted(exclude_workflow_types)
            ]
        )
        if workflow_type_query:
            query.append(f"({workflow_type_query})")

    if start_time_from is not None:
        query.append(f"StartTime >= '{_format_temporal_datetime(start_time_from)}'")
    if start_time_to is not None:
        query.append(f"StartTime <= '{_format_temporal_datetime(start_time_to)}'")
    if close_time_from is not None:
        query.append(f"CloseTime >= '{_format_temporal_datetime(close_time_from)}'")
    if close_time_to is not None:
        query.append(f"CloseTime <= '{_format_temporal_datetime(close_time_to)}'")

    if duration_gte_seconds is not None:
        query.append(f"ExecutionDuration >= '{duration_gte_seconds}s'")
    if duration_lte_seconds is not None:
        query.append(f"ExecutionDuration <= '{duration_lte_seconds}s'")

    return " AND ".join(query)
