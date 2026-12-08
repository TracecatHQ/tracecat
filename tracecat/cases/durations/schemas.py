"""Pydantic models for case duration metrics."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    PrivateAttr,
    Tag,
    field_validator,
    model_validator,
)

from tracecat.cases.constants import CREATED_LINE_FIXED_FIELDS, FIXED_CHANGE_FIELDS
from tracecat.cases.dropdowns.schemas import CaseDropdownValueRead
from tracecat.cases.enums import CaseEventType
from tracecat.cases.tags.schemas import CaseTagRead
from tracecat.change_sets.enums import ChangeActorType


class CaseDurationAnchorSelection(StrEnum):
    """Strategies for choosing which matching event should anchor a duration."""

    FIRST = "first"
    LAST = "last"


class CaseDurationEventFilters(BaseModel):
    """Product-level filters for narrowing case duration event anchors."""

    new_values: list[str] = Field(
        default_factory=list,
        description="New priority, severity, or status values to match.",
    )
    tag_refs: list[str] = Field(
        default_factory=list,
        description="Case tag refs to match for tag add/remove events.",
    )
    field_ids: list[str] = Field(
        default_factory=list,
        description="Case custom field IDs to match for field change events.",
    )
    dropdown_definition_id: str | None = Field(
        default=None,
        description="Dropdown definition ID to match for dropdown value change events.",
    )
    dropdown_option_ids: list[str] = Field(
        default_factory=list,
        description="Dropdown option IDs to match for dropdown value change events.",
    )

    model_config = ConfigDict(extra="forbid")

    def is_empty(self) -> bool:
        return (
            not self.new_values
            and not self.tag_refs
            and not self.field_ids
            and self.dropdown_definition_id is None
            and not self.dropdown_option_ids
        )


class CaseDurationEventAnchor(BaseModel):
    """Selection criteria describing an event boundary for a duration."""

    kind: Literal["event"] = Field(
        default="event",
        description="An event anchor matches case events by type.",
    )
    event_type: CaseEventType = Field(
        ..., description="Case event type that should be matched for this anchor."
    )
    filters: CaseDurationEventFilters = Field(
        default_factory=CaseDurationEventFilters,
        description="Optional product-level filters for matching event payload values.",
    )
    selection: CaseDurationAnchorSelection = Field(
        default=CaseDurationAnchorSelection.FIRST,
        description=(
            "Whether to use the first or last matching event for this anchor. "
            "Defaults to the first match."
        ),
    )

    model_config = ConfigDict(extra="forbid")

    _has_unsupported_filters: bool = PrivateAttr(default=False)
    _allow_empty_required_filters: bool = PrivateAttr(default=False)
    _timestamp_path: str = PrivateAttr(default="created_at")
    _legacy_field_filters: dict[str, Any] = PrivateAttr(default_factory=dict)

    @property
    def is_legacy(self) -> bool:
        """Whether this is a stored anchor SQL can't match: filters or a
        timestamp path from before the typed filters. Legacy anchors are
        matched by scanning case events in Python."""
        return self._timestamp_path != "created_at" or self._has_unsupported_filters

    @model_validator(mode="after")
    def validate_filters_for_event_type(self) -> CaseDurationEventAnchor:
        if self._has_unsupported_filters or (
            self._allow_empty_required_filters and self.filters.is_empty()
        ):
            return self

        filters = self.filters
        allowed_fields = _allowed_filter_fields_for_event_type(self.event_type)
        active_fields = _active_filter_fields(filters)
        unsupported = active_fields - allowed_fields
        if unsupported:
            fields = ", ".join(sorted(unsupported))
            raise ValueError(
                f"Unsupported filters for {self.event_type.value}: {fields}"
            )

        if self.event_type in _CATEGORY_FILTER_EVENT_TYPES and not filters.new_values:
            raise ValueError(f"{self.event_type.value} requires new_values filters")
        if self.event_type in _TAG_FILTER_EVENT_TYPES and not filters.tag_refs:
            raise ValueError(f"{self.event_type.value} requires tag_refs filters")
        if self.event_type is CaseEventType.FIELDS_CHANGED and not filters.field_ids:
            raise ValueError("fields_changed requires field_ids filters")
        if self.event_type is CaseEventType.DROPDOWN_VALUE_CHANGED and (
            not filters.dropdown_definition_id or not filters.dropdown_option_ids
        ):
            raise ValueError(
                "dropdown_value_changed requires dropdown_definition_id and "
                "dropdown_option_ids filters"
            )
        return self


_CATEGORY_FILTER_EVENT_TYPES = frozenset(
    {
        CaseEventType.PRIORITY_CHANGED,
        CaseEventType.SEVERITY_CHANGED,
        CaseEventType.STATUS_CHANGED,
    }
)
_TAG_FILTER_EVENT_TYPES = frozenset(
    {CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED}
)


def _active_filter_fields(filters: CaseDurationEventFilters) -> set[str]:
    fields: set[str] = set()
    if filters.new_values:
        fields.add("new_values")
    if filters.tag_refs:
        fields.add("tag_refs")
    if filters.field_ids:
        fields.add("field_ids")
    if filters.dropdown_definition_id is not None:
        fields.add("dropdown_definition_id")
    if filters.dropdown_option_ids:
        fields.add("dropdown_option_ids")
    return fields


def _allowed_filter_fields_for_event_type(event_type: CaseEventType) -> set[str]:
    if event_type in _CATEGORY_FILTER_EVENT_TYPES:
        return {"new_values"}
    if event_type in _TAG_FILTER_EVENT_TYPES:
        return {"tag_refs"}
    if event_type is CaseEventType.FIELDS_CHANGED:
        return {"field_ids"}
    if event_type is CaseEventType.DROPDOWN_VALUE_CHANGED:
        return {"dropdown_definition_id", "dropdown_option_ids"}
    return set()


TASK_CHANGE_ATTRIBUTES = frozenset(
    {
        "status",
        "priority",
        "assignee",
        "workflow",
        "title",
        "description",
        "response_action_id",
        "default_trigger_values",
    }
)
"""Task attributes a ``task:*:<attribute>`` field can name."""

WILDCARD_CHANGE_FIELDS = frozenset({"attachment:*", "row:*", "sub_case:*"})
"""Fields that match any attachment, linked table row or sub-case."""

_UUID_PATTERN = (
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_KEYED_CHANGE_FIELD = re.compile(
    rf"^(?:field:[A-Za-z0-9_]+|tag:{_UUID_PATTERN}|dropdown:{_UUID_PATTERN})$"
)

type ChangeValue = str | int | float | bool | None
"""One value a field can change from or to. None means the field is unset."""


class CaseDurationChangeVia(StrEnum):
    """How a change was made, for an anchor's actor filter."""

    DIRECT = "direct"
    """By the actor itself, not through a workflow or an MCP client."""
    WORKFLOW = "workflow"
    MCP = "mcp"


