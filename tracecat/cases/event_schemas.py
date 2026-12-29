"""Case activity event schemas: stored event variants and their read models."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, RootModel, field_validator

from tracecat.auth.schemas import UserRead
from tracecat.cases.enums import (
    CaseEventType,
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseTaskStatus,
    CaseVerdict,
    ResponseActivityOutcome,
)
from tracecat.cases.schemas import CaseCommentDeleteMode, CaseRef
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.change_sets.values import (
    TruncatedValue,
    cap_value,
    stub_if_unserializable,
)
from tracecat.core.json_patch import JsonPatchOperation
from tracecat.core.schemas import Schema
from tracecat.identifiers.workflow import AnyWorkflowID


class CaseEventReadBase(Schema):
    """Base for reading events - rich user data."""

    user_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The user whose authority the change ran under, which for an "
            "agent or a workflow is not who made it. Use actor instead."
        ),
    )
    created_at: datetime = Field(..., description="The timestamp of the event.")
    actor: ChangeSetRead = Field(
        ..., description="Who made the event and how it arrived."
    )
    overridden_by: ChangeSetRead | None = Field(
        default=None,
        description=(
            "For an event an agent made, or one made via a workflow: the first "
            "person whose direct change replaced one of the values it set, "
            "meaning that change was the next one to that value. Null if none."
        ),
    )
    is_override: bool = Field(
        default=False,
        description=(
            "A person's direct change that replaced a value an agent or a workflow set."
        ),
    )


class CaseEventBase(Schema):
    """Base for all case events."""

    wf_exec_id: str | None = Field(
        default=None,
        description="The execution ID of the workflow that triggered the event.",
    )


class CaseSnapshotTag(Schema):
    """A tag on a case: its ID, which never changes, and its ref at the time."""

    id: uuid.UUID
    ref: str


class CaseSnapshotDropdown(Schema):
    """A dropdown's value on a case, with the definition's ref at the time."""

    ref: str
    option_id: str | None = None


class _CaseValues(Schema):
    """The values ``CaseSnapshot`` and ``CaseState`` share: all but the summary and description."""

    id: uuid.UUID
    case_number: int | None = Field(
        default=None,
        description="Null when the case is created: it is numbered later.",
    )
    status: CaseStatus
    priority: CasePriority
    severity: CaseSeverity
    verdict: CaseVerdict | None = None
    assignee_id: uuid.UUID | None = None
    parent_id: uuid.UUID | None = None
    case_type_version_id: uuid.UUID | None = None
    payload: Any = Field(
        default=None, description="The payload, or a truncation stub if too large."
    )
    fields: dict[str, Any] = Field(default_factory=dict)
    tags: list[CaseSnapshotTag] = Field(default_factory=list)
    dropdowns: dict[str, CaseSnapshotDropdown] = Field(
        default_factory=dict, description="Each dropdown's value, by definition ID."
    )


class CaseSnapshot(_CaseValues):
    """A case's state at one moment, as a case created or deleted event records it.

    Tags and dropdowns are identified by ID, the same IDs the ``tag:<tag_id>``
    and ``dropdown:<definition_id>`` change lines use, so a snapshot still
    matches its lines after a tag or definition is renamed. Each also keeps
    its ref at the time, for display.
    """

    summary: str
    description: str


class CaseState(_CaseValues):
    """A case rebuilt from its change lines: a ``CaseSnapshot`` at a past moment.

    The same values, except that a summary or description over 64 KB was
    stored as a truncation stub, so it reads as one here. Each tag and
    dropdown has the ref recorded when it was last set (by the creation
    snapshot or its last change line).
    """

    summary: str | TruncatedValue
    description: str | TruncatedValue


class CaseStateRead(Schema):
    """A case as it was at a moment, rebuilt from its change lines."""

    case_id: uuid.UUID
    as_of: datetime = Field(..., description="The moment the state is for.")
    deleted: bool = Field(
        ...,
        description="The case had been deleted by as_of; case is its last state.",
    )
    case: CaseState
    created_at: datetime | None = Field(
        default=None,
        description=(
            "When the case was created. Null for a deleted case created "
            "before change lines were recorded."
        ),
    )
    deleted_at: datetime | None = Field(
        default=None, description="When the case was deleted, if by as_of."
    )
    applied_change_ids: list[uuid.UUID] = Field(
        ...,
        description=(
            "The change lines the state was built from, oldest first: the "
            "creation snapshot then each later line of a field in it up to "
            "as_of, or for a deleted case the deletion's last state."
        ),
    )


class CaseTaskSnapshot(Schema):
    """A task's state when it was created or deleted."""

    title: str
    description: str | None = None
    priority: CasePriority
    status: CaseTaskStatus
    assignee_id: uuid.UUID | None = None
    workflow_id: uuid.UUID | None = None
    response_action_id: uuid.UUID | None = None
    default_trigger_values: dict[str, Any] | None = None


