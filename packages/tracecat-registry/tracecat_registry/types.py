"""TypedDict definitions for UDF return types.

These types provide static type information for SDK clients and IDE autocomplete.
All dict return types from UDFs are serialized to JSON, so UUIDs become strings
and datetimes become ISO format strings.
"""

from uuid import UUID
from datetime import datetime
from typing import Any, Literal, NotRequired, TypedDict

type ReasoningEffort = Literal[
    "off", "minimal", "low", "medium", "high", "xhigh", "max"
]
"""Reasoning effort levels, mirroring ``tracecat.agent.catalog.enums.ReasoningLevel``."""


# ============================================================================
# Common Types
# ============================================================================


class UserRead(TypedDict):
    """User information."""

    id: UUID
    email: str
    is_active: bool
    is_superuser: bool
    is_verified: bool
    role: str
    first_name: str | None
    last_name: str | None
    settings: dict[str, Any]


# ============================================================================
# Cases Types
# ============================================================================


class CaseTagRead(TypedDict):
    """Tag attached to a case."""

    id: UUID
    name: str
    ref: str
    color: str | None


class CaseFieldRead(TypedDict):
    """Case field with value."""

    id: str  # Alias of name, kept for backwards compatibility
    name: str  # Field name (e.g., 'id', 'created_at', 'custom_field')
    display_name: str
    type: str
    description: str | None
    nullable: bool
    default: Any
    reserved: bool
    value: Any


class CaseDropdownValueRead(TypedDict):
    """Per-case dropdown value with full definition/option info."""

    id: UUID
    definition_id: UUID
    definition_ref: str
    definition_name: str
    option_id: UUID | None
    option_label: str | None
    option_ref: str | None
    option_icon_name: str | None
    option_color: str | None


class CaseDropdownValueInput(TypedDict):
    """Dropdown selection payload for case create/update operations."""

    definition_id: NotRequired[UUID]
    definition_ref: NotRequired[str]
    option_id: NotRequired[UUID | None]
    option_ref: NotRequired[str | None]


class Case(TypedDict):
    """Case information returned by create/update/assign operations.

    These operations use case.to_dict() which returns database column values.
    """

    id: UUID
    case_number: int
    summary: str
    description: str
    priority: str
    severity: str
    status: str
    verdict: NotRequired[str | None]
    payload: dict[str, Any] | None
    assignee_id: UUID | None
    workspace_id: UUID
    created_at: datetime
    updated_at: datetime


class CaseTableRowRead(TypedDict):
    id: UUID
    case_id: UUID
    table_id: UUID
    table_name: str | None
    row_id: UUID
    row_data: dict[str, Any] | None
    is_row_available: bool
    created_at: datetime
    updated_at: datetime


class CaseRead(TypedDict):
    """Case information returned by get_case.

    Uses CaseRead schema with human-readable fields like short_id.
    All UUIDs and datetimes are serialized to strings in JSON output.
    """

    id: UUID
    short_id: str
    summary: str
    description: str
    priority: str
    severity: str
    status: str
    verdict: NotRequired[str | None]
    payload: dict[str, Any] | None
    fields: list[CaseFieldRead]
    tags: list[CaseTagRead]
    dropdown_values: list[CaseDropdownValueRead]
    assignee: UserRead | None
    rows: list[CaseTableRowRead]
    created_at: datetime
    updated_at: datetime


class CaseParentRead(TypedDict):
    """Summary of a case's parent."""

    id: UUID
    short_id: str
    summary: str


class CaseBatchItemResult(TypedDict):
    """Result of a batch operation for one case."""

    case_id: UUID
    success: bool
    error: str | None


class CaseBatchResponse(TypedDict):
    """Per-case results and aggregate counts for a batch operation."""

    results: list[CaseBatchItemResult]
    succeeded: int
    failed: int


class CaseDurationRead(TypedDict):
    """A case duration, computed from the case's events when read."""

    id: UUID
    case_id: UUID
    definition_id: UUID
    start_event_id: UUID | None
    end_event_id: UUID | None
    started_at: datetime | None
    ended_at: datetime | None
    duration: str | None


class CaseSearchMatchRead(TypedDict):
    """Plain-text lexical match metadata beside the case's source fields."""

    score: float | None
    matched_columns: list[Literal["summary", "description", "id", "short_id"]]
    excerpts: list[str]