class CaseDurationActorFilter(BaseModel):
    """Which changes count, by who made them and how.

    Changes recorded before change sets existed have no actor, so any actor
    or via filter skips them.
    """

    types: list[ChangeActorType] = Field(
        default_factory=list,
        description="Match only changes by these actor types. Empty matches any.",
    )
    via: list[CaseDurationChangeVia] = Field(
        default_factory=list,
        description=(
            "Match only changes made this way: directly, via a workflow, or "
            "via an MCP client. Empty matches any."
        ),
    )
    overrides_only: bool = Field(
        default=False,
        description=(
            "Match only a person's changes that replaced an agent's or a "
            "workflow's value (human overrides)."
        ),
    )

    model_config = ConfigDict(extra="forbid")

    def is_empty(self) -> bool:
        return not self.types and not self.via and not self.overrides_only


class CaseDurationChangeAnchor(BaseModel):
    """A duration boundary on a change to one case field.

    For example, ``field="status", from_values=["new"], to_values=["in_progress"]``
    matches the status changing from new to in progress. The previous value is
    the field's value before the change: the new value of the field's change
    before it, or for the field's first change, that change's own old value.
    """

    kind: Literal["change"] = Field(
        default="change",
        description="A change anchor matches changes to one case field.",
    )
    field: str = Field(
        ...,
        description=(
            "The field whose change to match: status, priority, severity, "
            "verdict, assignee, summary, description, payload or parent; "
            "field:<ref> for a custom field; tag:<tag_id> (true when added, "
            "false when removed); dropdown:<definition_id> (the option ID); "
            "task:*:<attribute> for an attribute of any task; or attachment:*, "
            "row:* or sub_case:* for any attachment, linked row or sub-case."
        ),
    )
    from_values: list[ChangeValue] | None = Field(
        default=None,
        description=(
            "Match only changes from one of these values. Null in the list "
            "matches a field that had no value. Omit to match any value."
        ),
    )
    to_values: list[ChangeValue] | None = Field(
        default=None,
        description=(
            "Match only changes to one of these values. Null in the list "
            "matches the field being cleared. Omit to match any value."
        ),
    )
    actor: CaseDurationActorFilter | None = Field(
        default=None,
        description="Match only changes by these actors. Omit to match any.",
    )
    ignore_creation: bool = Field(
        default=False,
        description=(
            "Skip the values a case was created with, so only later changes "
            'match. For example, with to_values ["high"], a case created '
            "with high priority doesn't match until its priority changes. "
            "Only priority, severity, verdict, assignee, summary, description "
            "and custom fields have values set at creation."
        ),
    )
    selection: CaseDurationAnchorSelection = Field(
        default=CaseDurationAnchorSelection.FIRST,
        description="Whether to use the first or last matching change.",
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("field")
    @classmethod
    def validate_field(cls, value: str) -> str:
        if is_change_field(value):
            return value
        if value.startswith("task:*:"):
            attributes = ", ".join(sorted(TASK_CHANGE_ATTRIBUTES))
            raise ValueError(f"Task attribute must be one of: {attributes}")
        raise ValueError(f"Unsupported change anchor field: {value}")

    @model_validator(mode="after")
    def validate_ignore_creation(self) -> CaseDurationChangeAnchor:
        if self.ignore_creation and not field_has_creation_lines(self.field):
            raise ValueError(
                f"{self.field} has no values set at creation; "
                "ignore_creation applies only to priority, severity, verdict, "
                "assignee, summary, description and custom fields"
            )
        return self

    @field_validator("from_values", "to_values")
    @classmethod
    def validate_values(
        cls, value: list[ChangeValue] | None
    ) -> list[ChangeValue] | None:
        if value is not None and not value:
            raise ValueError("Omit the list to match any value; it cannot be empty")
        return value


def is_change_field(field: str) -> bool:
    """Whether a change anchor can name ``field`` (see its ``field``)."""
    return (
        field in FIXED_CHANGE_FIELDS
        or field in WILDCARD_CHANGE_FIELDS
        or bool(_KEYED_CHANGE_FIELD.match(field))
        or (
            field.startswith("task:*:")
            and field.removeprefix("task:*:") in TASK_CHANGE_ATTRIBUTES
        )
    )


def field_has_creation_lines(field: str) -> bool:
    """Whether creating a case can write a change line for ``field``."""
    return field in CREATED_LINE_FIXED_FIELDS or field.startswith("field:")


def anchor_kind(value: Any) -> str:
    """The kind of an anchor or anchor payload: ``change``, else ``event``."""
    if isinstance(value, CaseDurationChangeAnchor):
        return "change"
    if isinstance(value, CaseDurationEventAnchor):
        return "event"
    if isinstance(value, dict) and value.get("kind") == "change":
        return "change"
    return "event"


type CaseDurationAnchor = Annotated[
    Annotated[CaseDurationEventAnchor, Tag("event")]
    | Annotated[CaseDurationChangeAnchor, Tag("change")],
    Discriminator(anchor_kind),
]
"""A duration boundary: an event anchor, or a change anchor (``kind: change``).

Anchors without a ``kind`` are event anchors, as before change anchors existed.
"""


CHANGE_ANCHOR_STORAGE_VERSION = 2
"""Version of the stored change anchor document. Event anchors, version 1,
are stored in their own columns."""


def change_anchor_to_storage(anchor: CaseDurationChangeAnchor) -> dict[str, Any]:
    """The JSON document a change anchor is stored as.

    A plain dict because it is written to a JSONB column; the anchor model
    validates it on the way back in.
    """
    return {
        "version": CHANGE_ANCHOR_STORAGE_VERSION,
        **anchor.model_dump(mode="json"),
    }


def change_anchor_from_storage(document: dict[str, Any]) -> CaseDurationChangeAnchor:
    """Read a stored change anchor document.

    Raises:
        ValueError: If the document has another version or is invalid.
    """
    version = document.get("version")
    if version != CHANGE_ANCHOR_STORAGE_VERSION:
        raise ValueError(f"Unsupported change anchor version: {version}")
    fields = {key: value for key, value in document.items() if key != "version"}
    return CaseDurationChangeAnchor.model_validate(fields)


class CaseDurationDefinitionBase(BaseModel):
    """Shared fields for duration definitions."""

    name: str = Field(
        ..., max_length=255, description="Human readable name for the metric."
    )
    description: str | None = Field(
        default=None,
        max_length=1024,
        description="Optional description providing more context.",
    )
    start_anchor: CaseDurationAnchor = Field(
        ..., description="The event or field change that starts the duration."
    )
    end_anchor: CaseDurationAnchor = Field(
        ..., description="The event or field change that ends the duration."
    )


class CaseDurationDefinitionCreate(CaseDurationDefinitionBase):
    """Create payload for case duration definitions."""


class CaseDurationDefinitionUpdate(BaseModel):
    """Patch payload for case duration definitions."""

    name: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=1024)
    start_anchor: CaseDurationAnchor | None = None
    end_anchor: CaseDurationAnchor | None = None


