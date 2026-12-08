from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import (
    Annotated,
    Any,
    Literal,
    NotRequired,
    TypedDict,
    cast,
)

import temporalio.api.common.v1
import temporalio.api.enums.v1
import temporalio.api.history.v1
from google.protobuf.json_format import MessageToDict
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    PrivateAttr,
    model_validator,
)
from temporalio.api.failure.v1 import Failure
from temporalio.client import WorkflowExecution, WorkflowExecutionStatus
from tracecat_ee.agent.types import AgentWorkflowID
from tracecat_ee.agent.workflows.durable import AgentWorkflowArgs

from tracecat.agent.workflow_turns.schemas import WorkflowAgentTurnInput
from tracecat.auth.types import Role
from tracecat.dsl._converter import get_data_converter
from tracecat.dsl.action import ScatterActionInput
from tracecat.dsl.common import (
    AgentActionMemo,
    ChildWorkflowMemo,
    DSLRunArgs,
    get_execution_type_from_search_attr,
    get_trigger_type_from_search_attr,
)
from tracecat.dsl.enums import JoinStrategy, PlatformAction, WaitStrategy
from tracecat.dsl.schemas import (
    ROOT_STREAM,
    ActionRetryPolicy,
    RunActionInput,
    StreamID,
    TriggerInputs,
)
from tracecat.identifiers import WorkflowExecutionID, WorkflowID
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowUUID
from tracecat.logger import logger
from tracecat.sessions import Session
from tracecat.storage.object import CollectionObject, StoredObject
from tracecat.workflow.executions.common import (
    HISTORY_TO_WF_EVENT_TYPE,
    UnreadableTemporalPayload,
    extract_first,
    is_action_activity,
    is_unreadable_temporal_payload,
)
from tracecat.workflow.executions.enums import (
    ExecutionType,
    TriggerType,
    WorkflowEventType,
    WorkflowExecutionEventStatus,
    WorkflowExecutionStatusLiteral,
)
from tracecat.workflow.management.schemas import GetWorkflowDefinitionActivityInputs

_ERROR_MESSAGE_MAX_LENGTH = 2048
_SENSITIVE_ERROR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"),
        r"\1 [REDACTED]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret)=([^&\s]+)"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(r"(?i)(authorization:\s*(?:basic|bearer)\s+)[^\s,;]+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)(://[^/\s:@]+:)([^@\s/]+)@"),
        r"\1[REDACTED]@",
    ),
)

DEFAULT_CHILD_WORKFLOW_ACTION_REF = "Unknown Child Workflow"
DEFAULT_AGENT_ACTION_REF = "unknown_agent_action"


async def _child_workflow_memo_from_temporal_or_default(
    memo: temporalio.api.common.v1.Memo,
) -> ChildWorkflowMemo:
    try:
        return await ChildWorkflowMemo.from_temporal(memo)
    except Exception as e:
        logger.warning("Error parsing child workflow memo", error=e)
        return ChildWorkflowMemo(
            action_ref=DEFAULT_CHILD_WORKFLOW_ACTION_REF,
            mask_output=True,
        )


async def _agent_action_memo_from_temporal_or_default(
    memo: temporalio.api.common.v1.Memo,
) -> AgentActionMemo:
    try:
        return await AgentActionMemo.from_temporal(memo)
    except Exception as e:
        logger.warning("Error parsing agent action memo", error=e)
        return AgentActionMemo(
            action_ref=DEFAULT_AGENT_ACTION_REF,
            mask_output=True,
        )


class WorkflowExecutionBase(BaseModel):
    id: str = Field(..., description="The ID of the workflow execution")
    run_id: str = Field(..., description="The run ID of the workflow execution")
    start_time: datetime = Field(
        ..., description="The start time of the workflow execution"
    )
    execution_time: datetime | None = Field(
        None, description="When this workflow run started or should start."
    )
    close_time: datetime | None = Field(
        None, description="When the workflow was closed if closed."
    )
    status: Annotated[
        WorkflowExecutionStatus | None,
        PlainSerializer(
            lambda x: x.name if x else None,
            return_type=WorkflowExecutionStatusLiteral,
            when_used="always",
        ),
    ]

    workflow_type: str
    task_queue: str
    history_length: int = Field(..., description="Number of events in the history")
    parent_wf_exec_id: WorkflowExecutionID | None = None
    trigger_type: TriggerType
    execution_type: ExecutionType = Field(
        default=ExecutionType.PUBLISHED,
        description="Execution type (draft or published). Draft uses the draft workflow graph.",
    )


class WorkflowExecutionReadMinimal(WorkflowExecutionBase):
    @staticmethod
    def from_dataclass(execution: WorkflowExecution) -> WorkflowExecutionReadMinimal:
        return WorkflowExecutionReadMinimal(
            id=execution.id,
            run_id=execution.run_id,
            start_time=execution.start_time,
            execution_time=execution.execution_time,
            close_time=execution.close_time,
            status=execution.status,
            workflow_type=execution.workflow_type,
            task_queue=execution.task_queue,
            history_length=execution.history_length,
            parent_wf_exec_id=execution.parent_id,
            trigger_type=get_trigger_type_from_search_attr(
                execution.typed_search_attributes, execution.id
            ),
            execution_type=get_execution_type_from_search_attr(
                execution.typed_search_attributes
            ),
        )