class CaseReadMinimal(TypedDict):
    """Minimal case information returned by search operations.

    Contains core case fields plus independently requested detail projections.
    """

    id: UUID
    short_id: str
    search_match: NotRequired[CaseSearchMatchRead | None]
    summary: str
    priority: str
    severity: str
    status: str
    verdict: NotRequired[str | None]
    tags: list[CaseTagRead]
    dropdown_values: list[CaseDropdownValueRead]
    assignee: UserRead | None
    rows: list[CaseTableRowRead]
    created_at: datetime
    updated_at: datetime
    num_tasks_completed: int
    num_tasks_total: int
    parent: NotRequired[CaseParentRead | None]
    num_sub_cases: NotRequired[int]
    durations: NotRequired[list[CaseDurationRead] | None]
    field_values: NotRequired[dict[str, Any] | None]
    payload: NotRequired[dict[str, Any] | None]


class CaseListResponse(TypedDict):
    """Paginated case list response."""

    items: list[CaseReadMinimal]
    next_cursor: str | None
    prev_cursor: str | None
    has_more: bool
    has_previous: bool
    total_estimate: int | None


class CaseViewStaleRef(TypedDict):
    """A deleted tag or dropdown option that a saved view still names."""

    kind: Literal["tag", "dropdown"]
    value: str


class CaseViewEmptyRules(TypedDict):
    """Rules of a view left with nothing to match after deletions."""

    tags: bool
    dropdown_refs: list[str]
    filters: bool


class CaseViewRead(TypedDict):
    """A saved or built-in case view."""

    id: str
    kind: Literal["builtin", "custom"]
    name: str
    visibility: Literal["personal", "workspace"]
    owner_id: UUID | None
    query: dict[str, Any]
    order_by: str | None
    sort: Literal["asc", "desc"] | None
    columns: list[str] | None
    can_edit: bool
    pinned: bool
    pin_position: int | None
    created_at: datetime | None
    updated_at: datetime | None


class CaseViewDetail(CaseViewRead):
    """One case view in the form it runs in, with what deletions changed."""

    stale_refs: list[CaseViewStaleRef]
    empty_rules: CaseViewEmptyRules


class CaseViewListResponse(TypedDict):
    """Paginated saved case view list."""

    items: list[CaseViewRead]
    next_cursor: str | None
    prev_cursor: str | None
    has_more: bool
    has_previous: bool
    total_estimate: int | None


class CaseComment(TypedDict):
    """Case comment information."""

    id: UUID
    created_at: datetime
    updated_at: datetime
    content: str
    parent_id: UUID | None
    workflow_id: UUID | None
    workflow_title: str | None
    workflow_alias: str | None
    workflow_wf_exec_id: str | None
    workflow_status: str | None
    last_edited_at: datetime | None
    deleted_at: datetime | None


class CaseCommentWorkflowRead(TypedDict):
    """Workflow metadata attached to a case comment."""

    workflow_id: UUID | None
    title: str
    alias: str | None
    wf_exec_id: str | None
    status: str


class CaseCommentRead(TypedDict):
    """Case comment information."""

    id: UUID
    created_at: datetime
    updated_at: datetime
    content: str
    parent_id: UUID | None
    workflow: CaseCommentWorkflowRead | None
    user: UserRead | None
    last_edited_at: datetime | None
    deleted_at: datetime | None
    is_deleted: bool


class CaseCommentThreadRead(TypedDict):
    """Threaded case comment information."""

    comment: CaseCommentRead
    replies: list[CaseCommentRead]
    reply_count: int
    last_activity_at: datetime


class CaseTaskRead(TypedDict):
    """Case task information."""

    id: UUID
    created_at: datetime
    updated_at: datetime
    case_id: UUID
    title: str
    description: str | None
    priority: str
    status: str
    assignee: UserRead | None
    workflow_id: str | None
    default_trigger_values: dict[str, Any] | None


class CaseTaskRunRead(TypedDict):
    """A started workflow run for a case task."""

    task_id: UUID
    workflow_id: str
    workflow_execution_id: str
    message: str


class CaseDurationMetric(TypedDict):
    """OTEL-aligned Gauge metric for case durations."""

    timestamp: datetime
    metric_name: str
    value: float
    duration_name: str
    duration_slug: str
    case_priority: str
    case_severity: str
    case_status: str
    case_id: str
    case_short_id: str
    fields: list[CaseFieldRead]
    tags: list[CaseTagRead]
    dropdown_values: list[CaseDropdownValueRead]


