"""Validated matching and result options for structured case search."""

from __future__ import annotations

from datetime import datetime, time
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from tracecat_ee.cases.views.types import BuiltinCaseViewId

from tracecat.cases.constants import (
    MAX_DURATION_DEFINITION_IDS,
    MAX_PAYLOAD_FIELDS,
    MAX_PAYLOAD_PATH_KEYS,
    MAX_PAYLOAD_PATHS,
)
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.pagination import CursorPaginationParams
from tracecat.query.aggregations import IANA_TIMEZONES
from tracecat.query.filters import (
    MAX_FILTER_CONDITIONS,
    MAX_FILTER_DEPTH,
    MAX_FILTER_VALUES,
    Filter,
    FilterOp,
)
from tracecat.query.lexical import (
    literal_search_pattern,
    parse_full_text_query,
    resolve_search_columns,
)
from tracecat.query.lexical_types import SearchMode
from tracecat.query.resolver import FieldKind

MAX_RELATIVE_WINDOW_AMOUNT = 1000

type CaseSearchOrder = Literal[
    "relevance",
    "created_at",
    "updated_at",
    "priority",
    "severity",
    "verdict",
    "status",
    "tasks",
    "id",
    "short_id",
    "assignee",
    "tags",
]


class CaseFilterField(BaseModel):
    """Server-defined operators and input metadata for one searchable field."""

    field: str
    label: str
    kind: FieldKind
    operators: list[FilterOp]
    choices: list[str] | None = Field(default=None)
    range_choices: list[str] | None = Field(default=None)
    input_type: Literal["text", "number", "date", "datetime-local"] = Field(
        default="text"
    )


class CaseFilterMetadata(BaseModel):
    """Discoverable filter fields and shared query limits."""

    fields: list[CaseFilterField]
    max_depth: int = Field(default=MAX_FILTER_DEPTH)
    max_conditions: int = Field(default=MAX_FILTER_CONDITIONS)
    max_values: int = Field(default=MAX_FILTER_VALUES)


class RelativeTimeUnit(StrEnum):
    """Calendar units a relative time window can count back in."""

    HOUR = "hour"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"


class RelativeTimeWindow(BaseModel):
    """A time range that ends now, such as "the last 30 days".

    The database resolves the start each time a query runs, so a saved view
    keeps meaning "the last 30 days" instead of a fixed date. Months use
    calendar arithmetic: one month before 31 March is 28 or 29 February.
    """

    model_config = ConfigDict(extra="forbid")

    amount: int = Field(ge=1, le=MAX_RELATIVE_WINDOW_AMOUNT)
    unit: RelativeTimeUnit


class TimeOfDayWindow(BaseModel):
    """A daily wall-clock time range, such as business hours (09:00–17:00).

    Converts each timestamp to local wall-clock time in ``timezone`` (applying
    the date's DST offset automatically) and matches ``[start, end)``. When
    ``start > end`` (for example ``17:00`` to ``09:00``), the window wraps
    across midnight and matches ``local_time >= start OR local_time < end``.
    """

    model_config = ConfigDict(extra="forbid")

    start: time = Field(
        description="Inclusive local start time of day (HH:MM or HH:MM:SS)."
    )
    end: time = Field(
        description=(
            "Exclusive local end time of day (HH:MM or HH:MM:SS). When earlier "
            "than start, the window wraps across midnight."
        )
    )
    timezone: str = Field(
        default="UTC",
        min_length=1,
        description=(
            "IANA timezone name used to convert timestamps to local wall-clock "
            "time (for example 'America/New_York' or 'UTC')."
        ),
    )

    @field_validator("start", "end")
    @classmethod
    def reject_time_tzinfo(cls, value: time) -> time:
        """Require naive wall-clock times; timezone is given once as an IANA name."""
        if value.tzinfo is not None:
            raise ValueError(
                "Time-of-day bounds must not include a timezone offset; "
                "use the timezone field instead"
            )
        return value

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        """Accept only valid IANA timezone names."""
        if "\x00" in value or value not in IANA_TIMEZONES:
            raise ValueError(f"unknown IANA timezone {value!r}")
        return value

    @model_validator(mode="after")
    def validate_non_empty_window(self) -> Self:
        """Reject zero-width windows where start equals end."""
        if self.start == self.end:
            raise ValueError("start and end must differ")
        return self