class CaseDurationSnapshot(Schema):
    """A stored per-case duration record's values.

    Historical: recorded by versions that stored durations. No longer
    written.
    """

    definition_id: uuid.UUID
    start_event_id: uuid.UUID | None = None
    end_event_id: uuid.UUID | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration: timedelta | None = None


# Base Models (contains the tagged union data)
class CreatedEvent(CaseEventBase):
    type: Literal[CaseEventType.CASE_CREATED] = CaseEventType.CASE_CREATED
    snapshot: CaseSnapshot | None = Field(
        default=None,
        description=(
            "The case as created. Tags and dropdowns set in the same request "
            "follow as their own events. Null on events recorded before snapshots."
        ),
    )


class CaseDeletedEvent(CaseEventBase):
    type: Literal[CaseEventType.CASE_DELETED] = CaseEventType.CASE_DELETED
    snapshot: CaseSnapshot = Field(..., description="The case just before deletion.")


class StatusChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.STATUS_CHANGED] = CaseEventType.STATUS_CHANGED
    old: CaseStatus
    new: CaseStatus


class PriorityChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.PRIORITY_CHANGED] = CaseEventType.PRIORITY_CHANGED
    old: CasePriority
    new: CasePriority


class SeverityChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.SEVERITY_CHANGED] = CaseEventType.SEVERITY_CHANGED
    old: CaseSeverity
    new: CaseSeverity


class VerdictChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.VERDICT_CHANGED] = CaseEventType.VERDICT_CHANGED
    old: CaseVerdict | None
    new: CaseVerdict | None


class ClosedEvent(CaseEventBase):
    type: Literal[CaseEventType.CASE_CLOSED] = CaseEventType.CASE_CLOSED
    old: CaseStatus
    new: CaseStatus


class ReopenedEvent(CaseEventBase):
    type: Literal[CaseEventType.CASE_REOPENED] = CaseEventType.CASE_REOPENED
    old: CaseStatus
    new: CaseStatus


class CaseViewedEvent(CaseEventBase):
    type: Literal[CaseEventType.CASE_VIEWED] = CaseEventType.CASE_VIEWED


class UpdatedEvent(CaseEventBase):
    type: Literal[CaseEventType.CASE_UPDATED] = CaseEventType.CASE_UPDATED
    field: Literal["summary"]
    old: str | None
    new: str | None
    version_id: uuid.UUID | None = Field(
        default=None, description="The case version this change wrote."
    )
    restored_from_version_id: uuid.UUID | None = Field(
        default=None, description="The version restored, if this was a restore."
    )


class DescriptionChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.DESCRIPTION_CHANGED] = CaseEventType.DESCRIPTION_CHANGED
    # The text goes to the description change line and the case version
    # only, not the event.
    old: str | None = Field(default=None, exclude=True)
    new: str | None = Field(default=None, exclude=True)
    version_id: uuid.UUID | None = Field(
        default=None, description="The case version this change wrote."
    )
    restored_from_version_id: uuid.UUID | None = Field(
        default=None, description="The version restored, if this was a restore."
    )


