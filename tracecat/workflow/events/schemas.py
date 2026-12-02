"""API schemas for workflow activity."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field

from tracecat.auth.schemas import UserRead
from tracecat.core.schemas import Schema
from tracecat.workflow.events.enums import WorkflowActivityType, WorkflowEventType
from tracecat.workflow.executions.enums import (
    TriggerType,
    WorkflowExecutionStatusLiteral,
)


class WorkflowActivityBase(Schema):
    user_id: uuid.UUID | None = Field(
        default=None,
        description="The user who caused the activity. Null when system generated.",
    )
    created_at: datetime = Field(..., description="When the activity happened.")


class WorkflowCreatedActivity(WorkflowActivityBase):
    type: Literal[WorkflowEventType.WORKFLOW_CREATED] = (
        WorkflowEventType.WORKFLOW_CREATED
    )


class WorkflowUpdatedActivity(WorkflowActivityBase):
    type: Literal[WorkflowEventType.WORKFLOW_UPDATED] = (
        WorkflowEventType.WORKFLOW_UPDATED
    )
    changed_fields: list[str] = Field(
        default_factory=list, description="Workflow settings that changed."
    )


class WorkflowPublishedActivity(WorkflowActivityBase):
    type: Literal[WorkflowEventType.WORKFLOW_PUBLISHED] = (
        WorkflowEventType.WORKFLOW_PUBLISHED
    )
    version: int | None = Field(default=None, description="The published version.")


class RunViewedActivity(WorkflowActivityBase):
    type: Literal[WorkflowEventType.RUN_VIEWED] = WorkflowEventType.RUN_VIEWED
    wf_exec_id: str = Field(..., description="The workflow execution that was viewed.")


class RunStartedActivity(WorkflowActivityBase):
    type: Literal[WorkflowActivityType.RUN_STARTED] = WorkflowActivityType.RUN_STARTED
    wf_exec_id: str = Field(..., description="The workflow execution ID.")
    status: WorkflowExecutionStatusLiteral | None = Field(
        default=None, description="The current status of the run."
    )
    trigger_type: TriggerType = Field(..., description="How the run was started.")
    close_time: datetime | None = Field(
        default=None, description="When the run finished, if it has."
    )


StoredWorkflowActivity = Annotated[
    WorkflowCreatedActivity
    | WorkflowUpdatedActivity
    | WorkflowPublishedActivity
    | RunViewedActivity,
    Field(discriminator="type"),
]

WorkflowActivityRead = Annotated[
    WorkflowCreatedActivity
    | WorkflowUpdatedActivity
    | WorkflowPublishedActivity
    | RunViewedActivity
    | RunStartedActivity,
    Field(discriminator="type"),
]


class WorkflowActivity(Schema):
    """Workflow activity in a time window, newest first, with the users involved."""

    events: list[WorkflowActivityRead] = Field(
        ..., description="Workflow activity, newest first."
    )
    users: list[UserRead] = Field(..., description="Users referenced by the activity.")
    since: datetime = Field(..., description="Start of the activity window.")
    runs_truncated: bool = Field(
        default=False,
        description="Whether more runs started in the window than were returned.",
    )
