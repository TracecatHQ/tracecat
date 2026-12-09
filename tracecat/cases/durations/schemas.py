"""Pydantic models for case duration metrics."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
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
    ValidationError,
    field_validator,
    model_validator,
)

from tracecat.cases.change_fields import (
    format_change_field,
    has_creation_lines,
    parse_change_field,
)
from tracecat.cases.constants import (
    CREATED_LINE_FIXED_FIELDS,
    TASK_CHANGE_ATTRIBUTES,
    TASK_CREATED_LINE_ATTRIBUTES,
)
from tracecat.cases.dropdowns.schemas import CaseDropdownValueRead
from tracecat.cases.durations.types import ComputedDefinition, EventMatch
from tracecat.cases.enums import CaseEventType
from tracecat.cases.tags.schemas import CaseTagRead
from tracecat.change_sets.enums import ChangeActorType


class CaseDurationAnchorSelection(StrEnum):
    """Strategies for choosing which matching event should anchor a duration."""

    FIRST = "first"
    LAST = "last"


EVENT_FILTER_DATA_PATHS: Mapping[str, str] = {
    "new_values": "data.new",
    "tag_refs": "data.tag_ref",
    "field_ids": "data.changes.field",
    "dropdown_definition_id": "data.definition_id",
    "dropdown_option_ids": "data.new_option_id",
}
"""Each typed event filter, and the path in a case event it matches. Stored
anchors from before the typed filters name these paths directly."""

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
_FILTERS_BY_EVENT_TYPE: Mapping[CaseEventType, frozenset[str]] = {
    **dict.fromkeys(_CATEGORY_FILTER_EVENT_TYPES, frozenset({"new_values"})),
    **dict.fromkeys(_TAG_FILTER_EVENT_TYPES, frozenset({"tag_refs"})),
    CaseEventType.FIELDS_CHANGED: frozenset({"field_ids"}),
    CaseEventType.DROPDOWN_VALUE_CHANGED: frozenset(
        {"dropdown_definition_id", "dropdown_option_ids"}
    ),
}
"""The filters each event type accepts; every other type accepts none."""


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

    def active(self) -> dict[str, Any]:
        """The filters that are set, by name (see ``EVENT_FILTER_DATA_PATHS``)."""
        return self.model_dump(mode="json", exclude_defaults=True)

    def is_empty(self) -> bool:
        return not self.active()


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

    # Set only by ``from_stored``, for anchors read from storage or a Git spec.
    _has_unsupported_filters: bool = PrivateAttr(default=False)
    _allow_empty_required_filters: bool = PrivateAttr(default=False)
    _timestamp_path: str = PrivateAttr(default="created_at")
    _stored_field_filters: dict[str, Any] = PrivateAttr(default_factory=dict)

    @classmethod
    def from_stored(
        cls,
        event_type: CaseEventType,
        *,
        timestamp_path: str = "created_at",
        field_filters: Mapping[str, Any] | None = None,
        selection: CaseDurationAnchorSelection = CaseDurationAnchorSelection.FIRST,
    ) -> CaseDurationEventAnchor:
        """An event anchor from its stored form, legacy filters included.

        The raw filters are kept on the anchor, so storing it again writes
        them as they were.
        """
        raw_filters = dict(field_filters or {})
        filters, has_unsupported_filters = filters_from_storage(event_type, raw_filters)
        allow_empty_required_filters = False
        anchor: CaseDurationEventAnchor | None = None
        if not has_unsupported_filters:
            try:
                anchor = cls(
                    event_type=event_type, filters=filters, selection=selection
                )
            except ValueError:
                if not raw_filters and filters.is_empty():
                    allow_empty_required_filters = True
                else:
                    has_unsupported_filters = True
        if anchor is None:
            anchor = cls.model_construct(
                event_type=event_type, filters=filters, selection=selection
            )
        anchor._has_unsupported_filters = has_unsupported_filters
        anchor._allow_empty_required_filters = allow_empty_required_filters
        anchor._timestamp_path = timestamp_path
        anchor._stored_field_filters = raw_filters
        return anchor

    @property
    def timestamp_path(self) -> str:
        """The event path the match's time is read from: ``created_at``,
        unless a legacy anchor stored another."""
        return self._timestamp_path

    @property
    def has_unsupported_filters(self) -> bool:
        """Whether the stored filters are ones the typed filters can't hold."""
        return self._has_unsupported_filters

    @property
    def stored_field_filters(self) -> dict[str, Any]:
        """The filters as they are stored: the stored ones as read, legacy
        ones included, else the typed filters that are set."""
        if self._stored_field_filters:
            return dict(self._stored_field_filters)
        return self.filters.active()

    @property
    def event_path_filters(self) -> dict[str, Any]:
        """The filters keyed by the case event path each matches, for the
        Python scan of legacy anchors."""
        if self._has_unsupported_filters:
            return dict(self._stored_field_filters)
        return {
            EVENT_FILTER_DATA_PATHS[name]: value
            for name, value in self.filters.active().items()
        }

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
        allowed = _FILTERS_BY_EVENT_TYPE.get(self.event_type, frozenset())
        if unsupported := set(filters.active()) - allowed:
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