class FieldDiff(Schema):
    field: str
    old: Any
    new: Any

    @field_validator("old", "new")
    @classmethod
    def _servable(cls, value: Any) -> Any:
        """Stub a value too large, or nested too deeply to serialize.

        The event keeps the values whole, like its change lines, so it gets
        the same 64 KB cap and the same stub for a value Pydantic can't
        serialize.
        """
        return cap_value(stub_if_unserializable(value))


class FieldsChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.FIELDS_CHANGED] = CaseEventType.FIELDS_CHANGED
    changes: list[FieldDiff]


class AssigneeChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.ASSIGNEE_CHANGED] = CaseEventType.ASSIGNEE_CHANGED
    old: uuid.UUID | None
    new: uuid.UUID | None


class PayloadChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.PAYLOAD_CHANGED] = CaseEventType.PAYLOAD_CHANGED
    patch: list[JsonPatchOperation] | TruncatedValue | None = Field(
        default=None,
        description=(
            "JSON Patch (RFC 6902) from the old payload to the new one, or a "
            "truncation stub if too large. Null on events recorded before patches."
        ),
    )
    # The whole payloads go to the payload change line only, not the event.
    old: Any = Field(default=None, exclude=True)
    new: Any = Field(default=None, exclude=True)


class ParentChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.PARENT_CHANGED] = CaseEventType.PARENT_CHANGED
    old: CaseRef | None = None
    new: CaseRef | None = None


class SubCasesAddedEvent(CaseEventBase):
    type: Literal[CaseEventType.SUB_CASES_ADDED] = CaseEventType.SUB_CASES_ADDED
    sub_cases: list[CaseRef]


class SubCasesRemovedEvent(CaseEventBase):
    type: Literal[CaseEventType.SUB_CASES_REMOVED] = CaseEventType.SUB_CASES_REMOVED
    sub_cases: list[CaseRef]


class CaseCommentEventBase(CaseEventBase):
    comment_id: uuid.UUID
    parent_id: uuid.UUID | None = None
    thread_root_id: uuid.UUID
    # The text a comment was created with or had when deleted. It goes to the
    # comment's change line only, not the event.
    content: str | None = Field(default=None, exclude=True)


class CommentCreatedEvent(CaseCommentEventBase):
    type: Literal[CaseEventType.COMMENT_CREATED] = CaseEventType.COMMENT_CREATED


class CommentUpdatedEvent(CaseCommentEventBase):
    type: Literal[CaseEventType.COMMENT_UPDATED] = CaseEventType.COMMENT_UPDATED
    # The text before and after the edit go to the comment's change line
    # only, not the event, like the text of a created or deleted comment.
    old_content: str | None = Field(default=None, exclude=True)
    new_content: str | None = Field(default=None, exclude=True)


class CommentDeletedEvent(CaseCommentEventBase):
    type: Literal[CaseEventType.COMMENT_DELETED] = CaseEventType.COMMENT_DELETED
    delete_mode: CaseCommentDeleteMode
    author_id: uuid.UUID | None = Field(
        default=None, description="The author of the deleted comment."
    )


class CommentReplyCreatedEvent(CaseCommentEventBase):
    type: Literal[CaseEventType.COMMENT_REPLY_CREATED] = (
        CaseEventType.COMMENT_REPLY_CREATED
    )


class CommentReplyUpdatedEvent(CaseCommentEventBase):
    type: Literal[CaseEventType.COMMENT_REPLY_UPDATED] = (
        CaseEventType.COMMENT_REPLY_UPDATED
    )
    # The text before and after the edit go to the comment's change line
    # only, not the event, like the text of a created or deleted comment.
    old_content: str | None = Field(default=None, exclude=True)
    new_content: str | None = Field(default=None, exclude=True)