class CaseDurationDefinitionRead(CaseDurationDefinitionBase):
    """Read model for case duration definitions."""

    id: uuid.UUID = Field(...)
    model_config = ConfigDict(from_attributes=True)


class CaseDurationBase(BaseModel):
    """Shared fields for persisted case durations."""

    definition_id: uuid.UUID = Field(
        ...,
        description="Identifier of the case duration definition generating this duration.",
    )
    start_event_id: uuid.UUID | None = Field(
        default=None,
        description="Case event that started the duration, if available.",
    )
    end_event_id: uuid.UUID | None = Field(
        default=None,
        description="Case event that ended the duration, if available.",
    )
    started_at: datetime | None = Field(
        default=None,
        description="Timestamp when the duration began.",
    )
    ended_at: datetime | None = Field(
        default=None,
        description="Timestamp when the duration ended.",
    )
    duration: timedelta | None = Field(
        default=None,
        description="Total elapsed time between start and end timestamps.",
    )


class CaseDurationCreate(CaseDurationBase):
    """Create payload for case duration records."""


class CaseDurationUpdate(BaseModel):
    """Patch payload for case duration records."""

    definition_id: uuid.UUID | None = None
    start_event_id: uuid.UUID | None = None
    end_event_id: uuid.UUID | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration: timedelta | None = None


