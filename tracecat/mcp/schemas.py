"""Typed response schemas for MCP tools."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from tracecat.dsl.common import DSLEntrypoint, DSLInput
from tracecat.dsl.schemas import ActionRetryPolicy, ActionStatement, DSLConfig
from tracecat.triggers.schemas import LockedTriggerCount, TriggerKindCount, TriggerRead
from tracecat.workflow.case_triggers.schemas import CaseTriggerConfig

T = TypeVar("T")
type JsonPrimitive = None | bool | int | float | str
type JsonValue = JsonPrimitive | list[JsonValue] | dict[str, JsonValue]


def normalize_layout_position_alias(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    position = value.get("position")
    if not isinstance(position, dict):
        return value

    normalized = dict(value)
    if normalized.get("x") is None:
        normalized["x"] = position.get("x")
    if normalized.get("y") is None:
        normalized["y"] = position.get("y")
    normalized["position"] = None
    return normalized


class LayoutPosition(BaseModel):
    x: float | None = None
    y: float | None = None
    position: dict[str, float] | None = None

    @model_validator(mode="before")
    @classmethod
    def apply_nested_position(cls, value: Any) -> Any:
        return normalize_layout_position_alias(value)


class LayoutViewport(BaseModel):
    x: float | None = None
    y: float | None = None
    zoom: float | None = None


class LayoutActionPosition(BaseModel):
    ref: str
    x: float | None = None
    y: float | None = None
    position: dict[str, float] | None = None

    @model_validator(mode="before")
    @classmethod
    def apply_nested_position(cls, value: Any) -> Any:
        return normalize_layout_position_alias(value)


class WorkflowLayout(BaseModel):
    trigger: LayoutPosition | None = None
    viewport: LayoutViewport | None = None
    actions: list[LayoutActionPosition] = Field(default_factory=list)


def _parse_iso8601_duration(duration_str: str) -> timedelta:
    """Parse a simple ISO 8601 duration string into a timedelta."""
    pattern = r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?"
    match = re.fullmatch(pattern, duration_str)
    if not match:
        raise ValueError(f"Invalid ISO 8601 duration: {duration_str}")

    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    minutes = int(match.group(3) or 0)
    seconds = int(match.group(4) or 0)
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


class WorkflowSchedule(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["online", "offline"] = "online"
    inputs: dict[str, Any] | None = None
    cron: str | None = None
    every: timedelta | None = None
    offset: timedelta | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None
    timeout: float = 0

    @field_validator("every", "offset", mode="before")
    @classmethod
    def parse_duration(cls, value: Any) -> Any:
        if isinstance(value, str):
            return _parse_iso8601_duration(value)
        return value

    @model_validator(mode="after")
    def validate_schedule_spec(self) -> WorkflowSchedule:
        if self.cron is None and self.every is None:
            raise ValueError("Either cron or every must be provided for a schedule")
        return self


class WorkflowYamlPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    definition: DSLInput | None = None
    layout: WorkflowLayout | None = None
    schedules: list[WorkflowSchedule] | None = None
    case_trigger: dict[str, Any] | None = None


class WorkflowEditMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=3, max_length=100)
    description: str = Field(max_length=1000)
    status: Literal["online", "offline"]
    alias: str | None = None
    error_handler: str | None = None


class _StrictWorkflowEditDSLEntrypoint(DSLEntrypoint):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditDSLConfig(DSLConfig):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditActionRetryPolicy(ActionRetryPolicy):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditAction(ActionStatement):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def validate_nested_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if (retry_policy := value.get("retry_policy")) is not None:
            _StrictWorkflowEditActionRetryPolicy.model_validate(retry_policy)
        return value


class _StrictWorkflowEditLayoutPosition(LayoutPosition):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditLayoutViewport(LayoutViewport):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditLayoutActionPosition(LayoutActionPosition):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditLayout(WorkflowLayout):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def validate_nested_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if (trigger := value.get("trigger")) is not None:
            _StrictWorkflowEditLayoutPosition.model_validate(trigger)
        if (viewport := value.get("viewport")) is not None:
            _StrictWorkflowEditLayoutViewport.model_validate(viewport)
        if isinstance(actions := value.get("actions", []), list):
            for action in actions:
                _StrictWorkflowEditLayoutActionPosition.model_validate(action)
        return value


class _StrictWorkflowEditSchedule(WorkflowSchedule):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditCaseTriggerConfig(CaseTriggerConfig):
    model_config = ConfigDict(extra="forbid")


class _StrictWorkflowEditDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entrypoint: _StrictWorkflowEditDSLEntrypoint = Field(
        default_factory=_StrictWorkflowEditDSLEntrypoint
    )
    actions: list[_StrictWorkflowEditAction] = Field(default_factory=list)
    config: _StrictWorkflowEditDSLConfig = Field(
        default_factory=_StrictWorkflowEditDSLConfig
    )
    returns: Any | None = None


class _StrictWorkflowEditDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: WorkflowEditMetadata
    definition: _StrictWorkflowEditDefinition
    layout: _StrictWorkflowEditLayout = Field(default_factory=_StrictWorkflowEditLayout)
    schedules: list[_StrictWorkflowEditSchedule] = Field(default_factory=list)
    case_trigger: _StrictWorkflowEditCaseTriggerConfig | None = None


class WorkflowEditDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entrypoint: DSLEntrypoint = Field(default_factory=DSLEntrypoint)
    actions: list[ActionStatement] = Field(default_factory=list)
    config: DSLConfig = Field(default_factory=DSLConfig)
    returns: Any | None = None


class WorkflowEditDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: WorkflowEditMetadata
    definition: WorkflowEditDefinition
    layout: WorkflowLayout = Field(default_factory=WorkflowLayout)
    schedules: list[WorkflowSchedule] = Field(default_factory=list)
    case_trigger: CaseTriggerConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_unknown_nested_fields(cls, value: Any) -> Any:
        _StrictWorkflowEditDocument.model_validate(value)
        return value


class JsonPatchOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    op: Literal["add", "remove", "replace", "move", "copy", "test"]
    path: str
    from_: str | None = Field(default=None, alias="from")
    value: JsonValue | None = None

    @model_validator(mode="after")
    def validate_operation_shape(self) -> JsonPatchOperation:
        has_value = "value" in self.model_fields_set
        match self.op:
            case "add" | "replace" | "test":
                if not has_value:
                    raise ValueError(
                        f"Patch operation {self.op!r} requires field 'value'"
                    )
            case "move" | "copy":
                if self.from_ is None:
                    raise ValueError(
                        f"Patch operation {self.op!r} requires field 'from'"
                    )
        return self


class WorkflowEditRequest(BaseModel):
    base_revision: str
    patch_ops: list[JsonPatchOperation]
    validate_only: bool = False


class WorkflowActionIndexEntry(BaseModel):
    """Position of an action inside ``draft_document.definition.actions``."""

    index: int
    ref: str


class WorkflowActionSummary(WorkflowActionIndexEntry):
    """Compact per-action row returned by ``list_workflow_actions``."""

    action: str
    depends_on: list[str] = Field(default_factory=list)
    has_run_if: bool = False
    has_for_each: bool = False
    environment: str | None = None
    locked_execution_id: str | None = None


class WorkflowActionListResponse(BaseModel):
    workflow_id: str
    draft_revision: str
    entrypoint: DSLEntrypoint
    actions: list[WorkflowActionSummary] = Field(default_factory=list)


class WorkflowActionDetailResponse(BaseModel):
    workflow_id: str
    draft_revision: str
    index: int
    action: ActionStatement
    layout: LayoutActionPosition | None = None


class WorkflowEditResponse(BaseModel):
    message: str
    workflow_id: str
    draft_revision: str
    valid: bool | None = None
    validate_only: bool = False
    actions: list[WorkflowActionIndexEntry] = Field(default_factory=list)


class WorkflowGraphAction(BaseModel):
    """Control-flow view of one action returned by ``get_workflow_graph``."""

    ref: str
    depends_on: list[str] = Field(default_factory=list)
    run_if: str | None = None
    join_strategy: Literal["all", "any"] = "all"
    gated_by: list[str] = Field(
        default_factory=list,
        description=(
            "Upstream ancestor refs with their own `run_if` that must have run "
            "for this action to run. An `any` join runs when one parent "
            "succeeds, so it keeps only conditions on every path into it."
        ),
    )


class WorkflowGraphResponse(BaseModel):
    workflow_id: str
    draft_revision: str
    mermaid: str
    actions: list[WorkflowGraphAction] = Field(default_factory=list)


class WorkflowAuthoringContextRequest(BaseModel):
    """Request body for authoring-context lookup.

    Resolve actions either by explicit ``action_names`` or, when none are
    given, by ``query`` search. Both may be omitted to fetch only the workspace
    variable/secret hints.
    """

    action_names: list[str] | None = None
    query: str | None = None


class ActionSecretRequirement(BaseModel):
    name: str
    required_keys: list[str] = Field(default_factory=list)
    optional_keys: list[str] = Field(default_factory=list)


class ActionDiscoveryItem(BaseModel):
    action_name: str
    description: str | None = None
    configured: bool
    missing_requirements: list[str] = Field(default_factory=list)


class ActionContext(BaseModel):
    action_name: str
    description: str | None = None
    parameters_json_schema: dict[str, Any]
    required_secrets: list[ActionSecretRequirement] = Field(default_factory=list)
    configured: bool
    missing_requirements: list[str] = Field(default_factory=list)
    examples: list[dict[str, Any]] = Field(default_factory=list)


class VariableHint(BaseModel):
    name: str
    keys: list[str] = Field(default_factory=list)
    environment: str


class SecretHint(BaseModel):
    name: str
    keys: list[str] = Field(default_factory=list)
    environment: str


class WorkflowAuthoringContext(BaseModel):
    actions: list[ActionContext] = Field(default_factory=list)
    variable_hints: list[VariableHint] = Field(default_factory=list)
    secret_hints: list[SecretHint] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class ValidationResponse(BaseModel):
    valid: bool
    errors: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowRunResponse(BaseModel):
    workflow_id: str
    execution_id: str
    message: str


class MCPPaginatedResponse[T](BaseModel):
    items: list[T]
    next_cursor: str | None = Field(default=None)
    prev_cursor: str | None = Field(default=None)
    has_more: bool = Field(default=False)
    has_previous: bool = Field(default=False)


class MCPTriggerListResponse(MCPPaginatedResponse[TriggerRead]):
    locked: list[LockedTriggerCount] = Field(
        default_factory=list,
        description="Matching triggers not listed because the plan lacks their"
        " kind's feature, counted per kind",
    )
    counts: list[TriggerKindCount] = Field(
        default_factory=list,
        description="The workspace's listable triggers per kind, ignoring every filter",
    )


class MCPTruncationInfo(BaseModel):
    limit: int
    total: int
    returned: int
    truncated: bool


class MCPTruncationSummary(BaseModel):
    collections: dict[str, MCPTruncationInfo] = Field(default_factory=dict)


class WorkflowActionLockResponse(BaseModel):
    workflow_id: str
    ref: str
    locked_execution_id: str | None = None


class WorkflowActionRunEntry(BaseModel):
    execution_id: str
    execution_type: str | None = None
    start_time: Any = None
    run_status: str
    action_status: str | None = None
    lockable: bool = False
    locked: bool = False


class WorkflowActionRunsResponse(BaseModel):
    workflow_id: str
    ref: str
    locked_execution_id: str | None = None
    locked_run_available: bool | None = None
    runs: list[WorkflowActionRunEntry] = Field(default_factory=list)
