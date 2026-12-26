"""Canonical case query preparation, cursor execution, and count semantics."""

from __future__ import annotations

import dataclasses
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import cast, func, or_, select
from sqlalchemy.dialects.postgresql import INTERVAL
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction
from sqlalchemy.orm import load_only, raiseload, selectinload
from sqlalchemy.sql.base import ExecutableOption
from sqlalchemy.sql.elements import ColumnElement

from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.cases import text_search_indexes
from tracecat.cases.dropdowns.schemas import CaseDropdownValueRead
from tracecat.cases.durations.schemas import CaseDurationRead
from tracecat.cases.durations.service import CaseDurationService
from tracecat.cases.enums import (
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseTaskStatus,
    CaseVerdict,
)
from tracecat.cases.exact_search import (
    MAX_CASE_NUMBER,
    SHORT_ID_PATTERN,
    prepare_exact_case_match,
)
from tracecat.cases.hierarchy import TOP_LEVEL, CaseHierarchyService
from tracecat.cases.query import (
    CUSTOM_FIELD_PREFIX,
    CaseFieldResolver,
    case_payload_projection,
)
from tracecat.cases.rows.hydration import CaseRowHydrator
from tracecat.cases.schemas import (
    CaseReadMinimal,
    CaseSearchAggregateRead,
    CaseSearchMatchRead,
    CaseStatusGroupCounts,
)
from tracecat.cases.search_adapters import (
    UNASSIGNED_IDENTIFIERS,
    iter_case_filter_conditions,
    legacy_case_filters,
    parse_dropdown_entry,
    requesting_user_id,
    resolve_user_refs,
)
from tracecat.cases.search_bounds import (
    DIRECT_JOIN_HASH_PLAN,
    CaseViewFilter,
    aggregate_read,
    build_view_joined_case_select,
    capped_status_counts,
    fetch_filtered_view_match_ids,
    fetch_view_match_ids,
    matches_more_than_cap,
    ordered_probe_fills_page,
    ranks_newest_matches,
    relevance_window_start,
    status_count_columns,
    window_anchor,
)
from tracecat.cases.search_metadata import validate_case_filter_metadata
from tracecat.cases.search_schemas import (
    CaseQuery,
    CaseSearchRequest,
    RelativeTimeWindow,
    TimeOfDayWindow,
)
from tracecat.cases.sorting import case_relationship_sort_key
from tracecat.cases.tags.schemas import CaseTagRead
from tracecat.cases.tags.search import resolve_case_tag_filters
from tracecat.cases.text_search import (
    CASE_SEARCH_SOURCE,
    SEARCH_PLANNER_SETTINGS,
    CaseTextExpressions,
    CaseTextQuery,
    build_case_text_expressions,
    case_search_execution_context,
    case_substring_match,
    get_case_search_excerpts,
    parse_case_text_query,
    validate_case_text_lexemes,
)
from tracecat.db.models import Case, CaseDropdownValue, CaseTableRow, CaseTag, CaseTask
from tracecat.exceptions import TracecatValidationError
from tracecat.pagination import (
    CursorPaginatedResponse,
    PageParams,
    PaginationError,
    cursor_seek,
    paginate,
)
from tracecat.query.compiler import compile_filter
from tracecat.query.execution import transaction_settings
from tracecat.query.filters import Filter
from tracecat.query.lexical_types import SearchMatchMetadata, SearchMode
from tracecat.service import BaseWorkspaceService

if TYPE_CHECKING:
    from tracecat.cases.service import CaseFieldsService

# Semantic sort order for enum-backed case fields.
CASE_PRIORITY_SORT_ORDER = tuple(priority.value for priority in CasePriority)
CASE_SEVERITY_SORT_ORDER = tuple(severity.value for severity in CaseSeverity)
CASE_STATUS_SORT_ORDER = tuple(status.value for status in CaseStatus)
CASE_VERDICT_SORT_ORDER = tuple(verdict.value for verdict in CaseVerdict)
# Every short ID is this prefix and zero-padded digits, such as CASE-0042.
_SHORT_ID_PREFIX = "CASE-"
# A suffix of the prefix (or none), then digits: the tail of a short ID.
_SHORT_ID_FRAGMENT = re.compile(r"(?:(?:CASE|ASE|SE|E)?-)?[0-9]+", re.IGNORECASE)
# At least three consecutive ASCII alphanumerics give pg_trgm a usable trigram.
_USABLE_TRIGRAM = re.compile(r"[A-Za-z0-9]{3}")


def parse_case_short_id(value: str) -> int | None:
    """Return the case number for a short ID like ``CASE-0042`` or ``42``."""
    if match := SHORT_ID_PATTERN.match(value.strip()):
        return int(match.group(1))
    return None


def _enum_sort_expr(
    column: Any, ordered_values: Sequence[str], *, nullable: bool = False
) -> ColumnElement[int]:
    """Build a SQL expression that sorts enum/text values by semantic order.

    With ``nullable``, unset values rank as NULL so they sort last in both
    directions instead of after every value.
    """
    return sa.case(
        *[
            (column == enum_value, index)
            for index, enum_value in enumerate(ordered_values)
        ],
        else_=None if nullable else len(ordered_values),
    )


def relative_window_start(
    window: RelativeTimeWindow, anchor: ColumnElement[Any] | None = None
) -> ColumnElement[Any]:
    """Return SQL for ``anchor - window``, using calendar arithmetic for months.

    The window is one bound interval such as ``'1 month'``, so its value is the
    same on every page and the pagination cursor fingerprint matches. One month
    before 31 March is 28 or 29 February, as Postgres interval math gives.

    Args:
        window: The relative window.
        anchor: When the window ends; ``now()`` unless a test pins it.
    """
    interval = sa.cast(sa.literal(f"{window.amount} {window.unit.value}"), INTERVAL)
    return (func.now() if anchor is None else anchor) - interval


def time_of_day_predicate(
    column: ColumnElement[Any],
    window: TimeOfDayWindow,
) -> ColumnElement[bool]:
    """Match rows whose local wall-clock time in ``window.timezone`` is in [start, end).

    When ``start > end``, the window wraps across midnight and matches
    ``local_time >= start OR local_time < end``.
    """
    local_time = sa.cast(func.timezone(window.timezone, column), sa.Time())
    if window.start < window.end:
        return sa.and_(local_time >= window.start, local_time < window.end)
    return sa.or_(local_time >= window.start, local_time < window.end)


