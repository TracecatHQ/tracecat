"""Bounds for keyword searches that match most of a workspace.

Ranking costs a few microseconds per matching case, and an exact count reads
every match. A request with ``cap_broad_matches`` bounds both: relevance order
ranks only the SEARCH_MATCH_CAP newest matches, and status counts stop at
SEARCH_MATCH_CAP. See ``tracecat/cases/SEARCH.md`` ("Broad searches").
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from tracecat.cases.enums import CaseStatus
from tracecat.cases.schemas import CaseSearchAggregateRead, CaseStatusGroupCounts
from tracecat.cases.search_schemas import CaseSearchRequest
from tracecat.cases.text_search import CASE_SEARCH_SOURCE
from tracecat.db.models import Case
from tracecat.pagination import read_cursor_anchor
from tracecat.query.execution import transaction_settings
from tracecat.query.lexical_types import SearchMode

# Keyword searches count, and rank by relevance, at most this many matches.
SEARCH_MATCH_CAP = 10_000
# Matches in case_search_source up to this count are collected first (stopping
# at limit + 1) and joined to "case" as a materialized ID set; above it, the
# view joins directly to "case" so PostgreSQL can choose the plan.
VIEW_MATERIALIZE_LIMIT = 10_000
# How far back, in cases, the relevance cutoff reads in date order before it
# sorts the matches by date instead.
NEWEST_CASES_SCAN = 100_000
# How many ordered cases to probe before disabling nested loops on a broad
# (> VIEW_MATERIALIZE_LIMIT) date-sorted search. A broad keyword spread across
# time fills a page within the first few dozen rows (< 1 ms); when all 10,001+
# matches are old, stopping early avoids walking hundreds of thousands of rows
# through the Case-to-view self-join.
RECENT_PAGE_PROBE_LIMIT = 2_000

# Planner settings for a broad direct-join date-sorted page whose matches are
# not in the newest slice: disabling nested loops switches PostgreSQL from
# scanning "case" in date order and probing case_search_source per row to a
# Hash Join driven by the GIN/trigram view scan.
DIRECT_JOIN_HASH_PLAN: Mapping[str, str] = {"enable_nestloop": "off"}

# Planner settings for a filtered view-to-case ID collection or capped status
# count: disabling hash and merge joins keeps PostgreSQL on a nested loop that
# can drive from whichever side (selective case filter or GIN/trgm view) is
# narrower and stop at the LIMIT without materializing the broad side.
_FILTERED_VIEW_JOIN_PLAN: Mapping[str, str] = {
    "enable_hashjoin": "off",
    "enable_mergejoin": "off",
}

# Planner settings for a keyword statement with a LIMIT or OFFSET. PostgreSQL
# then favours plans that read the table, or ix_case_cursor_pagination, in
# order and stop early. Its row estimates for keyword predicates are
# unreliable, and for a keyword that matches less than it expects those plans
# read the whole workspace. Bitmap scans stay on, so matches are still found
# through the GIN and trigram indexes.
_TEXT_INDEX_ONLY: Mapping[str, str] = {
    "enable_indexscan": "off",
    "enable_seqscan": "off",
}


@dataclass(frozen=True, slots=True)
class CaseViewFilter:
    """A text search evaluated through ``case_search_source``.

    Matches in the view are collected up to ``VIEW_MATERIALIZE_LIMIT + 1``
    first. When ``matched_ids`` is not ``None`` (at or below the limit),
    queries look up those collected IDs directly on ``"case"`` under row
    security without scanning the view a second time; when ``None`` (above the
    limit), they join ``case_search_source`` directly to ``"case"``.
    """

    workspace_id: uuid.UUID
    view_predicate: ColumnElement[bool]
    row_predicate: ColumnElement[bool]
    view_match_count: int
    matched_ids: tuple[uuid.UUID, ...] | None = None


async def fetch_view_match_ids(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    view_predicate: ColumnElement[bool],
    limit: int | None = None,
    use_text_index_only: bool = False,
) -> tuple[int, tuple[uuid.UUID, ...] | None]:
    """Collect matching IDs from ``case_search_source``, stopping at ``limit + 1``.

    Returns ``(count, ids)`` where ``ids`` is ``None`` when more than ``limit``
    rows match (signaling the caller to use the direct-join branch). When
    ``use_text_index_only`` is true, ``_TEXT_INDEX_ONLY`` is scoped strictly to
    this statement so later statements in the transaction keep index scans.
    """
    cap = VIEW_MATERIALIZE_LIMIT if limit is None else limit
    stmt = (
        select(CASE_SEARCH_SOURCE.c.id)
        .select_from(CASE_SEARCH_SOURCE)
        .where(
            CASE_SEARCH_SOURCE.c.workspace_id == workspace_id,
            view_predicate,
        )
        .limit(cap + 1)
    )
    if use_text_index_only:
        async with transaction_settings(session, _TEXT_INDEX_ONLY):
            rows = tuple((await session.scalars(stmt)).all())
    else:
        rows = tuple((await session.scalars(stmt)).all())
    if len(rows) > cap:
        return len(rows), None
    return len(rows), rows


async def fetch_filtered_view_match_ids(
    session: AsyncSession,
    *,
    case_filters: Sequence[ColumnElement[bool]],
    view_filter: CaseViewFilter,
    limit: int | None = None,
) -> tuple[int, tuple[uuid.UUID, ...] | None]:
    """Collect filtered matching IDs from ``Case`` joined to ``case_search_source``.

    Stops at ``limit + 1`` under ``_FILTERED_VIEW_JOIN_PLAN`` so PostgreSQL can
    drive from either a selective case filter or the text view and stop early.
    """
    cap = VIEW_MATERIALIZE_LIMIT if limit is None else limit
    stmt, _ = build_view_joined_case_select(
        Case.id,
        case_filters=case_filters,
        view_filter=view_filter,
        use_matched_ids=False,
    )
    async with transaction_settings(session, _FILTERED_VIEW_JOIN_PLAN):
        rows = tuple((await session.scalars(stmt.limit(cap + 1))).all())
    if len(rows) > cap:
        return len(rows), None
    return len(rows), rows


def build_view_joined_case_select(
    *columns: sa.SQLColumnExpression[Any] | type[Case],
    case_filters: Sequence[ColumnElement[bool]],
    view_filter: CaseViewFilter,
    use_matched_ids: bool = True,
    score_expr: ColumnElement[int] | None = None,
    row_score_expr: ColumnElement[int] | None = None,
    exact_match_predicate: ColumnElement[bool] | None = None,
) -> tuple[Select[Any], ColumnElement[int] | None]:
    """Join ``Case`` (under RLS) to ``case_search_source`` via collected IDs or direct join.

    Pass ``use_matched_ids=False`` to build the canonical direct-join SQL shape
    for cursor fingerprinting even when ``view_filter.matched_ids`` is populated.
    Returns the ``Select`` and the relevance score expression bound to the
    chosen relation.
    """
    if use_matched_ids and view_filter.matched_ids is not None:
        id_array = sa.bindparam(
            "case_search_hit_ids",
            list(view_filter.matched_ids),
            type_=ARRAY(UUID(as_uuid=True)),
        )
        # Under READ COMMITTED, a case edited between fetch_view_match_ids and
        # the page query so its text no longer matches can still appear on this
        # page (post-page attribution omits search_match if it no longer
        # matches). Re-evaluating row_predicate here was measured at +12 to
        # +45 ms on ordinary queries and +413 ms on 300-repeat phrases, so the
        # ID array is intentionally not re-checked against the text predicate.
        hit_match: ColumnElement[bool] = Case.id == sa.any_(id_array)
        if exact_match_predicate is not None:
            where_clauses: list[ColumnElement[bool]] = [
                Case.workspace_id == view_filter.workspace_id,
                sa.or_(
                    sa.and_(*case_filters, hit_match),
                    exact_match_predicate,
                ),
            ]
        else:
            where_clauses = [*case_filters, hit_match]
        stmt = select(*columns).select_from(Case).where(*where_clauses)
        return stmt, (row_score_expr if row_score_expr is not None else score_expr)

    if exact_match_predicate is not None:
        where_clauses = [
            Case.workspace_id == view_filter.workspace_id,
            CASE_SEARCH_SOURCE.c.workspace_id == view_filter.workspace_id,
            sa.or_(
                sa.and_(*case_filters, view_filter.view_predicate),
                exact_match_predicate,
            ),
        ]
    else:
        where_clauses = [
            *case_filters,
            CASE_SEARCH_SOURCE.c.workspace_id == view_filter.workspace_id,
            view_filter.view_predicate,
        ]
    stmt = (
        select(*columns)
        .select_from(Case)
        .join(CASE_SEARCH_SOURCE, Case.id == CASE_SEARCH_SOURCE.c.id)
        .where(*where_clauses)
    )
    return stmt, score_expr


async def ordered_probe_fills_page(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    bounds: Sequence[ColumnElement[bool]],
    filters: Sequence[ColumnElement[bool]],
    ordering: Sequence[ColumnElement[Any]],
    page_limit: int,
) -> bool:
    """Return whether the first RECENT_PAGE_PROBE_LIMIT ordered rows fill a page."""
    probe = (
        select(sa.and_(*filters).label("matches"))
        .select_from(Case)
        .where(Case.workspace_id == workspace_id, *bounds)
        .order_by(*ordering)
        .limit(RECENT_PAGE_PROBE_LIMIT)
        .subquery()
    )
    has_overflow = await session.scalar(
        select(sa.literal(1))
        .select_from(probe)
        .where(probe.c.matches)
        .offset(page_limit)
        .limit(1)
    )
    return has_overflow is not None


def ranks_newest_matches(request: CaseSearchRequest) -> bool:
    """Whether this request's relevance order is limited to the newest matches."""
    return (
        request.cap_broad_matches
        and request.search_mode == SearchMode.FULL_TEXT
        and request.order_by in (None, "relevance")
    )