class WorkflowRunReadMinimal(WorkflowExecutionReadMinimal):
    workflow_id: str | None = Field(
        default=None,
        description=(
            "Short workflow ID parsed from workflow execution ID. Null for a "
            "run of a response action that runs a registry action."
        ),
    )
    workflow_title: str | None = Field(
        default=None,
        description=(
            "Workflow title from workspace metadata when available, or the "
            "title of the registry action a response action ran."
        ),
    )
    workflow_alias: str | None = Field(
        default=None,
        description=(
            "Workflow alias from workspace metadata or execution search attributes."
        ),
    )
    case_task_title: str | None = Field(
        default=None,
        description=(
            "Title of the case type task as it read when this run started. Set "
            "when filtering by `case_task_id` on a task that comes from a case type."
        ),
    )
    case_task_description: str | None = Field(
        default=None,
        description="Description of the case type task as it read when this run started.",
    )
    revertible: bool = Field(
        default=False,
        description=(
            "Whether the run can be reverted: it completed, its response "
            "action has a revert, it has no running or successful revert, and "
            "it is not itself a revert or a check."
        ),
    )
    response_action_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The response action this is a run, a revert or a check of. Start "
            "a check of a checkable run on it."
        ),
    )
    checkable: bool = Field(
        default=False,
        description=(
            "Whether the run can be checked: it completed, its response "
            "action has a check, and it is not itself a revert or a check. "
            "The check reads its inputs from `TRIGGER` and what it returned "
            "from `RUN.result`."
        ),
    )
    reverted_by_wf_exec_id: str | None = Field(
        default=None, description="The run that reverts this run."
    )
    reverts_wf_exec_id: str | None = Field(
        default=None, description="The run this run reverts."
    )
    reverts_run_id: str | None = Field(
        default=None,
        description=(
            "The Temporal run ID of the run this run reverts. A reset run "
            "keeps its execution ID and gets a new run ID."
        ),
    )
    check: bool = Field(
        default=False,
        description="Whether the run checks a run of a response action.",
    )
    agent_name: str | None = Field(
        default=None,
        description=(
            "Name of the agent the run ran, when a response action ran, "
            "reverted or checked with an agent."
        ),
    )
    agent_preset_id: uuid.UUID | None = Field(
        default=None, description="ID of the agent the run ran."
    )
    agent_session_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The session the agent ran in. Null until the agent starts. The "
            "session holds the agent's messages, tool calls and approval "
            "requests."
        ),
    )
    awaiting_approval: bool = Field(
        default=False,
        description=(
            "Whether the agent waits for a tool call to be approved in its session."
        ),
    )

    @staticmethod
    def from_dataclass(
        execution: WorkflowExecution,
        *,
        workflow_id: str | None = None,
        workflow_title: str | None = None,
        workflow_alias: str | None = None,
    ) -> WorkflowRunReadMinimal:
        base = WorkflowExecutionReadMinimal.from_dataclass(execution)
        return WorkflowRunReadMinimal(
            id=base.id,
            run_id=base.run_id,
            start_time=base.start_time,
            execution_time=base.execution_time,
            close_time=base.close_time,
            status=base.status,
            workflow_type=base.workflow_type,
            task_queue=base.task_queue,
            history_length=base.history_length,
            parent_wf_exec_id=base.parent_wf_exec_id,
            trigger_type=base.trigger_type,
            execution_type=base.execution_type,
            workflow_id=workflow_id,
            workflow_title=workflow_title,
            workflow_alias=workflow_alias,
        )


class WorkflowExecutionRead(WorkflowExecutionBase):
    events: list[WorkflowExecutionEvent] = Field(
        ..., description="The events in the workflow execution"
    )


class WorkflowExecutionReadCompact[TInput: Any, TResult: Any, TSessionEvent: Any](
    WorkflowExecutionBase
):
    events: list[WorkflowExecutionEventCompact[TInput, TResult, TSessionEvent]] = Field(
        ..., description="Compact events in the workflow execution"
    )


class WorkflowExecutionObjectField(StrEnum):
    ACTION_RESULT = "action_result"


class WorkflowExecutionObjectRequest(BaseModel):
    event_id: int = Field(..., ge=1, description="Temporal history event ID")
    run_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Temporal run ID of the attempt to read after a reset. "
            "When omitted, reads the latest run of the execution."
        ),
    )
    field: WorkflowExecutionObjectField = Field(
        default=WorkflowExecutionObjectField.ACTION_RESULT
    )
    collection_index: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Optional index into a CollectionObject result. "
            "When omitted, operates on the top-level object result."
        ),
    )


class WorkflowExecutionCollectionPageRequest(BaseModel):
    event_id: int = Field(..., ge=1, description="Temporal history event ID")
    run_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Temporal run ID of the attempt to read after a reset. "
            "When omitted, reads the latest run of the execution."
        ),
    )
    field: WorkflowExecutionObjectField = Field(
        default=WorkflowExecutionObjectField.ACTION_RESULT
    )
    offset: int = Field(default=0, ge=0, description="Page start index (0-indexed)")
    limit: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Maximum number of items to return",
    )