class TagRead(TypedDict):
    """Tag information."""

    id: UUID
    name: str
    ref: str
    color: str | None


# ============================================================================
# Case Events Types
# ============================================================================


class FieldDiff(TypedDict):
    """Single field change."""

    field: str
    old: Any
    new: Any


class ChangeSetActor(TypedDict, total=False):
    """Who made a case event, and how.

    ``actor_type`` is user, agent, service_account or system, or unknown for
    events recorded before actors were tracked that have no user.
    """

    actor_type: Literal["user", "agent", "service_account", "system", "unknown"]
    actor_id: UUID | None
    actor_name: str | None
    on_behalf_of_user_id: UUID | None
    via: Literal["workflow", "mcp"] | None
    wf_id: UUID | None
    wf_title: str | None
    wf_exec_id: str | None
    agent_preset_id: UUID | None
    agent_preset_version_id: UUID | None
    tool_call_id: str | None


class CreatedEvent(TypedDict, total=False):
    """Event for when a case is created."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "case_created"
    snapshot: dict[str, Any] | None  # The case as created


class CaseDeletedEvent(TypedDict, total=False):
    """Event for when a case is deleted."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "case_deleted"
    snapshot: dict[str, Any]  # The case just before deletion


class StatusChangedEvent(TypedDict, total=False):
    """Event for when a case status is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "status_changed"
    old: str
    new: str


class PriorityChangedEvent(TypedDict, total=False):
    """Event for when a case priority is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "priority_changed"
    old: str
    new: str


class SeverityChangedEvent(TypedDict, total=False):
    """Event for when a case severity is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "severity_changed"
    old: str
    new: str


class VerdictChangedEvent(TypedDict, total=False):
    """Event for when a case verdict is set, changed, or cleared."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "verdict_changed"
    old: str | None
    new: str | None


class ClosedEvent(TypedDict, total=False):
    """Event for when a case is closed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "case_closed"
    old: str
    new: str


class ReopenedEvent(TypedDict, total=False):
    """Event for when a case is reopened."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "case_reopened"
    old: str
    new: str


class CaseViewedEvent(TypedDict, total=False):
    """Event for when a case is viewed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "case_viewed"


class UpdatedEvent(TypedDict, total=False):
    """Event for when a case is updated."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "case_updated"
    field: str
    old: str | None
    new: str | None
    version_id: str | None
    restored_from_version_id: str | None


class DescriptionChangedEvent(TypedDict, total=False):
    """Event for when a case description is edited or restored."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "description_changed"
    version_id: str | None
    restored_from_version_id: str | None


class FieldsChangedEvent(TypedDict, total=False):
    """Event for when case fields are changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "fields_changed"
    changes: list[FieldDiff]


class AssigneeChangedEvent(TypedDict, total=False):
    """Event for when a case assignee is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "assignee_changed"
    old: str | None
    new: str | None


class PayloadChangedEvent(TypedDict, total=False):
    """Event for when a case payload is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "payload_changed"
    patch: list[dict[str, Any]] | dict[str, Any] | None  # JSON Patch (RFC 6902)


class AttachmentCreatedEvent(TypedDict, total=False):
    """Event for when an attachment is created."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "attachment_created"
    attachment_id: str
    file_name: str
    content_type: str
    size: int


class AttachmentDeletedEvent(TypedDict, total=False):
    """Event for when an attachment is deleted."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "attachment_deleted"
    attachment_id: str
    file_name: str
    content_type: str | None
    size: int | None


class TagAddedEvent(TypedDict, total=False):
    """Event for when a tag is added."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "tag_added"
    tag_id: str
    tag_ref: str
    tag_name: str


class TagRemovedEvent(TypedDict, total=False):
    """Event for when a tag is removed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "tag_removed"
    tag_id: str
    tag_ref: str
    tag_name: str


class TaskCreatedEvent(TypedDict, total=False):
    """Event for when a task is created."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_created"
    task_id: str
    title: str


class TaskDeletedEvent(TypedDict, total=False):
    """Event for when a task is deleted."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_deleted"
    task_id: str
    title: str | None


class TaskAssigneeChangedEvent(TypedDict, total=False):
    """Event for when a task assignee is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_assignee_changed"
    task_id: str
    title: str
    old: str | None
    new: str | None


class TaskStatusChangedEvent(TypedDict, total=False):
    """Event for when a task status is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_status_changed"
    task_id: str
    title: str
    old: str
    new: str