def filters_from_storage(
    event_type: CaseEventType, raw_filters: Mapping[str, Any]
) -> tuple[CaseDurationEventFilters, bool]:
    """Typed filters from stored ones, and whether the stored ones are
    unsupported: legacy filters SQL can't match."""
    if not raw_filters:
        return CaseDurationEventFilters(), False

    if raw_filters.keys() <= EVENT_FILTER_DATA_PATHS.keys():
        try:
            return CaseDurationEventFilters.model_validate(raw_filters), False
        except ValidationError:
            # Typed keys with values of the wrong shape (a hand-edited Git
            # spec, say) are treated like any other filter SQL can't match.
            return CaseDurationEventFilters(), True

    filters = _path_filters_to_typed(event_type, raw_filters)
    if filters is not None:
        return filters, False
    return CaseDurationEventFilters(), True


def _path_filters_to_typed(
    event_type: CaseEventType, raw_filters: Mapping[str, Any]
) -> CaseDurationEventFilters | None:
    """Typed filters from filters stored by event path, when they name
    exactly the paths of the event type's typed filters."""
    names = _FILTERS_BY_EVENT_TYPE.get(event_type, frozenset())
    if not names or raw_filters.keys() != {
        EVENT_FILTER_DATA_PATHS[name] for name in names
    }:
        return None
    values: dict[str, str | list[str]] = {}
    for name in names:
        raw_value = raw_filters[EVENT_FILTER_DATA_PATHS[name]]
        if name == "dropdown_definition_id":
            if not isinstance(raw_value, str):
                return None
            values[name] = raw_value
        elif items := _string_values(raw_value):
            values[name] = items
        else:
            return None
    return CaseDurationEventFilters.model_validate(values)