class CaseDurationRead(CaseDurationBase):
    """A case's duration for one definition.

    The list and get endpoints return durations computed from the case's
    events. The deprecated create and update endpoints return the stored
    record they wrote.
    """

    id: uuid.UUID = Field(
        ...,
        description=(
            "For a computed duration (list and get), the duration definition's "
            "ID, the same as definition_id. For a stored record returned by the "
            "deprecated create and update endpoints, the record's own ID."
        ),
    )
    case_id: uuid.UUID = Field(...)
    model_config = ConfigDict(from_attributes=True)


class CaseDurationComputation(BaseModel):
    """Computed duration metrics for a case."""

    duration_id: uuid.UUID
    name: str
    description: str | None
    start_event_id: uuid.UUID | None
    end_event_id: uuid.UUID | None
    started_at: datetime | None
    ended_at: datetime | None
    duration: timedelta | None


class CaseDurationMetric(BaseModel):
    """OTEL-aligned Gauge metric for time-series platforms."""

    # Timestamp (when the duration was measured - the end point)
    timestamp: datetime = Field(
        ...,
        description="When the duration was measured (ISO 8601 with timezone)",
    )

    # Metric identity (Prometheus/OTEL convention: include unit in name)
    metric_name: str = Field(
        default="case_duration_seconds",
        description="Metric name including unit per OTEL/Prometheus conventions",
    )

    # The measurement value
    value: float = Field(
        ...,
        description="Duration in seconds",
    )

    # Metric dimensions: duration identification
    duration_name: str = Field(
        ...,
        description="Human-readable duration name (e.g., Time to Resolve, TTA)",
    )
    duration_slug: str = Field(
        ...,
        description="Slugified duration name for filtering (e.g., time_to_resolve, tta)",
    )

    # Case dimensions (low cardinality - good for groupby/faceting)
    case_priority: str = Field(..., description="Case priority value")
    case_severity: str = Field(..., description="Case severity value")
    case_status: str = Field(..., description="Case status value")

    # Case identifiers (high cardinality - for drill-down/lookups)
    case_id: str = Field(..., description="Case UUID for lookups")
    case_short_id: str = Field(..., description="Human-readable case identifier")

    # Case details
    fields: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Case custom fields and their values.",
    )
    tags: list[CaseTagRead] = Field(
        default_factory=list,
        description="Case tags.",
    )
    dropdown_values: list[CaseDropdownValueRead] = Field(
        default_factory=list,
        description="Case dropdown selections with definition and option info.",
    )