class TaskPriorityChangedEvent(TypedDict, total=False):
    """Event for when a task priority is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_priority_changed"
    task_id: str
    title: str
    old: str
    new: str


class TaskWorkflowChangedEvent(TypedDict, total=False):
    """Event for when a task workflow is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_workflow_changed"
    task_id: str
    title: str
    old: str | None
    new: str | None


class TaskUpdatedEvent(TypedDict, total=False):
    """Event for when a task's title, description or action inputs change."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "task_updated"
    task_id: str
    title: str
    changes: list[FieldDiff]


class DurationChangedEvent(TypedDict, total=False):
    """Event for when a case duration record is added, edited or removed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "duration_changed"
    duration_id: str
    definition_name: str | None
    old: dict[str, Any] | None
    new: dict[str, Any] | None


class DropdownValueChangedEvent(TypedDict, total=False):
    """Event for when a case dropdown value is changed."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str
    definition_id: str
    definition_ref: str
    definition_name: str
    old_option_id: str | None
    old_option_label: str | None
    new_option_id: str | None
    new_option_label: str | None


class UserMentionedEvent(TypedDict, total=False):
    """Event for when a comment mentions workspace members."""

    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str  # "user_mentioned"
    comment_id: str
    parent_id: str | None
    thread_root_id: str
    user_ids: list[str]


class TableRowLinkedEvent(TypedDict, total=False):
    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str
    table_id: UUID
    table_name: str | None
    row_id: UUID


class TableRowUnlinkedEvent(TypedDict, total=False):
    user_id: UUID | None
    created_at: str
    wf_exec_id: str | None
    actor: ChangeSetActor
    type: str
    table_id: UUID
    table_name: str | None
    row_id: UUID


# Union type for all case events
type CaseEvent = (
    CreatedEvent
    | CaseDeletedEvent
    | StatusChangedEvent
    | PriorityChangedEvent
    | SeverityChangedEvent
    | VerdictChangedEvent
    | ClosedEvent
    | ReopenedEvent
    | CaseViewedEvent
    | UpdatedEvent
    | DescriptionChangedEvent
    | FieldsChangedEvent
    | AssigneeChangedEvent
    | PayloadChangedEvent
    | AttachmentCreatedEvent
    | AttachmentDeletedEvent
    | TagAddedEvent
    | TagRemovedEvent
    | TaskCreatedEvent
    | TaskDeletedEvent
    | TaskAssigneeChangedEvent
    | TaskStatusChangedEvent
    | TaskPriorityChangedEvent
    | TaskWorkflowChangedEvent
    | TaskUpdatedEvent
    | DurationChangedEvent
    | DropdownValueChangedEvent
    | UserMentionedEvent
    | TableRowLinkedEvent
    | TableRowUnlinkedEvent
)


class CaseEventsWithUsers(TypedDict):
    """Case events with associated users."""

    events: list[CaseEvent]
    users: list[UserRead]


# ============================================================================
# Case Attachments Types
# ============================================================================


class CaseAttachmentRead(TypedDict):
    """Case attachment metadata."""

    id: UUID
    case_id: UUID
    file_id: UUID
    file_name: str
    content_type: str
    size: int
    sha256: str
    created_at: datetime
    updated_at: datetime


class CaseAttachmentDownloadData(TypedDict):
    """Case attachment download data."""

    file_name: str
    content_type: str
    content_base64: str


class CaseAttachmentDownloadResponse(TypedDict):
    """Attachment download URL response."""

    id: UUID
    download_url: str
    file_name: str
    content_type: str


# ============================================================================
# Tables Types
# ============================================================================


class TableColumnRead(TypedDict):
    """Table column definition."""

    id: UUID
    name: str
    type: str
    nullable: bool
    default: Any
    is_index: bool
    options: list[str] | None


class Table(TypedDict):
    """Table metadata returned by create_table and list_tables.

    Uses to_dict() which returns database column values.
    """

    id: UUID
    name: str
    workspace_id: UUID
    created_at: datetime
    updated_at: datetime


class TableRead(TypedDict):
    """Table metadata with columns returned by get_table_metadata.

    Uses TableRead schema for structured column information.
    """

    id: UUID
    name: str
    columns: list[TableColumnRead]


class AggregateResponse(TypedDict):
    """Flat aggregation groups and whether additional groups were omitted."""

    # Group keys are caller-defined aliases, so fixed TypedDict fields cannot
    # describe them. Dates, timestamps, and exact decimal keys arrive as strings.
    groups: list[dict[str, str | bool | int | float | None]]
    truncated: bool


class TableSearchResponse(TypedDict):
    """Cursor-paginated table row search response."""

    items: list[dict[str, Any]]
    next_cursor: str | None
    prev_cursor: str | None
    has_more: bool
    has_previous: bool
    total_estimate: NotRequired[int | None]


# ============================================================================
# Agent Types
# ============================================================================


class RunUsage(TypedDict):
    """Agent run usage statistics."""

    requests: int
    tool_calls: int
    input_tokens: int
    output_tokens: int


class AgentOutputRead(TypedDict):
    """Agent execution output returned by run endpoint."""

    output: Any
    message_history: list[dict[str, Any]] | None
    duration: float
    usage: RunUsage | None
    session_id: str  # UUID serialized as string


class AgentPresetRead(TypedDict):
    """Agent preset information."""

    id: UUID
    workspace_id: UUID
    name: str
    slug: str
    # Deprecated legacy model fields retained for backward compatibility.
    # catalog_id is the canonical model selector for new callers.
    model_name: str
    model_provider: str
    catalog_id: UUID | None
    description: str | None
    instructions: str | None
    base_url: str | None
    output_type: Any
    actions: list[str] | None
    namespaces: list[str] | None
    tool_approvals: dict[str, bool] | None
    mcp_integrations: list[str] | None
    agents: dict[str, Any]
    retries: int
    reasoning_effort: ReasoningEffort | None
    """``None`` defaults to medium (rounded to nearest supported; off for non-reasoning)."""
    enable_thinking: NotRequired[bool]
    """Deprecated: true unless ``reasoning_effort`` is off."""
    enable_internet_access: bool
    skills: list[dict[str, Any]]
    current_version_id: UUID | None
    created_at: datetime
    updated_at: datetime


# ============================================================================
# Workflow Execution Types
# ============================================================================


class WorkflowExecutionSummaryRead(TypedDict):
    """Summary of a single workflow execution."""

    id: str
    run_id: str
    status: str | None
    start_time: str
    close_time: str | None
    trigger_type: str | None
    execution_type: str | None


class WorkflowExecutionPageRead(TypedDict):
    """Cursor-paginated page of workflow execution summaries."""

    items: list[WorkflowExecutionSummaryRead]
    next_cursor: str | None
    prev_cursor: str | None
    has_more: bool
    has_previous: bool


class WorkflowExecutionEventErrorRead(TypedDict):
    """Action-level error in a workflow execution event."""

    message: str
    cause: Any | None


class WorkflowExecutionEventRead(TypedDict):
    """Compact per-action event in a workflow execution timeline."""

    action_ref: str | None
    action_name: str | None
    status: str
    schedule_time: str
    start_time: str | None
    close_time: str | None
    error: WorkflowExecutionEventErrorRead | None
    result: Any | None
    result_truncated: str | None


class WorkflowExecutionStatusRead(TypedDict):
    """Status of a workflow execution.

    The event-timeline fields are non-null only when requested with
    ``include_events=True``.
    """

    workflow_execution_id: str
    status: str
    start_time: str | None
    close_time: str | None
    result: Any | None
    error: str | None
    trigger_type: str | None
    execution_type: str | None
    history_length: int | None
    events: list[WorkflowExecutionEventRead] | None


class SemanticSearchMatch(TypedDict):
    """Bounded original text; start/end are half-open Unicode character offsets."""

    column_id: str
    column_name: str
    text: str
    start: int
    end: int
    shortened: bool


class SemanticSearchResult(TypedDict):
    """One distinct row; score is cosine similarity, not confidence."""

    row_id: str
    score: float
    match: SemanticSearchMatch
    indexed_revision: int


class SemanticSearchIndex(TypedDict):
    """Current coverage; partial results never contain partly embedded rows."""

    state: str
    pending: int
    failed: int
    empty: int
    ready: int
    backfill_complete: bool
    partial: bool


class SemanticSearchPage(TypedDict):
    """A page from a five-minute window of at most 100 distinct rows."""

    items: list[SemanticSearchResult]
    next_cursor: str | None
    has_more: bool
    capped: bool
    index: SemanticSearchIndex
