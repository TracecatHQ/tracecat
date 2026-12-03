"""API schemas for workflow activity."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from tracecat.auth.schemas import UserRead
from tracecat.core.schemas import Schema
from tracecat.workflow.events.enums import WorkflowEventType, WorkflowUpdateSection
from tracecat.workflow.executions.enums import (
    TriggerType,
    WorkflowExecutionStatusLiteral,
)


class WorkflowCreatedEvent(Schema):
    type: Literal[WorkflowEventType.WORKFLOW_CREATED] = (
        WorkflowEventType.WORKFLOW_CREATED
    )


class WorkflowUpdatedEvent(Schema):
    type: Literal[WorkflowEventType.WORKFLOW_UPDATED] = (
        WorkflowEventType.WORKFLOW_UPDATED
    )
    changed_sections: list[WorkflowUpdateSection] = Field(
        default_factory=list, description="Workflow sections that changed."
    )


class WorkflowPublishedEvent(Schema):
    type: Literal[WorkflowEventType.WORKFLOW_PUBLISHED] = (
        WorkflowEventType.WORKFLOW_PUBLISHED
    )
    version: int | None = Field(default=None, description="The published version.")


class RunViewedEvent(Schema):
    type: Literal[WorkflowEventType.RUN_VIEWED] = WorkflowEventType.RUN_VIEWED
    wf_exec_id: str = Field(..., description="The workflow execution that was viewed.")


type WorkflowEventVariant = Annotated[
    WorkflowCreatedEvent
    | WorkflowUpdatedEvent
    | WorkflowPublishedEvent
    | RunViewedEvent,
    Field(discriminator="type"),
]


class WorkflowActivityBase(Schema):
    user_id: uuid.UUID | None = Field(
        default=None,
        description="The user who caused the activity. Null when system generated.",
    )
    created_at: datetime = Field(..., description="When the activity happened.")


class WorkflowCreatedActivity(WorkflowActivityBase, WorkflowCreatedEvent):
    pass


class WorkflowUpdatedActivity(WorkflowActivityBase, WorkflowUpdatedEvent):
    pass


class WorkflowPublishedActivity(WorkflowActivityBase, WorkflowPublishedEvent):
    pass


class RunViewedActivity(WorkflowActivityBase, RunViewedEvent):
    pass


class RunStartedActivity(WorkflowActivityBase):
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


class WorkflowActivity(Schema):
    """Workflow activity in a time window, newest first, with the users involved."""

    events: list[WorkflowActivityRead] = Field(
        ..., description="Workflow activity, newest first."
    )
    users: list[UserRead] = Field(..., description="Users referenced by the activity.")
    since: datetime = Field(..., description="Start of the activity window.")
    events_truncated: bool = Field(
        default=False,
        description="Whether more stored events happened in the window than were returned.",
    )
    runs_truncated: bool = Field(
        default=False,
        description="Whether more runs started in the window than were returned.",
    )