def check_relevance_order(
    search_mode: SearchMode | None, order_by: str | None, sort: str | None
) -> None:
    """Reject an order that relevance ranking cannot produce.

    Full-text search sorts by relevance unless an explicit column is given.
    Relevance needs a full-text term and always sorts descending. Searches and
    saved views both use this rule.

    Raises:
        ValueError: The order does not fit the search.
    """
    relevance = order_by == "relevance" or (
        order_by is None and search_mode == SearchMode.FULL_TEXT
    )
    if relevance and search_mode != SearchMode.FULL_TEXT:
        raise ValueError("Relevance ordering requires full_text search")
    if relevance and sort == "asc":
        raise ValueError("Relevance ordering must be descending")


type CaseQueryErrorCode = Literal["current_user_required"]


class CaseQueryErrorDetail(BaseModel):
    """A case query error with a machine-readable code."""

    code: CaseQueryErrorCode
    message: str


class CaseQueryErrorResponse(BaseModel):
    """A rejected case query: a plain message, or a typed error."""

    detail: str | CaseQueryErrorDetail


class CaseCriteria(BaseModel):
    """Matching criteria shared by case search, status counts, and saved views.

    Explicit text, identity, and hierarchy constraints are combined with
    ``filters`` using AND. Workspace and entitlement checks belong to the
    service and cannot be supplied or negated by this request.

    Tag membership uses existing filter nodes: ``in`` matches any tag, an
    ``and`` of ``contains`` conditions requires all tags, and ``not`` around
    ``in`` excludes the selected tags. ``is_null`` matches no tags.

    Scalar dropdown/custom-field exclusions retain SQL NULL semantics:
    ``ne``, ``not_in``, and negated comparisons exclude unset values. Include
    unset values explicitly with an ``or`` containing ``is_null``.
    """

    model_config = ConfigDict(extra="forbid")

    filters: Filter | None = Field(
        default=None,
        description='AND/OR/NOT conditions. Payload scalar equality uses field="payload.metadata.product.vendor_name", op="eq", value="Microsoft". Dot-separated literal keys or numeric array indices; keys containing dots are unsupported. Equality preserves JSON types. Payload is_null matches a missing path; explicit JSON null is a present value. Exclusions omit missing paths unless ORed with is_null.',
    )
    search_term: str | None = Field(default=None, max_length=1000)
    search_mode: SearchMode | None = Field(
        default=None,
        description="Explicit word/phrase or escaped substring search. Omitted mode retains legacy matching and ordering.",
    )
    search_columns: list[Literal["summary", "description"]] | None = Field(
        default=None, min_length=1, max_length=2
    )
    short_id: str | None = Field(default=None, max_length=1000)
    case_id: UUID | None = Field(default=None)
    hierarchy: Literal["all", "top_level"] = Field(default="all")
    parent_id: UUID | None = Field(default=None)
    status: list[CaseStatus] | None = Field(default=None)
    priority: list[CasePriority] | None = Field(default=None)
    severity: list[CaseSeverity] | None = Field(default=None)
    assignee_id: list[UUID | Literal["unassigned", "__UNASSIGNED__", "me"]] | None = (
        Field(
            default=None,
            description='User IDs, "unassigned", or "me" for the requesting user.',
        )
    )
    exclude_assignee_id: (
        list[UUID | Literal["unassigned", "__UNASSIGNED__", "me"]] | None
    ) = Field(
        default=None,
        description=(
            'User IDs, "unassigned", or "me" to exclude. Excluding users keeps '
            'unassigned cases unless "unassigned" is also excluded.'
        ),
    )
    created_by: list[UUID | Literal["me"]] | None = Field(
        default=None,
        max_length=MAX_FILTER_VALUES,
        description=(
            'Users who created the case, or "me" for the requesting user. '
            "A case a workflow or agent created on a user's behalf counts as "
            "that user's. Scheduled, webhook, and other runs with no user "
            "record no creator, so their cases never match."
        ),
    )
    tags: list[str] | None = Field(default=None, max_length=1000)
    exclude_tags: list[str] | None = Field(
        default=None,
        max_length=1000,
        description=(
            "Tag IDs, refs, or names to exclude. Matches cases that have none "
            "of the specified tags, including untagged cases."
        ),
    )
    dropdown: list[str] | None = Field(default=None, max_length=50)
    exclude_dropdown: list[str] | None = Field(
        default=None,
        max_length=50,
        description=(
            "Dropdown definition_ref:option_ref selections to exclude. Matches "
            "cases with a different option or without the dropdown set."
        ),
    )
    start_time: datetime | None = Field(default=None)
    end_time: datetime | None = Field(default=None)
    created_within: RelativeTimeWindow | None = Field(
        default=None,
        description="Created within this window, ending at the time the query runs.",
    )
    created_time_of_day: TimeOfDayWindow | None = Field(
        default=None,
        description=(
            "Filter by daily wall-clock creation time in an IANA timezone "
            "(for example business hours 09:00–17:00). Combines with date filters."
        ),
    )
    updated_after: datetime | None = Field(default=None)
    updated_before: datetime | None = Field(default=None)
    updated_within: RelativeTimeWindow | None = Field(
        default=None,
        description="Updated within this window, ending at the time the query runs.",
    )

    @field_validator("search_term", "short_id")
    @classmethod
    def reject_nul(cls, value: str | None) -> str | None:
        """Reject text values that PostgreSQL cannot represent."""
        if value is not None and "\x00" in value:
            raise ValueError("Search values cannot contain null bytes")
        return value

    @model_validator(mode="after")
    def validate_hierarchy(self) -> Self:
        """Reject the incompatible parent and top-level search constraints."""
        if self.parent_id is not None and self.hierarchy == "top_level":
            raise ValueError("parent_id cannot be combined with hierarchy=top_level")
        if self.created_within is not None and (
            self.start_time is not None or self.end_time is not None
        ):
            raise ValueError(
                "created_within cannot be combined with start_time or end_time"
            )
        if self.updated_within is not None and (
            self.updated_after is not None or self.updated_before is not None
        ):
            raise ValueError(
                "updated_within cannot be combined with updated_after or updated_before"
            )
        if self.search_mode is not None:
            if self.search_term is None:
                raise ValueError("search_mode requires search_term")
            if self.search_mode == SearchMode.FULL_TEXT:
                parse_full_text_query(self.search_term)
            else:
                literal_search_pattern(self.search_term)
            resolve_search_columns(
                "all_columns"
                if self.search_columns is None
                else tuple(self.search_columns),
                ("summary", "description"),
            )
        elif self.search_columns is not None:
            raise ValueError("search_columns requires an explicit search_mode")
        return self