class CommentReplyDeletedEvent(CaseCommentEventBase):
    type: Literal[CaseEventType.COMMENT_REPLY_DELETED] = (
        CaseEventType.COMMENT_REPLY_DELETED
    )
    delete_mode: CaseCommentDeleteMode
    author_id: uuid.UUID | None = Field(
        default=None, description="The author of the deleted comment."
    )


class UserMentionedEvent(CaseEventBase):
    """One event per comment, however many people the comment mentions."""

    type: Literal[CaseEventType.USER_MENTIONED] = Field(
        default=CaseEventType.USER_MENTIONED
    )
    comment_id: uuid.UUID
    parent_id: uuid.UUID | None = Field(default=None)
    thread_root_id: uuid.UUID
    user_ids: list[uuid.UUID] = Field(
        ..., description="The mentioned workspace members, in the order mentioned."
    )


class TableRowLinkedEvent(CaseEventBase):
    type: Literal[CaseEventType.TABLE_ROW_LINKED] = CaseEventType.TABLE_ROW_LINKED
    table_id: uuid.UUID
    table_name: str | None = None
    row_id: uuid.UUID


class TableRowUnlinkedEvent(CaseEventBase):
    type: Literal[CaseEventType.TABLE_ROW_UNLINKED] = CaseEventType.TABLE_ROW_UNLINKED
    table_id: uuid.UUID
    table_name: str | None = None
    row_id: uuid.UUID


# Read Models (for API responses) - keep the original names for backward compatibility
class CreatedEventRead(CaseEventReadBase, CreatedEvent):
    """Event for when a case is created."""


class ClosedEventRead(CaseEventReadBase, ClosedEvent):
    """Event for when a case is closed."""


class ReopenedEventRead(CaseEventReadBase, ReopenedEvent):
    """Event for when a case is reopened."""


class CaseViewedEventRead(CaseEventReadBase, CaseViewedEvent):
    """Event for when a case is viewed."""


class UpdatedEventRead(CaseEventReadBase, UpdatedEvent):
    """Event for when a case is updated."""


class StatusChangedEventRead(CaseEventReadBase, StatusChangedEvent):
    """Event for when a case status is changed."""


class PriorityChangedEventRead(CaseEventReadBase, PriorityChangedEvent):
    """Event for when a case priority is changed."""


class SeverityChangedEventRead(CaseEventReadBase, SeverityChangedEvent):
    """Event for when a case severity is changed."""


class VerdictChangedEventRead(CaseEventReadBase, VerdictChangedEvent):
    """Event for when a case verdict is set, changed, or cleared."""


class FieldChangedEventRead(CaseEventReadBase, FieldsChangedEvent):
    """Event for when a case field is changed."""


class AssigneeChangedEventRead(CaseEventReadBase, AssigneeChangedEvent):
    """Event for when a case assignee is changed."""


class PayloadChangedEventRead(CaseEventReadBase, PayloadChangedEvent):
    """Event for when a case payload is changed."""


class ParentChangedEventRead(CaseEventReadBase, ParentChangedEvent):
    """Event for when a case is grouped under, moved to, or removed from a parent."""


class SubCasesAddedEventRead(CaseEventReadBase, SubCasesAddedEvent):
    """Event for when cases are grouped under this case as sub-cases."""


class SubCasesRemovedEventRead(CaseEventReadBase, SubCasesRemovedEvent):
    """Event for when sub-cases are removed from this case."""


class CommentCreatedEventRead(CaseEventReadBase, CommentCreatedEvent):
    """Event for when a top-level comment is created."""


class CommentUpdatedEventRead(CaseEventReadBase, CommentUpdatedEvent):
    """Event for when a top-level comment is updated."""


class CommentDeletedEventRead(CaseEventReadBase, CommentDeletedEvent):
    """Event for when a top-level comment is deleted."""


class CommentReplyCreatedEventRead(CaseEventReadBase, CommentReplyCreatedEvent):
    """Event for when a reply is created."""


class CommentReplyUpdatedEventRead(CaseEventReadBase, CommentReplyUpdatedEvent):
    """Event for when a reply is updated."""