async def relevance_window_start(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    request: CaseSearchRequest,
    filters: Sequence[ColumnElement[bool]],
    view_filter: CaseViewFilter | None = None,
    has_extra_case_filters: bool = True,
) -> datetime | None:
    """The cutoff for a ranked page: cases created at or after it are ranked.

    The first page computes it. Its cursors carry it (``paginate``'s
    ``anchor``), and later pages read it back, so one search ranks the same
    window from page to page. None means every match is ranked.
    """
    if request.cursor is not None:
        anchor = read_cursor_anchor(request.cursor)
        return None if anchor is None else datetime.fromisoformat(anchor)
    return await _newest_matches_start(
        session,
        workspace_id,
        filters,
        view_filter=view_filter,
        has_extra_case_filters=has_extra_case_filters,
    )


def window_anchor(start: datetime | None) -> str | None:
    """The cursor anchor that carries a window start to later pages."""
    return None if start is None else start.isoformat()


async def _newest_matches_start(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    filters: Sequence[ColumnElement[bool]],
    *,
    view_filter: CaseViewFilter | None = None,
    has_extra_case_filters: bool = True,
) -> datetime | None:
    """Creation time of the SEARCH_MATCH_CAP-th newest match.

    Returns None when no more than SEARCH_MATCH_CAP cases match. Cases created
    at the returned instant are kept too.
    """
    # 1. Is the search broad?
    if not await matches_more_than_cap(
        session,
        filters,
        view_filter=view_filter,
        has_extra_case_filters=has_extra_case_filters,
    ):
        return None

    # 2. A broad keyword usually matches a good share of recent cases. Read the
    # newest cases in date order and check each one. The LIMIT bounds the read
    # even when the matches are old, so this step reads the index in order on
    # purpose and runs without _TEXT_INDEX_ONLY.
    row_filters = (
        [*filters, view_filter.row_predicate] if view_filter is not None else filters
    )
    newest = (
        select(Case.created_at, sa.and_(*row_filters).label("matches"))
        .where(Case.workspace_id == workspace_id)
        .order_by(Case.created_at.desc())
        .limit(NEWEST_CASES_SCAN)
        .subquery()
    )
    cutoff = await session.scalar(
        select(newest.c.created_at)
        .where(newest.c.matches)
        .order_by(newest.c.created_at.desc())
        .offset(SEARCH_MATCH_CAP - 1)
        .limit(1)
    )
    if cutoff is not None:
        return cutoff

    # 3. Fewer than SEARCH_MATCH_CAP of the newest cases match: find the
    # matches through the text indexes and sort them by date. This reads every
    # match, at about a third of the cost of scoring them.
    if view_filter is not None:
        fallback_stmt, _ = build_view_joined_case_select(
            Case.created_at,
            case_filters=filters,
            view_filter=view_filter,
        )
    else:
        fallback_stmt = select(Case.created_at).where(*filters)
    async with transaction_settings(session, _TEXT_INDEX_ONLY):
        return await session.scalar(
            fallback_stmt.order_by(Case.created_at.desc())
            .offset(SEARCH_MATCH_CAP - 1)
            .limit(1)
        )