class WorkflowExecutionCollectionPageItemKind(StrEnum):
    STORED_OBJECT_REF = "stored_object_ref"
    INLINE_VALUE = "inline_value"


class WorkflowExecutionCollectionPageItem(BaseModel):
    index: int = Field(..., ge=0, description="Collection index for this item")
    kind: WorkflowExecutionCollectionPageItemKind = Field(
        ..., description="Descriptor type for this collection page item"
    )
    stored: StoredObject | None = Field(
        default=None,
        description="StoredObject descriptor when kind is stored_object_ref",
    )
    value_preview: str | None = Field(
        default=None,
        description="UTF-8 preview of serialized inline value when kind is inline_value",
    )
    value_size_bytes: int | None = Field(
        default=None,
        ge=0,
        description="Serialized inline value size in bytes when kind is inline_value",
    )
    truncated: bool = Field(
        default=False,
        description="Whether value_preview was truncated",
    )

    @model_validator(mode="after")
    def validate_kind_fields(self) -> WorkflowExecutionCollectionPageItem:
        if self.kind == WorkflowExecutionCollectionPageItemKind.STORED_OBJECT_REF:
            if self.stored is None:
                raise ValueError(
                    "`stored` is required when kind is `stored_object_ref`"
                )
            if self.value_preview is not None or self.value_size_bytes is not None:
                raise ValueError(
                    "`value_preview` and `value_size_bytes` must be omitted when kind is `stored_object_ref`"
                )
            return self

        if self.stored is not None:
            raise ValueError("`stored` must be omitted when kind is `inline_value`")
        if self.value_preview is None or self.value_size_bytes is None:
            raise ValueError(
                "`value_preview` and `value_size_bytes` are required when kind is `inline_value`"
            )
        return self


class WorkflowExecutionCollectionPageResponse(BaseModel):
    collection: CollectionObject = Field(
        ..., description="Collection metadata for the requested result"
    )
    offset: int = Field(..., ge=0, description="Requested page offset")
    limit: int = Field(..., ge=1, description="Requested page size")
    next_offset: int | None = Field(
        default=None,
        ge=0,
        description="Offset to use for next page, or null if no more items",
    )
    items: list[WorkflowExecutionCollectionPageItem] = Field(
        default_factory=list,
        description="Collection page descriptors",
    )


class WorkflowExecutionObjectDownloadResponse(BaseModel):
    download_url: str = Field(..., description="Pre-signed download URL")
    file_name: str = Field(..., description="Suggested file name")
    content_type: str = Field(..., description="MIME type of the object")
    size_bytes: int = Field(..., ge=0, description="Object size in bytes")
    expires_in_seconds: int = Field(
        ..., ge=1, description="Presigned URL expiry in seconds"
    )


class WorkflowExecutionObjectPreviewResponse(BaseModel):
    content: str = Field(..., description="Preview text content")
    content_type: str = Field(..., description="MIME type of the object")
    size_bytes: int = Field(..., ge=0, description="Total object size in bytes")
    preview_bytes: int = Field(
        ..., ge=0, description="Number of bytes used for preview"
    )
    truncated: bool = Field(
        ..., description="Whether preview is truncated due to size limits"
    )
    encoding: Literal["utf-8", "unknown"] = Field(
        ..., description="Encoding used to decode preview text"
    )


def destructure_slugified_namespace(s: str, delimiter: str = "__") -> tuple[str, str]:
    *stem, leaf = s.split(delimiter)
    return (".".join(stem), leaf)


EventInput = (
    RunActionInput
    | DSLRunArgs
    | GetWorkflowDefinitionActivityInputs
    | AgentWorkflowArgs
    | UnreadableTemporalPayload
)