def _require_resolved_view(query: CaseQuery) -> None:
    """Fail loudly if a saved view reaches the search layer unresolved.

    ``CasesService`` resolves ``view_id`` through ``CaseViewsService``; the
    search layer would otherwise silently ignore it.
    """
    if query.view_id is not None:
        raise ValueError("Resolve view_id with CaseViewsService before searching")


def _may_occur_in_short_id(term: str) -> bool:
    """Return whether ``term`` can be a case-insensitive part of ``CASE-0042``.

    A short ID is ``CASE-`` followed by digits, so a substring of one is part
    of ``CASE-``, or a suffix of ``CASE-`` followed by digits.
    """
    return (
        term.upper() in _SHORT_ID_PREFIX
        or _SHORT_ID_FRAGMENT.fullmatch(term) is not None
    )


async def _is_case_row_security_active(session: AsyncSession) -> bool:
    """Return whether PostgreSQL enforces row-level security on public.\"case\".

    When false (table owner without FORCE ROW LEVEL SECURITY, or a BYPASSRLS
    role), PostgreSQL already pushes non-leakproof text operators into GIN and
    trigram indexes directly on ``"case"``. Non-owner roles always have row
    security active even when ``app.rls_bypass`` is ``on``, so they route
    through the search views.
    """
    return bool(
        await session.scalar(sa.text("SELECT row_security_active('public.\"case\"')"))
    )


def _date_range_bounds(
    request: CaseSearchRequest,
    *,
    sort_column: str,
) -> list[ColumnElement[bool]]:
    """Return only the request's own bounds on the date sort column."""
    if sort_column == "created_at":
        date_col = Case.created_at
        lower, upper, within = (
            request.start_time,
            request.end_time,
            request.created_within,
        )
    else:
        date_col = Case.updated_at
        lower, upper, within = (
            request.updated_after,
            request.updated_before,
            request.updated_within,
        )
    bounds: list[ColumnElement[bool]] = []
    if lower is not None:
        bounds.append(date_col >= lower)
    if upper is not None:
        bounds.append(date_col <= upper)
    if within is not None:
        bounds.append(date_col.between(relative_window_start(within), func.now()))
    return bounds


def _use_text_index_only_for_view_match_ids(
    query: CaseQuery, *, lexical: CaseTextQuery | None
) -> bool:
    """Whether ``fetch_view_match_ids`` should run under ``_TEXT_INDEX_ONLY``.

    Under ``LIMIT 10001``, PostgreSQL 15 and 16 can otherwise choose a
    single-threaded sequential scan when another workspace holds many matches.
    Leave sequential scans enabled when the query is not full text and either
    lacks a usable trigram or can match an unindexed formatted short ID.
    """
    if lexical is not None and lexical.mode == SearchMode.FULL_TEXT:
        return True
    term = query.search_term or ""
    return _USABLE_TRIGRAM.search(term) is not None and not _may_occur_in_short_id(term)


def case_legacy_search_predicate(
    term: str, *, use_views: bool = False
) -> ColumnElement[bool]:
    """Build the omitted-mode substring + identifier search predicate."""
    case_number_col = (
        CASE_SEARCH_SOURCE.c.case_number if use_views else Case.case_number
    )
    case_id_col = CASE_SEARCH_SOURCE.c.id if use_views else Case.id
    # Same matches as ILIKE on each field. From three characters they are
    # found through the trigram indexes instead of reading the workspace.
    search_conditions: list[ColumnElement[bool]] = [
        case_substring_match(term, use_views=use_views)
    ]
    # The formatted short ID has no index. Leaving it out when it cannot
    # match keeps the OR above fully index-backed for ordinary words.
    if _may_occur_in_short_id(term):
        case_number_text = cast(case_number_col, sa.String)
        short_id_expr = func.concat(
            _SHORT_ID_PREFIX,
            func.lpad(
                case_number_text,
                func.greatest(4, func.length(case_number_text)),
                "0",
            ),
        )
        search_conditions.append(
            short_id_expr.icontains(term, autoescape=True, escape="\\")
        )
    case_number = parse_case_short_id(term)
    if case_number is not None and case_number <= MAX_CASE_NUMBER:
        search_conditions.append(case_number_col == case_number)
    try:
        search_conditions.append(case_id_col == uuid.UUID(term.strip()))
    except ValueError:
        pass
    return or_(*search_conditions)


def case_identity_predicates(
    query: CaseQuery, *, include_legacy_text: bool = True
) -> list[ColumnElement[bool]]:
    """Build literal text and exact-ID predicates independent of boolean filters."""
    filters: list[ColumnElement[bool]] = []
    if query.case_id is not None:
        filters.append(Case.id == query.case_id)
    if include_legacy_text and query.search_term and query.search_mode is None:
        filters.append(case_legacy_search_predicate(query.search_term))

    if query.short_id:
        normalized_short_id = query.short_id.strip().upper()
        match = SHORT_ID_PATTERN.match(normalized_short_id)
        if not match:
            raise ValueError("Short ID must match CASE-<number> or <number>")

        short_id_number = int(match.group(1))
        if short_id_number > MAX_CASE_NUMBER:
            raise ValueError(f"Short ID number cannot exceed {MAX_CASE_NUMBER}")
        filters.append(Case.case_number == short_id_number)

    return filters