class CommentReplyDeletedEventRead(CaseEventReadBase, CommentReplyDeletedEvent):
    """Event for when a reply is deleted."""


class UserMentionedEventRead(CaseEventReadBase, UserMentionedEvent):
    """Event for when a comment mentions workspace members."""


class AttachmentCreatedEvent(CaseEventBase):
    type: Literal[CaseEventType.ATTACHMENT_CREATED] = CaseEventType.ATTACHMENT_CREATED
    attachment_id: uuid.UUID
    file_name: str
    content_type: str
    size: int


class AttachmentDeletedEvent(CaseEventBase):
    type: Literal[CaseEventType.ATTACHMENT_DELETED] = CaseEventType.ATTACHMENT_DELETED
    attachment_id: uuid.UUID
    file_name: str
    content_type: str | None = None
    size: int | None = None


class AttachmentCreatedEventRead(CaseEventReadBase, AttachmentCreatedEvent):
    """Event for when an attachment is created for a case."""


class AttachmentDeletedEventRead(CaseEventReadBase, AttachmentDeletedEvent):
    """Event for when an attachment is deleted from a case."""


class TagAddedEvent(CaseEventBase):
    type: Literal[CaseEventType.TAG_ADDED] = CaseEventType.TAG_ADDED
    tag_id: uuid.UUID
    tag_ref: str
    tag_name: str


class TagRemovedEvent(CaseEventBase):
    type: Literal[CaseEventType.TAG_REMOVED] = CaseEventType.TAG_REMOVED
    tag_id: uuid.UUID
    tag_ref: str
    tag_name: str


class TagAddedEventRead(CaseEventReadBase, TagAddedEvent):
    """Event for when a tag is added to a case."""


class TagRemovedEventRead(CaseEventReadBase, TagRemovedEvent):
    """Event for when a tag is removed from a case."""


class TableRowLinkedEventRead(CaseEventReadBase, TableRowLinkedEvent):
    """Event for when a table row is linked to a case."""


class TableRowUnlinkedEventRead(CaseEventReadBase, TableRowUnlinkedEvent):
    """Event for when a table row is unlinked from a case."""


# Dropdown Events


class DropdownValueChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.DROPDOWN_VALUE_CHANGED] = (
        CaseEventType.DROPDOWN_VALUE_CHANGED
    )
    definition_id: str
    definition_ref: str
    definition_name: str
    old_option_id: str | None = None
    old_option_label: str | None = None
    new_option_id: str | None = None
    new_option_label: str | None = None


class DropdownValueChangedEventRead(CaseEventReadBase, DropdownValueChangedEvent):
    """Event for when a case dropdown value is changed."""


# Task Events


class TaskCreatedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_CREATED] = CaseEventType.TASK_CREATED
    task_id: uuid.UUID
    title: str
    # The whole task goes to its change line only, not the event.
    task: CaseTaskSnapshot | None = Field(default=None, exclude=True)


class TaskDeletedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_DELETED] = CaseEventType.TASK_DELETED
    task_id: uuid.UUID
    title: str | None = None
    # The whole task goes to its change line only, not the event.
    task: CaseTaskSnapshot | None = Field(default=None, exclude=True)


class TaskUpdatedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_UPDATED] = CaseEventType.TASK_UPDATED
    task_id: uuid.UUID
    title: str = Field(..., description="The task's title after the change.")
    changes: list[FieldDiff] = Field(
        ...,
        description=(
            "Changed task attributes: title, description, response_action_id "
            "or default_trigger_values."
        ),
    )


class DurationChangedEvent(CaseEventBase):
    """A stored duration record added, edited or removed by hand.

    Historical: recorded by versions that stored durations. No longer
    written; kept so older case histories still read.
    """

    type: Literal[CaseEventType.DURATION_CHANGED] = CaseEventType.DURATION_CHANGED
    duration_id: uuid.UUID
    definition_name: str | None = None
    old: CaseDurationSnapshot | None = Field(
        default=None, description="Null when the duration was added."
    )
    new: CaseDurationSnapshot | None = Field(
        default=None, description="Null when the duration was removed."
    )


class TaskAssigneeChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_ASSIGNEE_CHANGED] = (
        CaseEventType.TASK_ASSIGNEE_CHANGED
    )
    task_id: uuid.UUID
    title: str
    old: uuid.UUID | None
    new: uuid.UUID | None


class TaskStatusChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_STATUS_CHANGED] = CaseEventType.TASK_STATUS_CHANGED
    task_id: uuid.UUID
    title: str
    old: CaseTaskStatus
    new: CaseTaskStatus


class TaskPriorityChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_PRIORITY_CHANGED] = (
        CaseEventType.TASK_PRIORITY_CHANGED
    )
    task_id: uuid.UUID
    title: str
    old: CasePriority
    new: CasePriority


class TaskWorkflowChangedEvent(CaseEventBase):
    type: Literal[CaseEventType.TASK_WORKFLOW_CHANGED] = (
        CaseEventType.TASK_WORKFLOW_CHANGED
    )
    task_id: uuid.UUID
    title: str
    old: AnyWorkflowID | None
    new: AnyWorkflowID | None


class TaskCreatedEventRead(CaseEventReadBase, TaskCreatedEvent):
    """Event for when a task is created for a case."""


class TaskDeletedEventRead(CaseEventReadBase, TaskDeletedEvent):
    """Event for when a task is deleted for a case."""


class TaskAssigneeChangedEventRead(CaseEventReadBase, TaskAssigneeChangedEvent):
    """Event for when a task assignee is changed."""


class TaskStatusChangedEventRead(CaseEventReadBase, TaskStatusChangedEvent):
    """Event for when a task status is changed."""


class TaskPriorityChangedEventRead(CaseEventReadBase, TaskPriorityChangedEvent):
    """Event for when a task priority is changed."""


class TaskWorkflowChangedEventRead(CaseEventReadBase, TaskWorkflowChangedEvent):
    """Event for when a task workflow is changed."""


class TaskUpdatedEventRead(CaseEventReadBase, TaskUpdatedEvent):
    """Event for when a task's title, description or action inputs change."""


class DurationChangedEventRead(CaseEventReadBase, DurationChangedEvent):
    """Event for when a stored duration record was added, edited or removed.

    Historical: recorded by versions that stored durations. No longer
    written.
    """


class CaseDeletedEventRead(CaseEventReadBase, CaseDeletedEvent):
    """Event for when a case is deleted. Kept with the case's other events."""


class DescriptionChangedEventRead(CaseEventReadBase, DescriptionChangedEvent):
    """Event for when a case description is edited or restored."""


class ResponseActivityEvent(CaseEventBase):
    response_action_id: uuid.UUID
    execution_id: str
    run_id: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    outcome: ResponseActivityOutcome | None = None


class ResponseRunEvent(ResponseActivityEvent):
    type: Literal[CaseEventType.RESPONSE_ACTION_RUN] = CaseEventType.RESPONSE_ACTION_RUN


class ResponsePreCheckEvent(ResponseActivityEvent):
    type: Literal[CaseEventType.RESPONSE_ACTION_PRE_CHECK] = (
        CaseEventType.RESPONSE_ACTION_PRE_CHECK
    )


class ResponsePostCheckEvent(ResponseActivityEvent):
    type: Literal[CaseEventType.RESPONSE_ACTION_POST_CHECK] = (
        CaseEventType.RESPONSE_ACTION_POST_CHECK
    )
    source_execution_id: str
    source_run_id: str


class ResponseRevertEvent(ResponseActivityEvent):
    type: Literal[CaseEventType.RESPONSE_ACTION_REVERT] = (
        CaseEventType.RESPONSE_ACTION_REVERT
    )
    source_execution_id: str
    source_run_id: str
    attempt: int


class ResponseRunEventRead(CaseEventReadBase, ResponseRunEvent):
    pass