class EventGroup[T: EventInput](BaseModel):
    _mask_output: bool = PrivateAttr(default=False)

    event_id: int
    udf_namespace: str
    udf_name: str
    udf_key: str
    action_id: str | None = None
    action_ref: str | None = None
    action_title: str | None = None
    action_description: str | None = None
    action_input: T
    action_result: Any | None = None
    current_attempt: int | None = None
    retry_policy: ActionRetryPolicy = Field(default_factory=ActionRetryPolicy)
    start_delay: float = 0.0
    join_strategy: JoinStrategy = JoinStrategy.ALL
    related_wf_exec_id: WorkflowExecutionID | AgentWorkflowID | None = None

    @property
    def should_mask_output(self) -> bool:
        return self._mask_output

    def set_mask_output(self, mask_output: bool) -> None:
        self._mask_output = mask_output

    @staticmethod
    async def from_scheduled_activity(
        event: temporalio.api.history.v1.HistoryEvent,
    ) -> EventGroup[EventInput] | None:
        if (
            event.event_type
            != temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        ):
            raise ValueError("Event is not an activity task scheduled event.")
        # Load the input data
        attrs = event.activity_task_scheduled_event_attributes
        activity_input_data = await extract_first(attrs.input)

        act_type = attrs.activity_type.name
        if is_unreadable_temporal_payload(activity_input_data):
            return EventGroup(
                event_id=event.event_id,
                udf_namespace="temporal",
                udf_name=act_type,
                udf_key=act_type,
                action_ref=attrs.activity_id,
                action_input=cast(EventInput, activity_input_data),
            )

        # Handle specific activity types we care about
        if act_type == "get_workflow_definition_activity":
            action_input = GetWorkflowDefinitionActivityInputs(**activity_input_data)
        elif is_action_activity(act_type):
            try:
                action_input = RunActionInput(**activity_input_data)
            except Exception as e:
                logger.warning("Error parsing run action input", error=e)
                return None
        else:
            # Skip all other activities (utility, internal, etc.)
            return None
        if action_input.task is None:
            # It's a utility action.
            return None
        # Create an event group
        task = action_input.task
        action_retry_policy = task.retry_policy

        namespace, task_name = destructure_slugified_namespace(
            task.action, delimiter="."
        )
        group = EventGroup(
            event_id=event.event_id,
            udf_namespace=namespace,
            udf_name=task_name,
            udf_key=task.action,
            action_id=str(task.id) if task.id else None,
            action_ref=task.ref,
            action_title=task.title,
            action_description=task.description,
            action_input=cast(EventInput, action_input),
            retry_policy=action_retry_policy,
            start_delay=task.start_delay,
            join_strategy=task.join_strategy,
        )
        group.set_mask_output(task.mask_output)
        return group

    @staticmethod
    async def from_initiated_child_workflow(
        event: temporalio.api.history.v1.HistoryEvent,
    ) -> EventGroup[EventInput]:
        if (
            event.event_type
            != temporalio.api.enums.v1.EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
        ):
            raise ValueError("Event is not a child workflow initiated event.")

        attrs = event.start_child_workflow_execution_initiated_event_attributes
        logger.debug("Child workflow initiated event", attrs=attrs.workflow_type)
        match attrs.workflow_type.name:
            case "DSLWorkflow":
                wf_exec_id: WorkflowExecutionID = attrs.workflow_id
                memo = await _child_workflow_memo_from_temporal_or_default(attrs.memo)
                input = await extract_first(attrs.input)
                if is_unreadable_temporal_payload(input):
                    child_group = EventGroup(
                        event_id=event.event_id,
                        udf_namespace="core.workflow",
                        udf_name="execute",
                        udf_key="core.workflow.execute",
                        action_ref=None,
                        action_input=cast(EventInput, input),
                        related_wf_exec_id=wf_exec_id,
                    )
                    child_group.set_mask_output(memo.mask_output)
                    return child_group

                dsl_run_args = DSLRunArgs(**input)
                # Create an event group

                if dsl := dsl_run_args.dsl:
                    action_title = dsl.title
                    action_description = dsl.description
                else:
                    action_title = None
                    action_description = None

                wf_id = WorkflowUUID.new(dsl_run_args.wf_id)
                child_group: EventGroup[EventInput] = EventGroup(
                    event_id=event.event_id,
                    udf_namespace="core.workflow",
                    udf_name="execute",
                    udf_key="core.workflow.execute",
                    action_id=wf_id.short(),
                    action_ref=None,
                    action_title=action_title,
                    action_description=action_description,
                    action_input=cast(EventInput, dsl_run_args),
                    related_wf_exec_id=wf_exec_id,
                )
                child_group.set_mask_output(memo.mask_output)
                return child_group
            case "DurableAgentWorkflow":
                agent_wf_id = AgentWorkflowID.from_workflow_id(attrs.workflow_id)
                memo = await _agent_action_memo_from_temporal_or_default(attrs.memo)
                input = await extract_first(attrs.input)
                namespace, name = PlatformAction.AI_AGENT.value.split(".", 1)
                if is_unreadable_temporal_payload(input):
                    agent_group = EventGroup(
                        event_id=event.event_id,
                        udf_namespace=namespace,
                        udf_name=name,
                        udf_key=PlatformAction.AI_AGENT.value,
                        action_id=agent_wf_id,
                        action_ref=None,
                        action_title="AI Agent",
                        action_description="AI Agent",
                        action_input=cast(EventInput, input),
                        related_wf_exec_id=agent_wf_id,
                    )
                    agent_group.set_mask_output(memo.mask_output)
                    return agent_group

                agent_run_args = AgentWorkflowArgs(**input)
                agent_group: EventGroup[EventInput] = EventGroup(
                    event_id=event.event_id,
                    udf_namespace=namespace,
                    udf_name=name,
                    udf_key=PlatformAction.AI_AGENT.value,
                    action_id=agent_wf_id,
                    action_ref=None,
                    action_title="AI Agent",
                    action_description="AI Agent",
                    action_input=cast(EventInput, agent_run_args),
                    related_wf_exec_id=agent_wf_id,
                )
                agent_group.set_mask_output(memo.mask_output)
                return agent_group
            case "WorkflowAgentTurnWorkflow":
                # An agent action on an installed backend. Show the action's
                # own arguments, as for the built-in workflow.
                memo = await _agent_action_memo_from_temporal_or_default(attrs.memo)
                input = await extract_first(attrs.input)
                if not is_unreadable_temporal_payload(input):
                    input = WorkflowAgentTurnInput.model_validate(input).args
                namespace, name = PlatformAction.AI_AGENT.value.split(".", 1)
                agent_group = EventGroup(
                    event_id=event.event_id,
                    udf_namespace=namespace,
                    udf_name=name,
                    udf_key=PlatformAction.AI_AGENT.value,
                    action_id=attrs.workflow_id,
                    action_ref=None,
                    action_title="AI Agent",
                    action_description="AI Agent",
                    action_input=cast(EventInput, input),
                )
                agent_group.set_mask_output(memo.mask_output)
                return agent_group
            case _:
                raise ValueError("Event is not a child workflow initiated event.")