async def matches_more_than_cap(
    session: AsyncSession,
    filters: Sequence[ColumnElement[bool]],
    *,
    view_filter: CaseViewFilter | None = None,
    has_extra_case_filters: bool = True,
) -> bool:
    """Whether more than SEARCH_MATCH_CAP cases match, reading at most one more."""
    if view_filter is not None:
        # Step C collects filtered IDs whenever extra case filters are present
        # on full-text searches, so view_match_count reflects the full match
        # population both with and without extra filters.
        if (
            view_filter.view_match_count <= SEARCH_MATCH_CAP
            and view_filter.matched_ids is not None
        ):
            return False
        if view_filter.view_match_count > SEARCH_MATCH_CAP:
            return True
    planner_settings = {} if view_filter is not None else _TEXT_INDEX_ONLY
    async with transaction_settings(session, planner_settings):
        matches = (
            await session.execute(
                select(func.count()).select_from(
                    _matches_up_to_cap(Case.id, filters, view_filter=view_filter)
                )
            )
        ).scalar_one()
    return matches > SEARCH_MATCH_CAP


async def capped_status_counts(
    session: AsyncSession,
    filters: Sequence[ColumnElement[bool]],
    *,
    view_filter: CaseViewFilter | None = None,
    has_extra_case_filters: bool = True,
) -> CaseSearchAggregateRead:
    """Status counts that read at most one match past SEARCH_MATCH_CAP.

    Past the cap there are no per-status counts: an exact count per status
    would have to read every match, which is what the cap avoids.
    """
    if view_filter is not None:
        if view_filter.view_match_count == 0:
            return CaseSearchAggregateRead(
                total=0, status_groups=CaseStatusGroupCounts(), capped=False
            )
        if (
            not has_extra_case_filters
            and view_filter.view_match_count > SEARCH_MATCH_CAP
        ):
            return CaseSearchAggregateRead(
                total=SEARCH_MATCH_CAP, status_groups=None, capped=True
            )
    matches = _matches_up_to_cap(Case.status, filters, view_filter=view_filter)
    # With view_filter, disable hash/merge joins so a capped filtered join stops
    # at SEARCH_MATCH_CAP + 1 from whichever side is narrower. On the direct
    # owner path (view_filter is None), leave planner settings clear when extra
    # filters are present so selective filter indexes (e.g. tags) stay usable.
    planner_settings: Mapping[str, str] = (
        _FILTERED_VIEW_JOIN_PLAN
        if view_filter is not None
        else ({} if has_extra_case_filters else _TEXT_INDEX_ONLY)
    )
    async with transaction_settings(session, planner_settings):
        row = (
            await session.execute(select(*status_count_columns(matches.c.status)))
        ).one()
    if row.total > SEARCH_MATCH_CAP:
        return CaseSearchAggregateRead(
            total=SEARCH_MATCH_CAP, status_groups=None, capped=True
        )
    return aggregate_read(row)