class ResponsePreCheckEventRead(CaseEventReadBase, ResponsePreCheckEvent):
    pass


class ResponsePostCheckEventRead(CaseEventReadBase, ResponsePostCheckEvent):
    pass


class ResponseRevertEventRead(CaseEventReadBase, ResponseRevertEvent):
    pass


type ResponseActivityVariant = (
    ResponseRunEvent
    | ResponsePreCheckEvent
    | ResponsePostCheckEvent
    | ResponseRevertEvent
)


# Type unions
type CaseEventVariant = Annotated[
    CreatedEvent
    | ClosedEvent
    | ReopenedEvent
    | CaseViewedEvent
    | UpdatedEvent
    | StatusChangedEvent
    | PriorityChangedEvent
    | SeverityChangedEvent
    | VerdictChangedEvent
    | FieldsChangedEvent
    | AssigneeChangedEvent
    | AttachmentCreatedEvent
    | AttachmentDeletedEvent
    | TagAddedEvent
    | TagRemovedEvent
    | PayloadChangedEvent
    | CommentCreatedEvent
    | CommentUpdatedEvent
    | CommentDeletedEvent
    | CommentReplyCreatedEvent
    | CommentReplyUpdatedEvent
    | CommentReplyDeletedEvent
    | UserMentionedEvent
    | TaskCreatedEvent
    | TaskStatusChangedEvent
    | TaskDeletedEvent
    | TaskAssigneeChangedEvent
    | TaskPriorityChangedEvent
    | TaskWorkflowChangedEvent
    | DropdownValueChangedEvent
    | TableRowLinkedEvent
    | TableRowUnlinkedEvent
    | ParentChangedEvent
    | SubCasesAddedEvent
    | SubCasesRemovedEvent
    | CaseDeletedEvent
    | DescriptionChangedEvent
    | TaskUpdatedEvent
    | DurationChangedEvent
    | ResponseRunEvent
    | ResponsePreCheckEvent
    | ResponsePostCheckEvent
    | ResponseRevertEvent,
    Field(discriminator="type"),
]


class CaseEventRead(RootModel):
    """Base read model for all event types."""

    model_config = ConfigDict(from_attributes=True)
    root: (
        CreatedEventRead
        | ClosedEventRead
        | ReopenedEventRead
        | CaseViewedEventRead
        | UpdatedEventRead
        | StatusChangedEventRead
        | PriorityChangedEventRead
        | SeverityChangedEventRead
        | VerdictChangedEventRead
        | FieldChangedEventRead
        | AssigneeChangedEventRead
        | AttachmentCreatedEventRead
        | AttachmentDeletedEventRead
        | TagAddedEventRead
        | TagRemovedEventRead
        | PayloadChangedEventRead
        | CommentCreatedEventRead
        | CommentUpdatedEventRead
        | CommentDeletedEventRead
        | CommentReplyCreatedEventRead
        | CommentReplyUpdatedEventRead
        | CommentReplyDeletedEventRead
        | UserMentionedEventRead
        | TaskCreatedEventRead
        | TaskStatusChangedEventRead
        | TaskPriorityChangedEventRead
        | TaskWorkflowChangedEventRead
        | TaskDeletedEventRead
        | TaskAssigneeChangedEventRead
        | DropdownValueChangedEventRead
        | TableRowLinkedEventRead
        | TableRowUnlinkedEventRead
        | ParentChangedEventRead
        | SubCasesAddedEventRead
        | SubCasesRemovedEventRead
        | CaseDeletedEventRead
        | DescriptionChangedEventRead
        | TaskUpdatedEventRead
        | DurationChangedEventRead
        | ResponseRunEventRead
        | ResponsePreCheckEventRead
        | ResponsePostCheckEventRead
        | ResponseRevertEventRead
    ) = Field(discriminator="type")


class CaseEventsWithUsers(Schema):
    events: list[CaseEventRead] = Field(..., description="The events for the case.")
    users: list[UserRead] = Field(..., description="The users for the case.")