def _string_values(value: Any) -> list[str]:
    """The strings of a stored filter value: one string, or a list's strings."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list | tuple):
        return [item for item in value if isinstance(item, str)]
    return []


_CREATION_VALUE_FIELDS = (
    f"{', '.join(sorted(CREATED_LINE_FIXED_FIELDS))}, custom fields "
    f"(field:<ref>) and task:*:<attribute> for "
    f"{', '.join(sorted(TASK_CREATED_LINE_ATTRIBUTES))}"
)
"""The fields with values set at creation, for ``ignore_creation`` text."""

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

    @field_validator("types")
    @classmethod
    def validate_types(cls, value: list[ChangeActorType]) -> list[ChangeActorType]:
        # Change sets never record an unknown actor, so it would match nothing.
        if ChangeActorType.UNKNOWN in value:
            raise ValueError("Actor type 'unknown' matches no change")
        return value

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
            "Skip the values a case or task was created with, so only later "
            'changes match. For example, with to_values ["high"], a case '
            "created with high priority doesn't match until its priority "
            f"changes. Only {_CREATION_VALUE_FIELDS} have values set at "
            "creation."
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
        return canonical_change_field(value)

    @model_validator(mode="after")
    def validate_ignore_creation(self) -> CaseDurationChangeAnchor:
        if self.ignore_creation and not field_has_creation_lines(self.field):
            raise ValueError(
                f"{self.field} has no values set at creation; "
                f"ignore_creation applies only to {_CREATION_VALUE_FIELDS}"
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


def canonical_change_field(value: str) -> str:
    """A change anchor's field in canonical form, as change line keys write
    it (lowercase UUIDs, for example).

    Raises:
        ValueError: If the field names no field a change anchor can match.
    """
    if (parsed := parse_change_field(value)) is not None:
        return format_change_field(parsed)
    if value.startswith("task:*:"):
        attributes = ", ".join(sorted(TASK_CHANGE_ATTRIBUTES))
        raise ValueError(f"Task attribute must be one of: {attributes}")
    raise ValueError(f"Unsupported change anchor field: {value}")


def is_legacy_anchor(
    anchor: CaseDurationEventAnchor | CaseDurationChangeAnchor,
) -> bool:
    """Whether an anchor is a legacy event anchor (see ``is_legacy``)."""
    return isinstance(anchor, CaseDurationEventAnchor) and anchor.is_legacy


def has_legacy_anchor(
    start: CaseDurationEventAnchor | CaseDurationChangeAnchor,
    end: CaseDurationEventAnchor | CaseDurationChangeAnchor,
) -> bool:
    """Whether either side is legacy, so the pair is matched by the Python
    scan of case events and neither side can be a change anchor."""
    return is_legacy_anchor(start) or is_legacy_anchor(end)


def anchor_event_types(
    anchor: CaseDurationEventAnchor,
) -> tuple[CaseEventType, ...]:
    """The event types an anchor matches: a status change also matches the
    close and reopen events, which are status changes too."""
    if anchor.event_type is CaseEventType.STATUS_CHANGED:
        return (
            CaseEventType.STATUS_CHANGED,
            CaseEventType.CASE_CLOSED,
            CaseEventType.CASE_REOPENED,
        )
    return (anchor.event_type,)


def field_has_creation_lines(field: str) -> bool:
    """Whether creating a case can write a change line for ``field``."""
    parsed = parse_change_field(field)
    return parsed is not None and has_creation_lines(parsed)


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


class CaseDurationCapabilities(BaseModel):
    """What duration definitions this deployment can store."""

    change_anchors: bool = Field(
        ...,
        description=(
            "Whether definitions can use change anchors (kind: change). False "
            "until the upgrade finishes moving existing durations, about a "
            "day after upgrading; until then, writes with a change anchor are "
            "rejected and event anchors are stored as given."
        ),
    )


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
            "The case's stored duration record ID for this definition. When the "
            "case has no stored record, the duration definition's ID, the same "
            "as definition_id."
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

    @classmethod
    def from_matches(
        cls,
        definition: ComputedDefinition,
        start: EventMatch | None,
        end: EventMatch | None,
    ) -> CaseDurationComputation:
        """One definition's duration from its start and end matches.

        An end before the start is dropped, so the duration stays open.
        """
        started_at = start.at if start else None
        ended_at = end.at if end else None
        if started_at and ended_at and ended_at < started_at:
            end = None
            ended_at = None
        return cls(
            duration_id=definition.id,
            name=definition.name,
            description=definition.description,
            start_event_id=start.event_id if start else None,
            end_event_id=end.event_id if end else None,
            started_at=started_at,
            ended_at=ended_at,
            duration=ended_at - started_at if started_at and ended_at else None,
        )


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
