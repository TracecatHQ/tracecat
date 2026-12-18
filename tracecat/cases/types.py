"""Typed contracts for resolving case query fields."""

from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import FromClause

from tracecat.cases.enums import CaseFieldKind
from tracecat.query.resolver import ResolvedAggregationField
from tracecat.tables.enums import SqlType

# Requested object keys; None selects the complete value at a key.
type PayloadSelection = dict[str, PayloadSelection | None]


@dataclass(frozen=True, slots=True)
class ResolvedCaseTag:
    """Workspace-owned tag identity resolved for a search filter."""

    id: UUID
    ref: str


@dataclass(frozen=True, slots=True)
class CaseFieldJoinSpec:
    """A join required to use a case field in an aggregation."""

    key: str
    target: FromClause
    onclause: ColumnElement[bool]
    is_outer: bool = True


@dataclass(frozen=True, slots=True)
class ResolvedCaseAggregationField:
    """A case aggregation field and its optional backing-table join."""

    field: ResolvedAggregationField
    join: CaseFieldJoinSpec | None = None


@dataclass(frozen=True, slots=True)
class CustomFieldDefinition:
    """Validated custom-field metadata used to construct SQL expressions."""

    name: str
    physical_name: str
    sql_type: SqlType
    kind: CaseFieldKind | None
    options: tuple[str, ...] | None


@dataclass(frozen=True, slots=True)
class CaseOverrides:
    """Which of a case's events were overridden, and which did the overriding."""

    overriders: dict[UUID, UUID]
    """The change set of the first person to override each event, by event ID."""
    override_event_ids: set[UUID]
    """The events that overrode another."""


type FixedFieldLineKey = Literal[
    "status",
    "priority",
    "severity",
    "verdict",
    "assignee",
    "summary",
    "description",
    "payload",
    "parent",
]


class CaseSnapshotTagDict(TypedDict):
    """JSON representation of a tag entry inside a stored case snapshot."""

    id: str
    ref: str


class CaseSnapshotDropdownDict(TypedDict):
    """JSON representation of a dropdown entry inside a stored case snapshot."""

    ref: str
    option_id: NotRequired[Any]


class CaseSnapshotDict(TypedDict, total=False):
    """Mutable JSON snapshot dictionary replayed from change lines."""

    id: Any
    case_number: int | None
    status: Any
    priority: Any
    severity: Any
    verdict: Any
    assignee_id: Any
    parent_id: Any
    case_type_version_id: Any
    summary: Any
    description: Any
    payload: Any
    fields: dict[str, Any]
    tags: list[CaseSnapshotTagDict]
    dropdowns: dict[str, CaseSnapshotDropdownDict]