class CaseSearchService(BaseWorkspaceService):
    """Execute validated case queries with one compiler and page hydrator."""

    service_name = "case_search"

    def __init__(
        self,
        session: AsyncSession,
        role: Role,
        *,
        fields: CaseFieldsService,
        hierarchy: CaseHierarchyService,
    ):
        super().__init__(session, role)
        self.fields = fields
        self.hierarchy = hierarchy

    async def legacy_tag_refs(
        self, tag_ids: Sequence[uuid.UUID] | None
    ) -> list[str] | None:
        """Resolve every legacy tag ID within the authorized workspace."""
        if not tag_ids:
            return None
        rows = (
            (
                await self.session.execute(
                    select(CaseTag.id, CaseTag.ref).where(
                        CaseTag.workspace_id == self.workspace_id,
                        CaseTag.id.in_(tag_ids),
                    )
                )
            )
            .tuples()
            .all()
        )
        if set(tag_ids) - {row[0] for row in rows}:
            raise TracecatValidationError("Unknown case tag filter")
        return [row[1] for row in rows]

    async def compatibility_filters(self, query: CaseQuery) -> Filter | None:
        """Translate shipped matching inputs separately from the authored tree."""
        tags = await resolve_case_tag_filters(
            session=self.session, workspace_id=self.workspace_id, tags=query.tags
        )
        exclude_tags = await resolve_case_tag_filters(
            session=self.session,
            workspace_id=self.workspace_id,
            tags=query.exclude_tags,
        )
        dropdowns: dict[str, list[str]] = {}
        for entry in query.dropdown or []:
            try:
                ref, option = parse_dropdown_entry(entry)
            except ValueError as exc:
                raise TracecatValidationError(str(exc)) from exc
            dropdowns.setdefault(ref, []).append(option)
        exclude_dropdowns: dict[str, list[str]] = {}
        for entry in query.exclude_dropdown or []:
            try:
                ref, option = parse_dropdown_entry(entry)
            except ValueError as exc:
                raise TracecatValidationError(str(exc)) from exc
            exclude_dropdowns.setdefault(ref, []).append(option)
        assignees = query.assignee_id or []
        exclude_assignees = query.exclude_assignee_id or []
        user_id = requesting_user_id(self.role)
        return legacy_case_filters(
            status=query.status,
            priority=query.priority,
            severity=query.severity,
            assignee_ids=resolve_user_refs(assignees, user_id=user_id),
            include_unassigned=any(
                value in UNASSIGNED_IDENTIFIERS for value in assignees
            ),
            exclude_assignee_ids=resolve_user_refs(exclude_assignees, user_id=user_id),
            exclude_unassigned=any(
                value in UNASSIGNED_IDENTIFIERS for value in exclude_assignees
            ),
            creator_ids=resolve_user_refs(query.created_by or [], user_id=user_id),
            tag_refs=[tag.ref for tag in tags],
            exclude_tag_refs=[tag.ref for tag in exclude_tags],
            dropdown_filters=dropdowns,
            exclude_dropdown_filters=exclude_dropdowns,
            start_time=query.start_time,
            end_time=query.end_time,
            updated_after=query.updated_after,
            updated_before=query.updated_before,
        )

    async def prepare_resolver(
        self,
        trees: Sequence[Filter | None],
        *,
        case_addons_enabled: bool,
        extra_fields: Sequence[str] = (),
    ) -> CaseFieldResolver:
        """Validate all leaves and load custom schema only when referenced."""
        dropdown_refs = await validate_case_filter_metadata(
            session=self.session,
            workspace_id=self.workspace_id,
            filters=trees,
            case_addons_enabled=case_addons_enabled,
            extra_dropdown_refs=[
                field.removeprefix("dropdowns.")
                for field in extra_fields
                if field.startswith("dropdowns.")
            ],
        )
        referenced_fields = [
            leaf.field for tree in trees for leaf in iter_case_filter_conditions(tree)
        ]
        schema = (
            await self.fields.get_field_schema()
            if any(
                field.startswith(CUSTOM_FIELD_PREFIX)
                for field in (*referenced_fields, *extra_fields)
            )
            else {}
        )
        return CaseFieldResolver(self.workspace_id, schema, dropdown_refs)

    async def prepare_query(
        self,
        query: CaseQuery,
        *,
        case_addons_enabled: bool,
        legacy_filters: Filter | None = None,
        linked_row: tuple[uuid.UUID, uuid.UUID] | None = None,
        exclude_case_id: uuid.UUID | None = None,
        lexical: CaseTextQuery | None = None,
        include_text_predicates: bool = True,
    ) -> list[ColumnElement[bool]]:
        """Keep trusted scope and compatibility constraints outside the user tree."""
        compatibility = await self.compatibility_filters(query)
        trees = (query.filters, compatibility, legacy_filters)
        resolver = await self.prepare_resolver(
            trees, case_addons_enabled=case_addons_enabled
        )
        predicates = [
            Case.workspace_id == self.workspace_id,
            *case_identity_predicates(
                query, include_legacy_text=include_text_predicates
            ),
        ]
        if include_text_predicates and lexical is not None:
            predicates.append(
                build_case_text_expressions(lexical, self.workspace_id).predicate
            )
        predicates.extend(
            compile_filter(tree, resolver) for tree in trees if tree is not None
        )
        # Relative windows resolve in SQL on every run, so a saved view keeps
        # meaning "the last 30 days". Postgres computes now() itself, which keeps
        # the bind values, and so the pagination cursor fingerprint, stable
        # across pages.
        # The window ends now, so future-dated rows do not match.
        if query.created_within is not None:
            predicates.append(
                Case.created_at.between(
                    relative_window_start(query.created_within), func.now()
                )
            )
        if query.created_time_of_day is not None:
            predicates.append(
                time_of_day_predicate(
                    Case.created_at.expression, query.created_time_of_day
                )
            )
        if query.updated_within is not None:
            predicates.append(
                Case.updated_at.between(
                    relative_window_start(query.updated_within), func.now()
                )
            )
        parent_id, top_level_only = await self.hierarchy.resolve_filters(
            parent_id=query.parent_id, hierarchy=query.hierarchy
        )
        if parent_id is not None:
            predicates.append(Case.parent_id == parent_id)
        elif top_level_only:
            predicates.append(Case.parent_id.is_(None))
        if linked_row is not None:
            table_id, row_id = linked_row
            predicates.append(
                Case.id.in_(
                    select(CaseTableRow.case_id).where(
                        CaseTableRow.workspace_id == self.workspace_id,
                        CaseTableRow.table_id == table_id,
                        CaseTableRow.row_id == row_id,
                    )
                )
            )
        if exclude_case_id is not None:
            predicates.append(Case.id != exclude_case_id)
        return predicates

    async def _prepare_view_filter(
        self,
        query: CaseQuery,
        *,
        lexical: CaseTextQuery | None,
        collect: bool = True,
        use_vocabulary_view: bool = True,
    ) -> tuple[
        CaseViewFilter | None,
        CaseTextExpressions | None,
        CaseTextExpressions | None,
    ]:
        """Build view/row text predicates, optionally collecting matching IDs."""
        if lexical is not None:
            text_expressions = build_case_text_expressions(
                lexical, self.workspace_id, use_views=True
            )
            row_expressions = build_case_text_expressions(
                lexical,
                self.workspace_id,
                use_views=False,
                use_vocabulary_view=use_vocabulary_view,
            )
            view_predicate = text_expressions.predicate
            row_predicate = row_expressions.predicate
        elif query.search_term:
            text_expressions = None
            row_expressions = None
            view_predicate = case_legacy_search_predicate(
                query.search_term, use_views=True
            )
            row_predicate = case_legacy_search_predicate(
                query.search_term, use_views=False
            )
        else:
            return None, None, None

        if query.match_none:
            view_match_count = 0
            matched_ids: tuple[uuid.UUID, ...] | None = ()
        elif not collect:
            view_match_count = -1
            matched_ids = None
        else:
            view_match_count, matched_ids = await fetch_view_match_ids(
                self.session,
                workspace_id=self.workspace_id,
                view_predicate=view_predicate,
                use_text_index_only=_use_text_index_only_for_view_match_ids(
                    query, lexical=lexical
                ),
            )
        view_filter = CaseViewFilter(
            workspace_id=self.workspace_id,
            view_predicate=view_predicate,
            row_predicate=row_predicate,
            view_match_count=view_match_count,
            matched_ids=matched_ids,
        )
        return view_filter, text_expressions, row_expressions

    async def query_cases(
        self,
        request: CaseSearchRequest,
        *,
        case_addons_enabled: bool,
        legacy_filters: Filter | None = None,
        linked_row: tuple[uuid.UUID, uuid.UUID] | None = None,
        exclude_case_id: uuid.UUID | None = None,
    ) -> CursorPaginatedResponse[CaseReadMinimal]:
        """Own lexical execution/rollback while preserving the legacy read path."""
        _require_resolved_view(request)
        lexical = self.parse_lexical_query(request)
        if lexical is None and not request.search_term:
            return await self._query_cases(
                request,
                case_addons_enabled=case_addons_enabled,
                legacy_filters=legacy_filters,
                linked_row=linked_row,
                exclude_case_id=exclude_case_id,
            )
        if lexical is None:
            # The omitted-mode substring search uses the lexical predicates, so
            # it needs the same planner settings. The savepoint undoes them if
            # the search fails.
            async with (
                self._search_transaction(),
                transaction_settings(self.session, SEARCH_PLANNER_SETTINGS),
            ):
                return await self._query_cases(
                    request,
                    case_addons_enabled=case_addons_enabled,
                    legacy_filters=legacy_filters,
                    linked_row=linked_row,
                    exclude_case_id=exclude_case_id,
                )
        async with (
            self._search_transaction(),
            case_search_execution_context(
                self.session,
                check_readiness=True,
                use_trigram_threshold=any(clause.fuzzy for clause in lexical.clauses),
            ),
        ):
            await validate_case_text_lexemes(self.session, lexical)
            return await self._query_cases(
                request,
                case_addons_enabled=case_addons_enabled,
                legacy_filters=legacy_filters,
                linked_row=linked_row,
                exclude_case_id=exclude_case_id,
                lexical=lexical,
            )

    def _search_transaction(self) -> AsyncSessionTransaction:
        """A savepoint (or transaction) whose rollback undoes search settings."""
        if self.session.in_transaction():
            return self.session.begin_nested()
        return self.session.begin()

    @staticmethod
    def parse_lexical_query(query: CaseQuery) -> CaseTextQuery | None:
        """Separate omitted-mode compatibility from explicit lexical execution."""
        if query.search_mode is None:
            return None
        assert query.search_term is not None
        return parse_case_text_query(
            query.search_term, mode=query.search_mode, columns=query.search_columns
        )

    async def _query_cases(
        self,
        request: CaseSearchRequest,
        *,
        case_addons_enabled: bool,
        legacy_filters: Filter | None = None,
        linked_row: tuple[uuid.UUID, uuid.UUID] | None = None,
        exclude_case_id: uuid.UUID | None = None,
        lexical: CaseTextQuery | None = None,
    ) -> CursorPaginatedResponse[CaseReadMinimal]:
        """Paginate once, then hydrate only the selected page."""
        payload_projection = (
            case_payload_projection(
                request.payload_fields or (), request.payload_paths or ()
            )
            if request.payload_fields or request.payload_paths
            else None
        )
        case_filters = await self.prepare_query(
            request,
            case_addons_enabled=case_addons_enabled,
            legacy_filters=legacy_filters,
            linked_row=linked_row,
            exclude_case_id=exclude_case_id,
            lexical=lexical,
            include_text_predicates=False,
        )
        if request.match_none:
            case_filters.append(sa.false())
        has_extra_case_filters = len(case_filters) > 1
        has_text_search = lexical is not None or bool(request.search_term)
        rls_active = (
            await _is_case_row_security_active(self.session)
            if has_text_search
            else True
        )
        owner_direct = has_text_search and not rls_active

        promote_allowed = request.promote_exact_match and not any(
            (
                request.case_id,
                request.short_id,
                request.parent_id,
                request.hierarchy == "top_level",
                linked_row,
                exclude_case_id,
            )
        )
        (
            view_filter,
            text_expressions,
            row_expressions,
        ) = await self._prepare_view_filter(
            request,
            lexical=lexical,
            collect=False,
            use_vocabulary_view=rls_active,
        )
        canonical_view_filter = view_filter
        exact_match = None
        if promote_allowed:
            exact_check_filters = (
                [*case_filters, view_filter.row_predicate]
                if view_filter is not None
                else case_filters
            )
            exact_match = await prepare_exact_case_match(
                self.session,
                workspace_id=self.workspace_id,
                search_term=request.search_term,
                filters=exact_check_filters,
            )

        # Determine sort column and direction
        sort_column = request.order_by or (
            "relevance" if request.search_mode == SearchMode.FULL_TEXT else "created_at"
        )
        sort_direction = request.sort or "desc"

        # Map computed properties to their underlying columns
        if sort_column == "short_id":
            sort_column = "case_number"

        # Step A: for date-sorted keyword pages without an exact-ID promotion,
        # check whether the first RECENT_PAGE_PROBE_LIMIT rows in sort order
        # (bounded by the request's date range and cursor seek) fill the page.
        # Runs for both logins before any view ID collection.
        date_probe_ran = False
        date_probe_fills = False
        if (
            view_filter is not None
            and sort_column in ("created_at", "updated_at")
            and exact_match is None
            and not request.match_none
        ):
            date_col = (
                Case.created_at if sort_column == "created_at" else Case.updated_at
            )
            probe_ordering: tuple[ColumnElement[Any], ...] = (
                (date_col.asc(), Case.id.asc())
                if sort_direction == "asc"
                else (date_col.desc(), Case.id.desc())
            )
            probe_bounds = _date_range_bounds(request, sort_column=sort_column)
            probe_cursor_valid = True
            if request.cursor is not None:
                try:
                    seek_predicate, probe_ordering = cursor_seek(
                        request.cursor, probe_ordering
                    )
                    probe_bounds.append(seek_predicate)
                except PaginationError:
                    # Skip the probe on malformed or mismatched cursors so
                    # paginate() raises the exact PaginationError.
                    probe_cursor_valid = False
            if probe_cursor_valid:
                date_probe_ran = True
                date_probe_fills = await ordered_probe_fills_page(
                    self.session,
                    workspace_id=self.workspace_id,
                    bounds=probe_bounds,
                    filters=[*case_filters, view_filter.row_predicate],
                    ordering=probe_ordering,
                    page_limit=request.limit,
                )

        # Step B (owner login) / Step A fills (both logins without app count):
        # query "case" directly without touching the search views. Otherwise
        # proceed to Step C (app login view ID collection).
        canonical_case_filters = case_filters
        use_text_index = (
            _use_text_index_only_for_view_match_ids(request, lexical=lexical)
            if view_filter is not None
            else False
        )
        if view_filter is not None and (
            owner_direct or (date_probe_fills and not request.include_count)
        ):
            case_filters = [*case_filters, view_filter.row_predicate]
            view_filter = None
        elif view_filter is not None and not request.match_none:
            if has_extra_case_filters and use_text_index:
                view_match_count, matched_ids = await fetch_filtered_view_match_ids(
                    self.session,
                    case_filters=case_filters,
                    view_filter=view_filter,
                )
            else:
                view_match_count, matched_ids = await fetch_view_match_ids(
                    self.session,
                    workspace_id=self.workspace_id,
                    view_predicate=view_filter.view_predicate,
                    use_text_index_only=use_text_index,
                )
            view_filter = dataclasses.replace(
                view_filter,
                view_match_count=view_match_count,
                matched_ids=matched_ids,
            )

        # Scoring is the expensive part of relevance order, and it grows with
        # every match; a capped search ranks only the newest matches.
        window_start = (
            await relevance_window_start(
                self.session,
                workspace_id=self.workspace_id,
                request=request,
                filters=case_filters,
                view_filter=view_filter,
                has_extra_case_filters=has_extra_case_filters,
            )
            if ranks_newest_matches(request)
            else None
        )
        ordinary_case_filters = case_filters
        if window_start is not None:
            ordinary_case_filters = [*case_filters, Case.created_at >= window_start]

        include_case_addons = case_addons_enabled
        # Keep pagination independent of detail flags and exclude large text /
        # JSON columns. Wildcard raiseload suppresses model-default selectin
        # relationships, including table_rows and unrelated nested collections.
        page_options: tuple[ExecutableOption, ...] = (
            load_only(
                Case.id,
                Case.workspace_id,
                Case.case_number,
                Case.created_at,
                Case.updated_at,
                Case.summary,
                Case.status,
                Case.priority,
                Case.severity,
                Case.verdict,
                Case.assignee_id,
                Case.parent_id,
                raiseload=True,
            ),
            raiseload("*"),
        )

        def _build_page_select(
            *, use_matched_ids: bool
        ) -> tuple[sa.Select[Any], ColumnElement[int] | None]:
            if (
                canonical_view_filter is not None
                and view_filter is None
                and not use_matched_ids
            ):
                canonical_ordinary_filters = (
                    canonical_case_filters
                    if window_start is None
                    else [*canonical_case_filters, Case.created_at >= window_start]
                )
                built, joined_score = build_view_joined_case_select(
                    Case,
                    case_filters=canonical_ordinary_filters,
                    view_filter=canonical_view_filter,
                    use_matched_ids=False,
                    score_expr=(
                        text_expressions.score
                        if sort_column == "relevance" and text_expressions is not None
                        else None
                    ),
                    row_score_expr=None,
                    exact_match_predicate=(
                        exact_match.predicate if exact_match is not None else None
                    ),
                )
            elif view_filter is not None:
                built, joined_score = build_view_joined_case_select(
                    Case,
                    case_filters=ordinary_case_filters,
                    view_filter=view_filter,
                    use_matched_ids=use_matched_ids,
                    score_expr=(
                        text_expressions.score
                        if sort_column == "relevance" and text_expressions is not None
                        else None
                    ),
                    row_score_expr=(
                        row_expressions.score
                        if sort_column == "relevance" and row_expressions is not None
                        else None
                    ),
                    exact_match_predicate=(
                        exact_match.predicate if exact_match is not None else None
                    ),
                )
            else:
                result_filters = ordinary_case_filters
                if exact_match is not None:
                    result_filters = [
                        Case.workspace_id == self.workspace_id,
                        sa.or_(sa.and_(*ordinary_case_filters), exact_match.predicate),
                    ]
                built = select(Case).where(*result_filters)
                joined_score = (
                    row_expressions.score
                    if row_expressions is not None and sort_column == "relevance"
                    else None
                )
            built = built.options(*page_options)
            if lexical is not None:
                built = built.execution_options(
                    case_lexical_context=(
                        lexical.mode.value,
                        lexical.columns,
                        text_search_indexes.CASE_SEARCH_GENERATION,
                    )
                )
            return built, joined_score

        stmt, page_score_expr = _build_page_select(use_matched_ids=True)
        # Cursor fingerprints always hash the canonical direct-join view SQL
        # shape across all execution paths (owner direct, date-probe walk,
        # materialized IDs, and direct view join), so cursors remain valid when
        # match counts cross VIEW_MATERIALIZE_LIMIT or logins change mid-search.
        fingerprint_stmt: sa.Select[Any] | None = None
        fingerprint_score_expr: ColumnElement[int] | None = None
        if canonical_view_filter is not None:
            fingerprint_stmt, fingerprint_score_expr = _build_page_select(
                use_matched_ids=False
            )

        total_estimate: int | None = None
        if request.include_count:
            # Preserve the legacy exact filtered count. The UI can use the
            # aggregate endpoint as its sole population-count source instead.
            if view_filter is None:
                count_stmt = select(func.count()).select_from(Case).where(*case_filters)
                total_count = await self.session.scalar(count_stmt)
                total_estimate = int(total_count or 0)
            elif view_filter.view_match_count == 0:
                total_estimate = 0
            elif not has_extra_case_filters and view_filter.matched_ids is not None:
                total_estimate = view_filter.view_match_count
            elif not has_extra_case_filters:
                count_stmt = (
                    select(func.count())
                    .select_from(CASE_SEARCH_SOURCE)
                    .where(
                        CASE_SEARCH_SOURCE.c.workspace_id == self.workspace_id,
                        view_filter.view_predicate,
                    )
                )
                total_count = await self.session.scalar(count_stmt)
                total_estimate = int(total_count or 0)
            else:
                count_stmt, _ = build_view_joined_case_select(
                    func.count(),
                    case_filters=case_filters,
                    view_filter=view_filter,
                )
                total_count = await self.session.scalar(count_stmt)
                total_estimate = int(total_count or 0)

        # Validate and get sort attribute
        # For "tasks", use a correlated subquery; for enum fields, sort by semantic rank.
        task_count_expr: ColumnElement[int] | None = None
        enum_sort_values: Sequence[str] | None = None
        if sort_column == "relevance":
            assert page_score_expr is not None
            sort_attr: ColumnElement[Any] = page_score_expr
        elif sort_column == "tasks":
            task_count_expr = func.coalesce(
                select(func.count())
                .where(
                    CaseTask.workspace_id == self.workspace_id,
                    CaseTask.case_id == Case.id,
                )
                .correlate(Case)
                .scalar_subquery(),
                0,
            )
            sort_attr = task_count_expr
        elif sort_column == "priority":
            enum_sort_values = CASE_PRIORITY_SORT_ORDER
            sort_attr = _enum_sort_expr(Case.priority, enum_sort_values)
        elif sort_column == "severity":
            enum_sort_values = CASE_SEVERITY_SORT_ORDER
            sort_attr = _enum_sort_expr(Case.severity, enum_sort_values)
        elif sort_column == "verdict":
            enum_sort_values = CASE_VERDICT_SORT_ORDER
            sort_attr = _enum_sort_expr(Case.verdict, enum_sort_values, nullable=True)
        elif sort_column == "status":
            enum_sort_values = CASE_STATUS_SORT_ORDER
            sort_attr = _enum_sort_expr(Case.status, enum_sort_values)
        elif sort_column in ("assignee", "tags"):
            sort_attr = case_relationship_sort_key(self.workspace_id, sort_column)
        else:
            sort_attr = {
                "created_at": Case.created_at,
                "updated_at": Case.updated_at,
                "id": Case.id,
                "case_number": Case.case_number,
            }[sort_column]

        def _build_ordering(
            primary: sa.SQLColumnExpression[Any],
        ) -> tuple[ColumnElement[Any], ...]:
            # The paginator owns cursor validation, seek predicates, scan direction,
            # and reconstruction of backward pages. ``reverse`` remains accepted at
            # the service boundary for compatibility; cursor direction is encoded in
            # the opaque continuation token.
            if sort_column == "id":
                base: tuple[ColumnElement[Any], ...] = (
                    (primary.asc(),) if sort_direction == "asc" else (primary.desc(),)
                )
            elif sort_direction == "asc":
                # The paginator omits NULLS LAST for NOT NULL columns (created_at,
                # updated_at, case_number). For created_at and updated_at that lets
                # the pagination indexes (including status-scoped variants) supply
                # the order; case_number has no matching index. Computed keys can
                # be NULL and keep NULLS LAST.
                base = (primary.asc(), Case.id.asc())
            else:
                base = (primary.desc(), Case.id.desc())
            if exact_match is not None:
                return (sa.case((exact_match.predicate, 0), else_=1).asc(), *base)
            return base

        ordering = _build_ordering(sort_attr)
        fingerprint_ordering = (
            _build_ordering(
                fingerprint_score_expr
                if sort_column == "relevance" and fingerprint_score_expr is not None
                else sort_attr
            )
            if fingerprint_stmt is not None
            else None
        )

        # Step A fills (both logins) -> keep the ordered date-index scan with
        # enable_sort=off. Step B (owner direct) -> disable plain index scans on
        # column sorts so PostgreSQL prefers bitmap GIN/trigram scans, keeping
        # the matches_more_than_cap exception for non-date capped column sorts.
        # Step D (app login) -> disable plain index scans when matched_ids is
        # populated (so Case.id = ANY(...) uses a bitmap scan on ix_case_id
        # instead of walking the date index over old matches), and disable
        # nested loops when a broad date-sorted direct join failed the Step A
        # recency check.
        index_plan: Mapping[str, str] = {}
        if canonical_view_filter is not None and view_filter is None:
            if date_probe_fills:
                index_plan = {"enable_sort": "off"}
            elif sort_column != "relevance":
                index_plan = {"enable_indexscan": "off"}
                if (
                    not date_probe_ran
                    and request.cap_broad_matches
                    and request.search_mode is not None
                    and await matches_more_than_cap(
                        self.session,
                        case_filters,
                        has_extra_case_filters=has_extra_case_filters,
                    )
                ):
                    index_plan = {}
        elif view_filter is not None and view_filter.matched_ids is not None:
            index_plan = {"enable_indexscan": "off"}
        elif (
            view_filter is not None
            and view_filter.matched_ids is None
            and date_probe_ran
            and not date_probe_fills
            and use_text_index
        ):
            index_plan = DIRECT_JOIN_HASH_PLAN
        async with transaction_settings(self.session, index_plan):
            case_page = await paginate(
                self.session,
                stmt,
                page=PageParams(limit=request.limit, cursor=request.cursor),
                order_by=ordering,
                anchor=window_anchor(window_start),
                fingerprint_statement=fingerprint_stmt,
                fingerprint_order_by=fingerprint_ordering,
            )
        cases = case_page.items

        hydration_options: list[ExecutableOption] = [
            load_only(Case.id, Case.payload, raiseload=True)
            if request.include_payload and payload_projection is None
            else load_only(Case.id, raiseload=True),
            raiseload("*"),
            selectinload(Case.tags),
            selectinload(Case.assignee),
        ]
        if include_case_addons:
            hydration_options.extend(
                [
                    selectinload(Case.dropdown_values).selectinload(
                        CaseDropdownValue.definition
                    ),
                    selectinload(Case.dropdown_values).selectinload(
                        CaseDropdownValue.option
                    ),
                ]
            )
        selected_payloads: dict[uuid.UUID, dict[str, Any] | None] = {}
        if cases:
            # SQLAlchemy's identity map hydrates the already-paginated objects
            # without replacing their order or loading the lookahead case.
            hydration_stmt = (
                select(Case)
                .where(
                    Case.workspace_id == self.workspace_id,
                    Case.id.in_([case.id for case in cases]),
                )
                .options(*hydration_options)
            )
            if payload_projection is not None:
                # Keep projected values separate from Case.payload so a partial
                # read never replaces the full object in the session identity map.
                selected_stmt = hydration_stmt.add_columns(
                    payload_projection.label("selected_payload")
                )
                hydrated_rows = (
                    (await self.session.execute(selected_stmt)).tuples().all()
                )
                selected_payloads = {
                    case.id: payload for case, payload in hydrated_rows
                }
                hydrated_ids = set(selected_payloads)
            else:
                hydrated = (await self.session.scalars(hydration_stmt)).all()
                hydrated_ids = {case.id for case in hydrated}
            # A deletion can occur between statement snapshots. Omit missing
            # rows instead of accessing relationships that were never loaded.
            cases = [case for case in cases if case.id in hydrated_ids]

        # Fetch task counts and sub-case relationships for response hydration.
        task_counts = await self.get_task_counts([case.id for case in cases])
        hierarchies = await self.hierarchy.get_hierarchy(cases)
        durations_by_case: dict[uuid.UUID, list[CaseDurationRead]] = {}
        if include_case_addons and request.include_durations and cases:
            durations_by_case = await CaseDurationService(
                session=self.session, role=self.role
            ).list_durations_for_cases(
                cases, definition_ids=request.duration_definition_ids
            )

        # Convert to CaseReadMinimal objects with tags and dropdown values
        case_items = []
        for case in cases:
            # Tags are already loaded via selectinload
            tag_reads = [
                CaseTagRead.model_validate(tag, from_attributes=True)
                for tag in case.tags
            ]

            dropdown_reads = []
            if include_case_addons:
                # Dropdown values are already loaded via selectinload
                dropdown_reads = [
                    CaseDropdownValueRead(
                        id=dv.id,
                        definition_id=dv.definition_id,
                        definition_ref=dv.definition.ref,
                        definition_name=dv.definition.name,
                        option_id=dv.option.id if dv.option else None,
                        option_label=dv.option.label if dv.option else None,
                        option_ref=dv.option.ref if dv.option else None,
                        option_icon_name=dv.option.icon_name if dv.option else None,
                        option_color=dv.option.color if dv.option else None,
                    )
                    for dv in case.dropdown_values
                ]
            # None, not [], when nothing was computed, as the response did
            # before durations were computed on read.
            duration_reads: list[CaseDurationRead] | None = (
                durations_by_case.get(case.id) or None
            )

            payload: dict[str, Any] | None = None
            if payload_projection is not None:
                payload = selected_payloads[case.id]
            elif request.include_payload:
                payload = case.payload

            case_items.append(
                CaseReadMinimal(
                    id=case.id,
                    is_exact_match=exact_match is not None
                    and case.id == exact_match.id,
                    is_outside_filters=(
                        exact_match is not None
                        and case.id == exact_match.id
                        and exact_match.outside_filters
                    ),
                    created_at=case.created_at,
                    updated_at=case.updated_at,
                    short_id=case.short_id,
                    summary=case.summary,
                    status=case.status,
                    priority=case.priority,
                    severity=case.severity,
                    verdict=case.verdict,
                    assignee=UserRead.model_validate(
                        case.assignee, from_attributes=True
                    )
                    if case.assignee
                    else None,
                    tags=tag_reads,
                    dropdown_values=dropdown_reads,
                    durations=duration_reads,
                    payload=payload,
                    num_tasks_completed=task_counts[case.id]["completed"],
                    num_tasks_total=task_counts[case.id]["total"],
                    parent=hierarchies.get(case.id, TOP_LEVEL).parent,
                    num_sub_cases=hierarchies.get(case.id, TOP_LEVEL).num_sub_cases,
                )
            )

        if request.include_rows:
            rows = await CaseRowHydrator(self.session, self.role).hydrate_case_rows(
                case_ids=[item.id for item in case_items], include_row_data=True
            )
            case_items = [
                item.model_copy(update={"rows": rows.get(item.id, [])})
                for item in case_items
            ]
        if request.field_ids:
            values = await self.fields.batch_get_fields(
                case_ids=[item.id for item in case_items], field_ids=request.field_ids
            )
            case_items = [
                item.model_copy(update={"field_values": values.get(item.id)})
                for item in case_items
            ]

        if lexical is not None and text_expressions is not None and case_items:
            selected_ids = [item.id for item in case_items]
            if owner_direct and row_expressions is not None:
                match_stmt = select(
                    Case.id,
                    row_expressions.score.label("case_search_score"),
                    row_expressions.summary_match.label("case_search_summary_match"),
                    row_expressions.description_match.label(
                        "case_search_description_match"
                    ),
                    row_expressions.identifier_match.label(
                        "case_search_identifier_match"
                    ),
                ).where(
                    Case.workspace_id == self.workspace_id,
                    Case.id.in_(selected_ids),
                )
            else:
                match_stmt = (
                    select(
                        CASE_SEARCH_SOURCE.c.id,
                        text_expressions.score.label("case_search_score"),
                        text_expressions.summary_match.label(
                            "case_search_summary_match"
                        ),
                        text_expressions.description_match.label(
                            "case_search_description_match"
                        ),
                        text_expressions.identifier_match.label(
                            "case_search_identifier_match"
                        ),
                    )
                    .select_from(CASE_SEARCH_SOURCE)
                    .where(
                        CASE_SEARCH_SOURCE.c.workspace_id == self.workspace_id,
                        CASE_SEARCH_SOURCE.c.id.in_(selected_ids),
                    )
                )
            matches = (await self.session.execute(match_stmt)).tuples().all()
            excerpts = await get_case_search_excerpts(
                self.session,
                workspace_id=self.workspace_id,
                case_ids=selected_ids,
                query=lexical,
            )
            metadata: dict[uuid.UUID, CaseSearchMatchRead] = {}
            for (
                case_id,
                score,
                summary_match,
                description_match,
                identifier_match,
            ) in matches:
                columns = tuple(
                    name
                    for name, matched in (
                        ("summary", summary_match),
                        ("description", description_match),
                        (
                            "short_id" if lexical.case_number is not None else "id",
                            identifier_match,
                        ),
                    )
                    if matched
                )
                if not columns:
                    continue
                bounded = SearchMatchMetadata(
                    score=float(score)
                    if lexical.mode == SearchMode.FULL_TEXT
                    else None,
                    matched_columns=columns,
                    excerpts=tuple(
                        excerpt.text for excerpt in excerpts.get(case_id, ())
                    ),
                )
                metadata[case_id] = CaseSearchMatchRead.model_validate(
                    bounded, from_attributes=True
                )
            case_items = [
                item.model_copy(update={"search_match": metadata.get(item.id)})
                for item in case_items
            ]

        return CursorPaginatedResponse(
            items=case_items,
            next_cursor=case_page.next_cursor,
            prev_cursor=case_page.prev_cursor,
            has_more=case_page.has_more,
            has_previous=case_page.has_previous,
            total_estimate=total_estimate,
        )

    async def get_task_counts(
        self, case_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, int]]:
        """Get task counts (completed/total) for cases."""
        if not case_ids:
            return {}

        stmt = (
            select(
                CaseTask.case_id,
                func.count().label("total"),
                func.sum(
                    sa.case((CaseTask.status == CaseTaskStatus.COMPLETED, 1), else_=0)
                ).label("completed"),
            )
            .where(
                CaseTask.workspace_id == self.workspace_id,
                CaseTask.case_id.in_(case_ids),
            )
            .group_by(CaseTask.case_id)
        )

        result = await self.session.execute(stmt)
        rows = result.tuples().all()

        # Build result dict with defaults for cases without tasks
        counts = {case_id: {"completed": 0, "total": 0} for case_id in case_ids}
        for case_id, total, completed in rows:
            counts[case_id] = {
                "completed": int(completed or 0),
                "total": int(total or 0),
            }

        return counts

    async def query_aggregates(
        self,
        query: CaseQuery,
        *,
        case_addons_enabled: bool,
        legacy_filters: Filter | None = None,
    ) -> CaseSearchAggregateRead:
        """Count the identical lexical predicate under the same execution limits."""
        _require_resolved_view(query)
        lexical = self.parse_lexical_query(query)
        if lexical is None and not query.search_term:
            return await self._query_aggregates(
                query,
                case_addons_enabled=case_addons_enabled,
                legacy_filters=legacy_filters,
            )
        if lexical is None:
            async with (
                self._search_transaction(),
                transaction_settings(self.session, SEARCH_PLANNER_SETTINGS),
            ):
                return await self._query_aggregates(
                    query,
                    case_addons_enabled=case_addons_enabled,
                    legacy_filters=legacy_filters,
                )
        async with (
            self._search_transaction(),
            case_search_execution_context(
                self.session,
                check_readiness=True,
                use_trigram_threshold=any(clause.fuzzy for clause in lexical.clauses),
            ),
        ):
            await validate_case_text_lexemes(self.session, lexical)
            return await self._query_aggregates(
                query,
                case_addons_enabled=case_addons_enabled,
                legacy_filters=legacy_filters,
                lexical=lexical,
            )

    async def _query_aggregates(
        self,
        query: CaseQuery,
        *,
        case_addons_enabled: bool,
        legacy_filters: Filter | None = None,
        lexical: CaseTextQuery | None = None,
    ) -> CaseSearchAggregateRead:
        """Return status totals using the same matching predicates as rows.

        With cap_broad_matches, a search_mode search counts at most
        SEARCH_MATCH_CAP matches.
        """
        case_filters = await self.prepare_query(
            query,
            case_addons_enabled=case_addons_enabled,
            legacy_filters=legacy_filters,
            lexical=lexical,
            include_text_predicates=False,
        )
        if query.match_none:
            case_filters.append(sa.false())
        has_extra_case_filters = len(case_filters) > 1
        has_text_search = lexical is not None or bool(query.search_term)
        is_capped = lexical is not None and query.cap_broad_matches
        if has_text_search and not await _is_case_row_security_active(self.session):
            owner_view_filter, _, _ = await self._prepare_view_filter(
                query,
                lexical=lexical,
                collect=False,
                use_vocabulary_view=False,
            )
            assert owner_view_filter is not None
            owner_filters = [*case_filters, owner_view_filter.row_predicate]
            if is_capped:
                return await capped_status_counts(
                    self.session,
                    owner_filters,
                    has_extra_case_filters=has_extra_case_filters,
                )
            row = (
                await self.session.execute(
                    select(*status_count_columns(Case.status)).where(*owner_filters)
                )
            ).one()
            return aggregate_read(row)
        if has_text_search and not is_capped and not has_extra_case_filters:
            # Uncapped, unfiltered text counts read status straight from the
            # view in one query instead of probing matching IDs first.
            view_predicate = (
                build_case_text_expressions(
                    lexical, self.workspace_id, use_views=True
                ).predicate
                if lexical is not None
                else case_legacy_search_predicate(
                    query.search_term or "", use_views=True
                )
            )
            agg_stmt = (
                select(*status_count_columns(CASE_SEARCH_SOURCE.c.status))
                .select_from(CASE_SEARCH_SOURCE)
                .where(
                    CASE_SEARCH_SOURCE.c.workspace_id == self.workspace_id,
                    view_predicate,
                )
            )
            row = (await self.session.execute(agg_stmt)).one()
            return aggregate_read(row)
        view_filter, _, _ = await self._prepare_view_filter(
            query,
            lexical=lexical,
            collect=not has_extra_case_filters,
        )
        if is_capped:
            return await capped_status_counts(
                self.session,
                case_filters,
                view_filter=view_filter,
                has_extra_case_filters=has_extra_case_filters,
            )
        if view_filter is not None:
            if view_filter.view_match_count == 0:
                return CaseSearchAggregateRead(
                    total=0, status_groups=CaseStatusGroupCounts(), capped=False
                )
            agg_stmt, _ = build_view_joined_case_select(
                *status_count_columns(Case.status),
                case_filters=case_filters,
                view_filter=view_filter,
            )
            row = (await self.session.execute(agg_stmt)).one()
            return aggregate_read(row)
        row = (
            await self.session.execute(
                select(*status_count_columns(Case.status)).where(*case_filters)
            )
        ).one()
        return aggregate_read(row)