class CaseQuery(CaseCriteria):
    """Case criteria as a request runs them: on their own or through a view."""

    view_id: UUID | BuiltinCaseViewId | None = Field(
        default=None,
        description=(
            "Run a saved case view. The view supplies the matching criteria; "
            "the request may add a `filters` tree, which is ANDed with the view's, "
            "and other matching fields are rejected. Pagination, result options, "
            "and order_by/sort still apply; order_by overrides the view's order."
        ),
    )
    match_none: bool = Field(
        default=False, description="The ordinary filter population matches no cases."
    )
    cap_broad_matches: bool = Field(
        default=False,
        description=(
            "Bound the work for a search_mode search that matches more than "
            "10,000 cases. Search status counts stop at 10,000 and report "
            "capped, and relevance order ranks only the 10,000 newest matches; "
            "older matches are left out. Column orders still return every "
            "match, and include_count's total_estimate stays exact."
        ),
    )


class CaseSearchRequest(CaseQuery, CursorPaginationParams):
    """A case query with pagination, sorting, and independent result details."""

    order_by: CaseSearchOrder | None = Field(default=None)
    sort: Literal["asc", "desc"] | None = Field(default=None)
    include_rows: bool = Field(default=False)
    field_ids: list[str] | None = Field(default=None)
    include_durations: bool = Field(default=False)
    duration_definition_ids: list[UUID] | None = Field(
        default=None,
        max_length=MAX_DURATION_DEFINITION_IDS,
        description=(
            "Compute only these duration definitions; giving them turns on "
            "include_durations. Omit to compute every definition; unknown IDs "
            "are ignored."
        ),
    )
    include_payload: bool = Field(default=False)
    payload_fields: list[str] | None = Field(
        default=None, max_length=MAX_PAYLOAD_FIELDS
    )
    payload_paths: (
        list[
            Annotated[list[str], Field(min_length=1, max_length=MAX_PAYLOAD_PATH_KEYS)]
        ]
        | None
    ) = Field(default=None, max_length=MAX_PAYLOAD_PATHS)
    include_count: bool = Field(default=True)
    promote_exact_match: bool = Field(
        default=False,
        description="Place complete case references before filtered text matches within the authorized workspace.",
    )

    @model_validator(mode="after")
    def durations_for_definition_ids(self) -> Self:
        """Definition IDs ask for durations, so they turn them on."""
        if self.duration_definition_ids is not None:
            self.include_durations = True
        return self

    @model_validator(mode="after")
    def validate_relevance(self) -> Self:
        """Relevance is a descending full-text order; explicit columns keep theirs.

        A request naming a view is checked after the view is resolved, since
        the view supplies the search mode.
        """
        if self.view_id is None:
            check_relevance_order(self.search_mode, self.order_by, self.sort)
        return self
