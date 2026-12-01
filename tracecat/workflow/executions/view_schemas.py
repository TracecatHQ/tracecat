"""API models for saved views of the workflow runs list."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from tracecat.views.schemas import RelativeTimeFilter, ViewRead
from tracecat.workflow.executions.enums import (
    TriggerType,
    WorkflowExecutionStatusLiteral,
)
from tracecat.workflow.executions.schemas import (
    WorkflowExecutionRelationFilter,
    WorkflowExecutionStatusFilterMode,
)

type WorkflowRunViewOrder = Literal["start_time", "close_time"]


class WorkflowRunViewQuery(BaseModel):
    """The filters a run view applies to `/workflow-executions/search`."""

    model_config = ConfigDict(extra="forbid")

    search: str | None = Field(default=None, max_length=200)
    relation: WorkflowExecutionRelationFilter | None = Field(default=None)
    status: list[WorkflowExecutionStatusLiteral] | None = Field(default=None)
    status_mode: WorkflowExecutionStatusFilterMode | None = Field(default=None)
    trigger: list[TriggerType] | None = Field(default=None)
    user_id: UUID | Literal["me"] | None = Field(
        default=None,
        description="Who started the run: a user ID, or `me` for whoever "
        "opens the view.",
    )
    start_time: RelativeTimeFilter | None = Field(default=None)
    close_time: RelativeTimeFilter | None = Field(default=None)
    duration_gte_seconds: int | None = Field(default=None, ge=0)
    duration_lte_seconds: int | None = Field(default=None, ge=0)


type WorkflowRunViewRead = ViewRead[WorkflowRunViewQuery, WorkflowRunViewOrder]