class EventFailure(BaseModel):
    message: str
    cause: dict[str, Any] | None = None
    root_cause_message: str | None = None

    @staticmethod
    def _has_encoded_attributes(failure: Failure) -> bool:
        current: Failure | None = failure
        while current is not None:
            if current.HasField("encoded_attributes"):
                return True
            current = current.cause if current.HasField("cause") else None
        return False

    @staticmethod
    async def _decode_failure_exception(failure: Any) -> BaseException | None:
        if not isinstance(failure, Failure) or not EventFailure._has_encoded_attributes(
            failure
        ):
            return None

        decoded_failure = Failure()
        decoded_failure.CopyFrom(failure)
        try:
            return await get_data_converter(compression_enabled=False).decode_failure(
                decoded_failure
            )
        except Exception as e:
            logger.warning("Failed to decode Temporal failure attributes", error=e)
            return None

    @staticmethod
    def _exception_message(error: BaseException | None) -> str | None:
        if error is None:
            return None

        message = getattr(error, "message", None)
        if isinstance(message, str) and message.strip():
            return message

        fallback = str(error)
        return fallback if fallback.strip() else None

    @staticmethod
    def _exception_root_cause_message(error: BaseException | None) -> str | None:
        if error is None:
            return None

        root_message: str | None = None
        current = error.__cause__
        seen: set[int] = set()
        while current is not None:
            current_id = id(current)
            if current_id in seen:
                break
            seen.add(current_id)

            if message := EventFailure._exception_message(current):
                root_message = message
            current = current.__cause__
        return root_message

    @staticmethod
    def extract_root_cause_message(cause: dict[str, Any] | None) -> str | None:
        """Extract the deepest non-empty message from nested Temporal failure causes."""
        if not cause:
            return None

        root_message: str | None = None
        current: dict[str, Any] | None = cause
        seen: set[int] = set()
        # Termination argument:
        # - Each non-breaking iteration adds a new object id to `seen`.
        # - If a dict repeats (cycle), we break on the `seen` check.
        # - If `cause` is missing or not a dict, we break.
        # Therefore the loop cannot run indefinitely.
        while current is not None:
            current_id = id(current)
            if current_id in seen:
                break
            seen.add(current_id)

            message = current.get("message")
            if isinstance(message, str) and message.strip():
                root_message = message

            nested_cause = current.get("cause")
            if not isinstance(nested_cause, dict):
                break
            current = nested_cause

        return root_message

    @staticmethod
    def sanitize_error_text(text: str | None) -> str | None:
        if text is None:
            return None

        sanitized = text
        for pattern, replacement in _SENSITIVE_ERROR_PATTERNS:
            sanitized = pattern.sub(replacement, sanitized)
        if len(sanitized) > _ERROR_MESSAGE_MAX_LENGTH:
            return f"{sanitized[:_ERROR_MESSAGE_MAX_LENGTH]}...[truncated]"
        return sanitized

    @staticmethod
    async def from_history_event(
        event: temporalio.api.history.v1.HistoryEvent,
        *,
        include_raw_cause: bool = False,
    ) -> EventFailure:
        match event.event_type:
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED:
                failure = event.activity_task_failed_event_attributes.failure
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_EXECUTION_FAILED:
                failure = event.workflow_execution_failed_event_attributes.failure
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED:
                failure = event.child_workflow_execution_failed_event_attributes.failure
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_EXECUTION_UPDATE_COMPLETED:
                failure = event.workflow_execution_update_completed_event_attributes.outcome.failure
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED:
                # Terminations carry a reason string, not a Failure.
                reason = (
                    event.workflow_execution_terminated_event_attributes.reason.strip()
                )
                message = (
                    f"Workflow terminated: {reason}"
                    if reason
                    else "Workflow terminated without a reason."
                )
                return EventFailure(
                    message=EventFailure.sanitize_error_text(message) or ""
                )
            case _:
                raise ValueError("Event type not supported for failure extraction.")

        decoded_error = await EventFailure._decode_failure_exception(failure)
        cause = MessageToDict(failure.cause) if failure.HasField("cause") else None
        root_cause_message = EventFailure._exception_root_cause_message(
            decoded_error
        ) or EventFailure.extract_root_cause_message(cause)
        message = EventFailure._exception_message(decoded_error) or getattr(
            failure, "message", ""
        )
        return EventFailure(
            message=EventFailure.sanitize_error_text(message) or "",
            cause=cause if include_raw_cause else None,
            root_cause_message=EventFailure.sanitize_error_text(root_cause_message),
        )