def _matches_up_to_cap(
    column: InstrumentedAttribute[Any],
    filters: Sequence[ColumnElement[bool]],
    *,
    view_filter: CaseViewFilter | None = None,
) -> sa.Subquery:
    if view_filter is not None:
        stmt, _ = build_view_joined_case_select(
            column,
            case_filters=filters,
            view_filter=view_filter,
        )
        return stmt.limit(SEARCH_MATCH_CAP + 1).subquery()
    return select(column).where(*filters).limit(SEARCH_MATCH_CAP + 1).subquery()


def status_count_columns(
    status: ColumnElement[CaseStatus] | InstrumentedAttribute[CaseStatus],
) -> list[ColumnElement[int]]:
    """Total and per-status counts over rows exposing a case status."""
    return [
        func.count().label("total"),
        *(
            func.count().filter(status == value).label(value.value)
            for value in CaseStatus
        ),
    ]


def aggregate_read(row: sa.Row[Any]) -> CaseSearchAggregateRead:
    """Exact status counts from a row of ``status_count_columns``."""
    counts = row._mapping
    return CaseSearchAggregateRead(
        total=int(counts["total"]),
        status_groups=CaseStatusGroupCounts(
            **{value.value: int(counts[value.value]) for value in CaseStatus}
        ),
    )
