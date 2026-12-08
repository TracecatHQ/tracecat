"""API schemas for workflow activity."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field

from tracecat.auth.schemas import UserRead
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.core.schemas import Schema
from tracecat.pagination import CursorPaginatedResponse
from tracecat.workflow.events.enums import WorkflowEventType
from tracecat.workflow.executions.enums import (
    TriggerType,
    WorkflowExecutionStatusLiteral,
)


class WorkflowSettingsChange(Schema):
    """The settings that changed, each before and after.

    Settings are keyed by name; the values are whatever JSON the setting
    holds, which is why these are plain dictionaries.
    """

    old: dict[str, Any] = Field(..., description="Each changed setting before.")
    new: dict[str, Any] = Field(..., description="Each changed setting after.")


class WorkflowScheduleChange(Schema):
    """One schedule added, removed or changed."""

    schedule_id: uuid.UUID = Field(..., description="The schedule.")
    old: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Its changed settings before, or every setting of a removed "
            "schedule. Null when it was added."
        ),
    )
    new: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Its changed settings after, or every setting of an added "
            "schedule. Null when it was removed."
        ),
    )


class WorkflowDefinitionChange(Schema):
    """What changed in the draft definition, by action ref. Values are not kept."""

    actions_added: list[str] = Field(
        default_factory=list, description="Refs of the actions added."
    )
    actions_removed: list[str] = Field(
        default_factory=list, description="Refs of the actions removed."
    )
    actions_edited: list[str] = Field(
        default_factory=list, description="Refs of the actions edited."
    )
    settings: list[str] = Field(
        default_factory=list,
        description=(
            "Other definition settings that changed: entrypoint, expects, "
            "expects_order, returns or config."
        ),
    )


class WorkflowCreatedEvent(Schema):
    type: Literal[WorkflowEventType.WORKFLOW_CREATED] = (
        WorkflowEventType.WORKFLOW_CREATED
    )


class WorkflowUpdatedEvent(Schema):
    """A change to a workflow's settings, draft definition, schedules or case trigger.

    Layout-only changes are not recorded. Sections that did not change are
    null (or empty, for schedules).
    """

    type: Literal[WorkflowEventType.WORKFLOW_UPDATED] = (
        WorkflowEventType.WORKFLOW_UPDATED
    )
    metadata: WorkflowSettingsChange | None = Field(
        default=None,
        description=(
            "Changed settings: title, description, status, alias, "
            "error_handler, icon_url or version."
        ),
    )
    definition: WorkflowDefinitionChange | None = Field(
        default=None, description="Changes to the draft definition."
    )
    schedules: list[WorkflowScheduleChange] = Field(
        default_factory=list, description="Schedules added, removed or changed."
    )
    case_trigger: WorkflowSettingsChange | None = Field(
        default=None,
        description="Changed case trigger settings: status, event_types or tag_filters.",
    )


class WorkflowPublishedEvent(Schema):
    type: Literal[WorkflowEventType.WORKFLOW_PUBLISHED] = (
        WorkflowEventType.WORKFLOW_PUBLISHED
    )
    version: int = Field(..., description="The published definition version.")


class WorkflowDeletedEvent(Schema):
    type: Literal[WorkflowEventType.WORKFLOW_DELETED] = (
        WorkflowEventType.WORKFLOW_DELETED
    )
    title: str = Field(..., description="The workflow's title when deleted.")


class RunViewedEvent(Schema):
    type: Literal[WorkflowEventType.RUN_VIEWED] = WorkflowEventType.RUN_VIEWED
    wf_exec_id: str = Field(..., description="The workflow execution that was viewed.")


type WorkflowEventVariant = Annotated[
    WorkflowCreatedEvent
    | WorkflowUpdatedEvent
    | WorkflowPublishedEvent
    | WorkflowDeletedEvent
    | RunViewedEvent,
    Field(discriminator="type"),
]


class WorkflowActivityBase(Schema):
    actor: ChangeSetRead | None = Field(
        default=None,
        description="Who did it, and how. Null for an event with no change set.",
    )
    created_at: datetime = Field(..., description="When the activity happened.")


class WorkflowCreatedActivity(WorkflowActivityBase, WorkflowCreatedEvent):
    pass


class WorkflowUpdatedActivity(WorkflowActivityBase, WorkflowUpdatedEvent):
    """One update, or consecutive updates by one actor within a few minutes, merged."""


class WorkflowPublishedActivity(WorkflowActivityBase, WorkflowPublishedEvent):
    pass


class WorkflowDeletedActivity(WorkflowActivityBase, WorkflowDeletedEvent):
    pass


class RunViewedActivity(WorkflowActivityBase, RunViewedEvent):
    pass


class RunStartedActivity(WorkflowActivityBase):
    """A run read from Temporal. Its actor is the user who started it, else Tracecat."""

    type: Literal["run_started"] = "run_started"
    wf_exec_id: str = Field(..., description="The workflow execution ID.")
    status: WorkflowExecutionStatusLiteral | None = Field(
        default=None, description="The current status of the run."
    )
    trigger_type: TriggerType = Field(..., description="How the run was started.")
    close_time: datetime | None = Field(
        default=None, description="When the run finished, if it has."
    )


_StoredWorkflowActivityTypes = (
    WorkflowCreatedActivity
    | WorkflowUpdatedActivity
    | WorkflowPublishedActivity
    | WorkflowDeletedActivity
    | RunViewedActivity
)

StoredWorkflowActivity = Annotated[
    _StoredWorkflowActivityTypes,
    Field(discriminator="type"),
]

WorkflowActivityRead = Annotated[
    _StoredWorkflowActivityTypes | RunStartedActivity,
    Field(discriminator="type"),
]


class WorkflowActivityPage(CursorPaginatedResponse[WorkflowActivityRead]):
    """A page of workflow activity in the window, newest first, with its people."""

    users: list[UserRead] = Field(
        ..., description="The people this page's actors name, by user ID."
    )
    since: datetime = Field(..., description="Start of the activity window.")