class WorkflowExecutionEvent[T: EventInput](BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    event_id: int
    event_time: datetime
    event_type: WorkflowEventType
    task_id: int
    event_group: EventGroup[T] | None = Field(
        default=None,
        description="The action group of the event. We use this to keep track of what events are related to each other.",
    )
    failure: EventFailure | None = None
    result: Any | None = None
    role: Role | None = None
    parent_wf_exec_id: WorkflowExecutionID | None = None
    workflow_timeout: float | None = None


class WorkflowExecutionEventCompact[TInput: Any, TResult: Any, TSessionEvent: Any](
    BaseModel
):
    """A compact representation of a workflow execution event."""

    _mask_output: bool = PrivateAttr(default=False)

    source_event_id: int
    """The event ID of the source event."""
    schedule_time: datetime
    start_time: datetime | None = None
    close_time: datetime | None = None
    curr_event_type: WorkflowEventType
    """The type of the event."""
    status: WorkflowExecutionEventStatus
    action_name: str
    action_ref: str
    action_input: TInput | None = None
    action_result: TResult | None = None
    action_error: EventFailure | None = None
    stream_id: StreamID = ROOT_STREAM
    """The execution stream ID of the event, not to be confused with SSE streaming."""
    child_wf_exec_id: WorkflowExecutionID | None = None
    child_wf_count: int = 0
    loop_index: int | None = None
    """Loop index for `for_each` child workflow executions."""
    while_iteration: int | None = None
    """Iteration index for `core.loop.start` do-while control actions."""
    while_continue: bool | None = None
    """Continue decision for `core.loop.end` do-while control actions."""
    child_wf_wait_strategy: WaitStrategy | None = None
    # SSE streaming for agents
    session: Session[TSessionEvent] | None = None
    fixed_from_execution_id: WorkflowExecutionID | None = None
    """Set when the result was reused from this earlier execution instead of running."""
    fixed_from_event_id: int | None = None
    """Scheduled event ID of the reused result in ``fixed_from_execution_id``."""

    @property
    def should_mask_output(self) -> bool:
        return self._mask_output

    def set_mask_output(self, mask_output: bool) -> None:
        self._mask_output = mask_output

    @staticmethod
    async def from_source_event(
        event: temporalio.api.history.v1.HistoryEvent,
    ) -> WorkflowExecutionEventCompact | None:
        match event.event_type:
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
                return await WorkflowExecutionEventCompact.from_scheduled_activity(
                    event
                )
            case temporalio.api.enums.v1.EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED:
                return (
                    await WorkflowExecutionEventCompact.from_initiated_child_workflow(
                        event
                    )
                )
            case _:
                return None

    @staticmethod
    async def from_scheduled_activity(
        event: temporalio.api.history.v1.HistoryEvent,
    ) -> WorkflowExecutionEventCompact | None:
        if (
            event.event_type
            != temporalio.api.enums.v1.EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
        ):
            raise ValueError("Event is not an activity task scheduled event.")
        attrs = event.activity_task_scheduled_event_attributes
        activity_input_data = await extract_first(attrs.input)

        act_type = attrs.activity_type.name
        if is_unreadable_temporal_payload(activity_input_data):
            return WorkflowExecutionEventCompact(
                source_event_id=event.event_id,
                schedule_time=event.event_time.ToDatetime(UTC),
                curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
                status=WorkflowExecutionEventStatus.SCHEDULED,
                action_name=act_type,
                action_ref=attrs.activity_id,
                action_input=activity_input_data,
                stream_id=ROOT_STREAM,
                session=None,
            )

        # Only parse activities that use action schemas
        if not is_action_activity(act_type):
            logger.trace("Skipping non-action activity", act_type=act_type)
            return None

        # Handle ScatterActionInput for scatter activities
        if act_type == "handle_scatter_input_activity":
            try:
                scatter_input = ScatterActionInput(**activity_input_data)
            except Exception as e:
                logger.warning("Error parsing scatter action input", error=e)
                return None
            task = scatter_input.task
            if task is None:
                logger.debug("Scatter input task is None", event_id=event.event_id)
                return None

            compact_event = WorkflowExecutionEventCompact(
                source_event_id=event.event_id,
                schedule_time=event.event_time.ToDatetime(UTC),
                curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
                status=WorkflowExecutionEventStatus.SCHEDULED,
                action_name=task.action,
                action_ref=task.ref,
                action_input=task.args,
                stream_id=scatter_input.stream_id or ROOT_STREAM,
                session=None,
            )
            compact_event.set_mask_output(task.mask_output)
            return compact_event

        # Handle RunActionInput for other action activities
        try:
            action_input = RunActionInput(**activity_input_data)
        except Exception as e:
            logger.warning("Error parsing run action input", error=e)
            return None
        task = action_input.task
        if task is None:
            logger.debug("Action input is None", event_id=event.event_id)
            return None

        session = None
        if action_input.session_id is not None:
            session = Session(id=action_input.session_id)  # No events

        compact_event = WorkflowExecutionEventCompact(
            source_event_id=event.event_id,
            schedule_time=event.event_time.ToDatetime(UTC),
            curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
            status=WorkflowExecutionEventStatus.SCHEDULED,
            action_name=task.action,
            action_ref=task.ref,
            action_input=task.args,
            stream_id=action_input.stream_id,
            session=session,
        )
        compact_event.set_mask_output(task.mask_output)
        return compact_event

    @staticmethod
    async def from_initiated_child_workflow(
        event: temporalio.api.history.v1.HistoryEvent,
    ) -> WorkflowExecutionEventCompact | None:
        """Creates a compact workflow execution event from a child workflow initiation event.

        Args:
            event: The temporal history event representing a child workflow initiation

        Returns:
            WorkflowExecutionEventCompact | None: The compact event representation, or None if invalid
        """
        if (
            event.event_type
            != temporalio.api.enums.v1.EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
        ):
            raise ValueError("Event is not a child workflow initiated event.")

        attrs = event.start_child_workflow_execution_initiated_event_attributes
        wf_exec_id: WorkflowExecutionID = attrs.workflow_id
        match attrs.workflow_type.name:
            case "DSLWorkflow":
                memo = await _child_workflow_memo_from_temporal_or_default(attrs.memo)

                if (
                    attrs.parent_close_policy
                    == temporalio.api.enums.v1.ParentClosePolicy.PARENT_CLOSE_POLICY_ABANDON
                    and memo.wait_strategy == WaitStrategy.DETACH
                ):
                    status = WorkflowExecutionEventStatus.DETACHED
                else:
                    status = WorkflowExecutionEventStatus.SCHEDULED
                logger.debug(
                    "Child workflow initiated event",
                    status=status,
                    wf_exec_id=wf_exec_id,
                    memo=memo,
                )

                input_data = await extract_first(attrs.input)
                if is_unreadable_temporal_payload(input_data):
                    compact_event = WorkflowExecutionEventCompact(
                        source_event_id=event.event_id,
                        schedule_time=event.event_time.ToDatetime(UTC),
                        curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
                        status=status,
                        action_name=PlatformAction.CHILD_WORKFLOW_EXECUTE.value,
                        action_ref=memo.action_ref,
                        action_input=input_data,
                        child_wf_exec_id=wf_exec_id,
                        loop_index=memo.loop_index,
                        child_wf_wait_strategy=memo.wait_strategy,
                        stream_id=memo.stream_id,
                    )
                    compact_event.set_mask_output(memo.mask_output)
                    return compact_event

                dsl_run_args = DSLRunArgs(**input_data)

                compact_event = WorkflowExecutionEventCompact(
                    source_event_id=event.event_id,
                    schedule_time=event.event_time.ToDatetime(UTC),
                    curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
                    status=status,
                    action_name=PlatformAction.CHILD_WORKFLOW_EXECUTE.value,
                    action_ref=memo.action_ref,
                    action_input=dsl_run_args.trigger_inputs,
                    child_wf_exec_id=wf_exec_id,
                    loop_index=memo.loop_index,
                    child_wf_wait_strategy=memo.wait_strategy,
                    stream_id=memo.stream_id,
                )
                compact_event.set_mask_output(memo.mask_output)
                return compact_event
            case "DurableAgentWorkflow" | "WorkflowAgentTurnWorkflow" as agent_type:
                memo = await _agent_action_memo_from_temporal_or_default(attrs.memo)

                input_data = await extract_first(attrs.input)
                if is_unreadable_temporal_payload(input_data):
                    compact_event = WorkflowExecutionEventCompact(
                        source_event_id=event.event_id,
                        schedule_time=event.event_time.ToDatetime(UTC),
                        curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
                        status=WorkflowExecutionEventStatus.SCHEDULED,
                        action_name=PlatformAction.AI_AGENT.value,
                        action_ref=memo.action_ref,
                        action_input=input_data,
                        child_wf_exec_id=None,
                        loop_index=memo.loop_index,
                        stream_id=memo.stream_id,
                        session=None,
                    )
                    compact_event.set_mask_output(memo.mask_output)
                    return compact_event

                # An installed backend's turn carries the action's own
                # arguments, so both read the same.
                agent_run_args = (
                    WorkflowAgentTurnInput.model_validate(input_data).args
                    if agent_type == "WorkflowAgentTurnWorkflow"
                    else AgentWorkflowArgs(**input_data)
                )
                session = None
                session_id = agent_run_args.agent_args.session_id
                if session_id is not None:
                    session = Session(id=session_id)
                compact_event = WorkflowExecutionEventCompact(
                    source_event_id=event.event_id,
                    schedule_time=event.event_time.ToDatetime(UTC),
                    curr_event_type=HISTORY_TO_WF_EVENT_TYPE[event.event_type],
                    status=WorkflowExecutionEventStatus.SCHEDULED,
                    action_name=PlatformAction.AI_AGENT.value,
                    action_ref=memo.action_ref,
                    action_input=agent_run_args,
                    child_wf_exec_id=None,
                    loop_index=memo.loop_index,
                    stream_id=memo.stream_id,
                    session=session,
                )
                compact_event.set_mask_output(memo.mask_output)
                return compact_event
            case _:
                raise ValueError(
                    f"Unexpected child workflow type: {attrs.workflow_type.name}"
                )


class WorkflowExecutionCreate(BaseModel):
    workflow_id: AnyWorkflowID
    inputs: TriggerInputs | None = None
    case_task_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Case task that started this run. The run is then listed under "
            "the task's workflow runs."
        ),
    )
    time_anchor: datetime | None = Field(
        default=None,
        description=(
            "Override the workflow's time anchor for FN.now() and related functions. "
            "If not provided, computed from TemporalScheduledStartTime (for schedules) "
            "or workflow start_time (for other triggers)."
        ),
    )


class WorkflowExecutionCreateResponse(TypedDict):
    message: str
    wf_id: WorkflowID
    wf_exec_id: WorkflowExecutionID
    trace_id: NotRequired[str]
    payload: NotRequired[Any]
    """The HTTP request body of the request that triggered the workflow."""
    agent_session_id: NotRequired[uuid.UUID]
    """The session the run's agent runs in, for a response action's agent."""


class WorkflowDispatchResponse(TypedDict):
    wf_id: WorkflowID
    result: StoredObject


class WorkflowExecutionTerminate(BaseModel):
    reason: str | None = None


class WorkflowExecutionRelationFilter(StrEnum):
    ALL = "all"
    ROOT = "root"
    CHILD = "child"


class WorkflowExecutionStatusFilterMode(StrEnum):
    INCLUDE = "include"
    EXCLUDE = "exclude"


class WorkflowExecutionResetReapplyType(StrEnum):
    ALL_ELIGIBLE = "all_eligible"
    SIGNAL_ONLY = "signal_only"
    NONE = "none"


class WorkflowExecutionResetPointRead(BaseModel):
    event_id: int = Field(..., ge=1)
    event_time: datetime
    event_type: str
    label: str
    is_start: bool = Field(
        default=False,
        description="True when this point maps to the earliest resettable point.",
    )
    is_resettable: bool = Field(
        default=False,
        description="Whether the event can be used directly as a reset target.",
    )


class WorkflowExecutionResetRequest(BaseModel):
    event_id: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Temporal history event id to reset from. If omitted, reset uses start."
        ),
    )
    reason: str | None = Field(default=None, max_length=1024)
    reapply_type: WorkflowExecutionResetReapplyType = Field(
        default=WorkflowExecutionResetReapplyType.ALL_ELIGIBLE
    )


class WorkflowExecutionResetResponse(BaseModel):
    execution_id: WorkflowExecutionID
    new_run_id: str


class WorkflowExecutionBulkResetRequest(BaseModel):
    execution_ids: list[WorkflowExecutionID] = Field(
        default_factory=list,
        min_length=1,
        max_length=100,
    )
    event_id: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Temporal history event id to reset from. If omitted, reset uses start."
        ),
    )
    reason: str | None = Field(default=None, max_length=1024)
    reapply_type: WorkflowExecutionResetReapplyType = Field(
        default=WorkflowExecutionResetReapplyType.ALL_ELIGIBLE
    )


class WorkflowExecutionBulkResetItemResult(BaseModel):
    execution_id: WorkflowExecutionID
    ok: bool = Field(default=False)
    new_run_id: str | None = Field(default=None)
    error: str | None = Field(default=None)


class WorkflowExecutionBulkResetResponse(BaseModel):
    results: list[WorkflowExecutionBulkResetItemResult] = Field(default_factory=list)


class WorkflowExecutionSummaryResponse(BaseModel):
    """Canonical execution summary projection shared by MCP and internal surfaces."""

    id: WorkflowExecutionID
    run_id: uuid.UUID | str
    status: str | None = None
    start_time: str
    close_time: str | None = None
    trigger_type: str | None = None
    execution_type: str | None = None


class WorkflowExecutionEventError(BaseModel):
    """Action-level workflow execution error payload."""

    message: str
    cause: Any | None = None


class WorkflowExecutionEventResponse(BaseModel):
    """Canonical compact execution event projection."""

    action_ref: str | None = None
    action_name: str | None = None
    status: str
    schedule_time: str
    start_time: str | None = None
    close_time: str | None = None
    error: WorkflowExecutionEventError | None = None
    result: Any | None = None
    result_truncated: str | None = None


class WorkflowExecutionDetailResponse(WorkflowExecutionSummaryResponse):
    """Canonical execution detail projection: summary plus the event timeline."""

    history_length: int
    events: list[WorkflowExecutionEventResponse] = Field(default_factory=list)


class WorkflowExecutionActionResultResponse(BaseModel):
    """One byte window of a single action's full stored result, as JSON text."""

    execution_id: WorkflowExecutionID
    action_ref: str
    stream_id: str
    status: str
    result: str
    """JSON text of the result, sliced to ``[offset, offset + len(result))`` bytes."""
    total_bytes: int
    offset: int
    truncated: bool
    next_offset: int | None = None
    """Byte offset to request next, or null when this window reaches the end."""
