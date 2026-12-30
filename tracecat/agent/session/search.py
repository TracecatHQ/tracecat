"""Search over the agent sessions listed on the Sessions page."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import String, and_, cast, distinct, false, func, or_, select
from sqlalchemy.orm import load_only
from sqlalchemy.sql import Select
from temporalio.client import WorkflowExecutionStatus

from tracecat.agent.approvals.enums import ApprovalStatus
from tracecat.agent.backends.registry import DEFAULT_AGENT_BACKEND, find_agent_backend
from tracecat.agent.channels.threads import channel_threads_by_session
from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.session.participation import participating_clause
from tracecat.agent.session.search_schemas import (
    AgentSessionSearchItem,
    TriggerSummary,
    UserSummary,
    WorkflowSummary,
)
from tracecat.agent.session.types import (
    AgentSessionEntity,
    AgentSessionItemStatus,
    AgentSessionItemType,
    AgentSessionStatusGroup,
)
from tracecat.authz.controls import has_scope
from tracecat.chat.enums import MessageKind
from tracecat.db.dependencies import AsyncDBSession
from tracecat.db.models import (
    AgentPreset,
    AgentPresetVersion,
    AgentSession,
    AgentSessionHistory,
    Approval,
    CaseAgentSessionInteraction,
    Trigger,
    User,
    Workflow,
)
from tracecat.dsl.client import get_temporal_client
from tracecat.identifiers.workflow import exec_id_to_parts
from tracecat.logger import logger
from tracecat.pagination import BaseCursorPaginator, CursorPaginatedResponse
from tracecat.tiers.access import is_org_entitled
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import TriggerKind
from tracecat.triggers.extensions import extension_kind_read_access
from tracecat.triggers.handlers import get_handler
from tracecat.triggers.handlers.base import KNOWN_TRIGGER_KINDS


@dataclass(frozen=True, slots=True)
class _WorkflowRef:
    """Minimal workflow projection used when enriching session search items."""

    id: uuid.UUID
    title: str | None
    alias: str | None


# The error signal is fully persisted (AgentSession.last_error), so Temporal is
# only consulted to tell a genuinely-running run from one whose worker died.
RUNNING_STATUSES = {
    WorkflowExecutionStatus.RUNNING,
    WorkflowExecutionStatus.CONTINUED_AS_NEW,
}
# A current run that ended in one of these without recording last_error died
# mid-turn before it could finalize. CANCELED/COMPLETED are clean terminals.
_ABNORMAL_TERMINAL_STATUSES = {
    WorkflowExecutionStatus.FAILED,
    WorkflowExecutionStatus.TIMED_OUT,
    WorkflowExecutionStatus.TERMINATED,
}


class RunStatus(StrEnum):
    """Resolved display status for a listed session.

    Error is derived from the persisted ``last_error`` (errors are run-ending,
    so the latest error is the latest outcome). Running is a transient,
    live-only signal from describing the current run; a current run that has
    already terminated without recording an error reconciles to ERROR (its
    worker died mid-turn).
    """

    RUNNING = "running"
    COMPLETED = "completed"
    ERROR = "error"


# The sessions UI keys its status tone/label off a Temporal-style status name in
# item metadata. Map our resolved run status onto the names the frontend's
# existing TEMPORAL_STATUS_MAP already understands so no UI change is required.
_RUN_STATUS_TO_TEMPORAL_NAME: dict[RunStatus | None, str | None] = {
    RunStatus.RUNNING: WorkflowExecutionStatus.RUNNING.name,
    RunStatus.COMPLETED: WorkflowExecutionStatus.COMPLETED.name,
    RunStatus.ERROR: WorkflowExecutionStatus.FAILED.name,
    None: None,
}


# Harnesses whose root sessions are listed. These are the durable
# agent harnesses; chat-only harnesses are handled inline in the chat UI and do
# not appear here. Add a harness to this set to list its runs.
LISTED_HARNESS_TYPES = (HarnessType.CLAUDE_CODE,)

# Group membership depends on persisted last_error plus a bounded live check for
# the current run, so grouped listing scans sessions in batches and classifies
# after enrichment. Each non-errored session with a current run may cost a
# Temporal describe call, so the scan is hard-capped per request.
GROUP_SCAN_BATCH_SIZE = 50
GROUP_SCAN_MAX_SESSIONS = 300

if TYPE_CHECKING:
    from tracecat.auth.types import Role


def _merge_unique(*lists: Sequence[str] | None) -> list[str]:
    """Concatenate the lists, dropping repeats and keeping first-seen order."""
    return list(dict.fromkeys(item for items in lists if items for item in items))


class AgentSessionSearchService(BaseCursorPaginator):
    """Searches the agent sessions shown on the Sessions page.

    Lists root sessions for listed harnesses (see
    ``LISTED_HARNESS_TYPES``) and installed backends, plus any legacy sessions
    with approvals, and
    enriches them with approval and workflow metadata.
    """

    def __init__(self, session: AsyncDBSession, role: Role):
        super().__init__(session)
        self.role = role
        self.workspace_id = role.workspace_id

    async def _resolve_live_statuses(
        self,
        sessions: Sequence[AgentSession],
    ) -> dict[uuid.UUID, RunStatus]:
        """Resolve the display status for each session.

        ``last_error`` is the source of truth for the error state: present iff
        the most recent run errored. It is returned straight from the DB with no
        Temporal call — this is what fixes the stale-error bug, where describing
        an old fail-fast execution returned FAILED/TIMED_OUT/TERMINATED long
        after the session was healthy.

        For a non-errored session that still points at a current run, the live
        execution is described to surface a real RUNNING indicator. If that run
        has already terminated abnormally (or is no longer observable) without
        recording an error, its worker died mid-turn, so it reconciles to ERROR;
        a clean/terminated run is COMPLETED.
        """
        if not sessions:
            return {}

        statuses: dict[uuid.UUID, RunStatus] = {}
        to_describe: list[AgentSession] = []
        for session in sessions:
            if session.last_error is not None:
                statuses[session.id] = RunStatus.ERROR
            elif session.curr_run_id is not None:
                to_describe.append(session)
            # No error and no current run: legacy/clean session. Leave unset;
            # callers treat it as completed.

        if not to_describe:
            return statuses

        client = await get_temporal_client()

        async def describe(session: AgentSession) -> tuple[uuid.UUID, RunStatus]:
            session_id = session.id
            run_id = session.curr_run_id
            assert run_id is not None
            try:
                backend = find_agent_backend(session.backend_id)
                if backend is None:
                    return session_id, RunStatus.COMPLETED
                handle = await backend.handle(run_id, client=client)
                description = await handle.describe()
            except Exception as exc:
                # No longer observable (history gone / not found). The run is not
                # errored on record and we can't confirm it; treat as completed
                # rather than inventing an error for an old, healthy session.
                logger.warning(
                    "Failed to describe current agent workflow for session status",
                    session_id=str(session_id),
                    run_id=str(run_id),
                    error=str(exc),
                )
                return session_id, RunStatus.COMPLETED
            if description.status in RUNNING_STATUSES:
                return session_id, RunStatus.RUNNING
            if description.status in _ABNORMAL_TERMINAL_STATUSES:
                # Terminated abnormally but no error was recorded: the worker
                # died mid-turn before finalizing. Surface it as an error.
                return session_id, RunStatus.ERROR
            return session_id, RunStatus.COMPLETED

        results = await asyncio.gather(*(describe(session) for session in to_describe))
        for session_id, status in results:
            statuses[session_id] = status
        return statuses

    def _base_query(
        self,
        search: str | None,
        *,
        case_id: uuid.UUID | None = None,
        entity_type: AgentSessionEntity | None = None,
        created_by: uuid.UUID | None = None,
        participating: bool = False,
        agent_preset_id: uuid.UUID | None = None,
        created_after: datetime | None = None,
        updated_after: datetime | None = None,
        created_before: datetime | None = None,
        updated_before: datetime | None = None,
        include_tools: bool = False,
    ) -> Select[tuple[AgentSession]]:
        """Base statement selecting listed root sessions.

        ``entity_type`` and the date filters are applied here so they narrow the
        keyset selection in SQL. Filtering client-side instead would let the
        server fill a page with rows the client discards, making groups look
        short/empty and tying ``has_more`` to the unfiltered page.
        """
        # Root sessions only: runs of any listed harness or installed
        # backend, plus legacy sessions that already have approvals so existing
        # sessions don't disappear.
        has_approvals = (
            select(Approval.id).where(Approval.session_id == AgentSession.id).exists()
        )
        base_stmt = select(AgentSession).where(
            AgentSession.workspace_id == self.workspace_id,
            AgentSession.spawned_by_session_id.is_(None),
            AgentSession.forked_from_session_id.is_(None),
            AgentSession.entity_type != "approval",
            or_(
                AgentSession.harness_type.in_(LISTED_HARNESS_TYPES),
                # Installed backends run durable turns too, on their own harness.
                AgentSession.backend_id != DEFAULT_AGENT_BACKEND,
                has_approvals,
            ),
        )

        if case_id is not None:
            has_case_interaction = (
                select(CaseAgentSessionInteraction.id)
                .where(
                    CaseAgentSessionInteraction.workspace_id == self.workspace_id,
                    CaseAgentSessionInteraction.case_id == case_id,
                    CaseAgentSessionInteraction.agent_session_id == AgentSession.id,
                )
                .exists()
            )
            base_stmt = base_stmt.where(has_case_interaction)

        if entity_type is not None:
            base_stmt = base_stmt.where(AgentSession.entity_type == entity_type)
        if created_by is not None:
            base_stmt = base_stmt.where(AgentSession.created_by == created_by)
        if participating:
            viewer_id = self.role.user_id
            base_stmt = base_stmt.where(
                participating_clause(viewer_id) if viewer_id is not None else false()
            )
        if agent_preset_id is not None:
            base_stmt = base_stmt.where(AgentSession.agent_preset_id == agent_preset_id)
        if created_after is not None:
            base_stmt = base_stmt.where(AgentSession.created_at >= created_after)
        if updated_after is not None:
            base_stmt = base_stmt.where(AgentSession.updated_at >= updated_after)
        if created_before is not None:
            base_stmt = base_stmt.where(AgentSession.created_at <= created_before)
        if updated_before is not None:
            base_stmt = base_stmt.where(AgentSession.updated_at <= updated_before)

        # The status-filtered scan can hydrate up to
        # GROUP_SCAN_MAX_SESSIONS sessions per request. Load only the columns the
        # provider actually reads so we don't repeatedly pull heavy JSONB fields
        # (tools, mcp_integrations, agents_binding, work_dir_snapshot, artifacts)
        # that enrichment never touches. `id` is loaded explicitly because the
        # PK is `surrogate_id`, so SQLAlchemy would otherwise skip the UUID `id`.
        # `include_tools` is the exception: the case-scoped list shows each
        # session's tools, and is a single small page rather than a grouped scan.
        tool_columns = (
            (
                AgentSession.tools,
                AgentSession.mcp_integrations,
                AgentSession.agent_preset_id,
                AgentSession.agent_preset_version_id,
            )
            if include_tools
            else ()
        )
        base_stmt = base_stmt.options(
            load_only(
                AgentSession.id,
                AgentSession.title,
                AgentSession.created_by,
                AgentSession.entity_type,
                AgentSession.entity_id,
                AgentSession.curr_run_id,
                AgentSession.source_wf_exec_id,
                AgentSession.trigger_chain,
                AgentSession.backend_id,
                AgentSession.last_error,
                AgentSession.created_at,
                AgentSession.updated_at,
                *tool_columns,
                raiseload=True,
            )
        )

        if search:
            like_term = f"%{search}%"
            # Workflow-initiated sessions display the workflow alias/title in
            # the list, so match those as well as the session title.
            workflow_match = (
                select(Workflow.id)
                .where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id == AgentSession.entity_id,
                    or_(
                        Workflow.title.ilike(like_term),
                        Workflow.alias.ilike(like_term),
                    ),
                )
                .exists()
            )
            base_stmt = base_stmt.where(
                or_(
                    AgentSession.title.ilike(like_term),
                    cast(AgentSession.entity_id, String).ilike(like_term),
                    workflow_match,
                )
            )
        return base_stmt

    async def list_items(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
        reverse: bool = False,
        order_by: str | None = None,
        sort: Literal["asc", "desc"] | None = None,
        search: str | None = None,
        case_id: uuid.UUID | None = None,
        statuses: Collection[AgentSessionStatusGroup] | None = None,
        entity_type: AgentSessionEntity | None = None,
        created_by: uuid.UUID | None = None,
        participating: bool = False,
        agent_preset_id: uuid.UUID | None = None,
        created_after: datetime | None = None,
        updated_after: datetime | None = None,
        created_before: datetime | None = None,
        updated_before: datetime | None = None,
    ) -> CursorPaginatedResponse[AgentSessionSearchItem]:
        """List sessions with cursor pagination.

        ``statuses`` keeps only sessions in one of those statuses. Naming every
        status, or none, lists them all.
        """
        wanted = frozenset(statuses or ())
        if wanted and wanted != frozenset(AgentSessionStatusGroup):
            return await self._list_items_by_status(
                limit=limit,
                cursor=cursor,
                reverse=reverse,
                order_by=order_by,
                sort=sort,
                search=search,
                case_id=case_id,
                statuses=wanted,
                entity_type=entity_type,
                created_by=created_by,
                participating=participating,
                agent_preset_id=agent_preset_id,
                created_after=created_after,
                updated_after=updated_after,
                created_before=created_before,
                updated_before=updated_before,
            )

        # Only the ungrouped case-scoped list returns the sessions' tools.
        include_tools = case_id is not None
        base_stmt = self._base_query(
            search,
            case_id=case_id,
            entity_type=entity_type,
            created_by=created_by,
            participating=participating,
            agent_preset_id=agent_preset_id,
            created_after=created_after,
            updated_after=updated_after,
            created_before=created_before,
            updated_before=updated_before,
            include_tools=include_tools,
        )

        # Determine sort column and direction
        sort_col = order_by or "created_at"
        sort_desc = sort != "asc"
        # Scan in the direction that walks toward the rows adjacent to the
        # cursor. Reverse pagination flips the scan so the LIMIT keeps the rows
        # closest to the cursor; the page is reversed back into display order
        # below. Without this flip a reverse page orders descending before
        # truncating and skips the rows immediately before the cursor.
        scan_desc = sort_desc if not reverse else not sort_desc

        sort_column = (
            AgentSession.updated_at
            if sort_col == "updated_at"
            else AgentSession.created_at
        )
        order_clause = sort_column.desc() if scan_desc else sort_column.asc()

        # Apply cursor filtering with composite (sort_value, id) for stable pagination
        if cursor:
            try:
                cursor_data = self.decode_cursor(cursor)
                cursor_value = cursor_data.sort_value
                cursor_id = uuid.UUID(cursor_data.id)

                # Select the correct column based on sort_col
                cursor_col = (
                    AgentSession.updated_at
                    if sort_col == "updated_at"
                    else AgentSession.created_at
                )

                # Use composite filter: (sort_col, id) to handle timestamp collisions
                if sort_desc:
                    if reverse:
                        # Going backwards from cursor in desc order = get items after cursor
                        base_stmt = base_stmt.where(
                            or_(
                                cursor_col > cursor_value,
                                and_(
                                    cursor_col == cursor_value,
                                    AgentSession.id > cursor_id,
                                ),
                            )
                        )
                    else:
                        # Going forward from cursor in desc order = get items before cursor
                        base_stmt = base_stmt.where(
                            or_(
                                cursor_col < cursor_value,
                                and_(
                                    cursor_col == cursor_value,
                                    AgentSession.id < cursor_id,
                                ),
                            )
                        )
                else:
                    if reverse:
                        base_stmt = base_stmt.where(
                            or_(
                                cursor_col < cursor_value,
                                and_(
                                    cursor_col == cursor_value,
                                    AgentSession.id < cursor_id,
                                ),
                            )
                        )
                    else:
                        base_stmt = base_stmt.where(
                            or_(
                                cursor_col > cursor_value,
                                and_(
                                    cursor_col == cursor_value,
                                    AgentSession.id > cursor_id,
                                ),
                            )
                        )
            except (ValueError, KeyError) as e:
                # Surface malformed cursors as a client error so the router can
                # return 400 instead of silently falling back to the first page.
                raise ValueError(f"Invalid cursor: {e}") from e

        # Apply ordering with id as secondary sort for stable pagination. The id
        # tiebreaker must match the scan direction so the composite keyset stays
        # consistent with the cursor predicates above.
        id_order = AgentSession.id.desc() if scan_desc else AgentSession.id.asc()
        stmt = base_stmt.order_by(order_clause, id_order).limit(limit + 1)

        result = await self.session.execute(stmt)
        sessions = list(result.scalars().all())

        # Check if there are more items
        has_more = len(sessions) > limit
        if has_more:
            sessions = sessions[:limit]

        # The scan ran in scan_desc order; reverse back into display order so
        # the page reads in the requested sort regardless of pagination
        # direction.
        if reverse:
            sessions.reverse()

        # Enrich sessions
        items = await self._enrich_sessions(sessions, include_tools=include_tools)

        # Generate cursors
        next_cursor = None
        prev_cursor = None

        if items:
            if has_more:
                last_item = items[-1]
                # Get the session for this item to access the sort column value
                last_session = next(
                    (s for s in sessions if s.id == last_item.source_id), None
                )
                if last_session:
                    # Use the correct column value based on sort_col
                    sort_value = (
                        last_session.updated_at
                        if sort_col == "updated_at"
                        else last_session.created_at
                    )
                    next_cursor = self.encode_cursor(
                        id=last_item.id,
                        sort_column=sort_col,
                        sort_value=sort_value,
                    )
            if cursor:
                first_item = items[0]
                first_session = next(
                    (s for s in sessions if s.id == first_item.source_id), None
                )
                if first_session:
                    # Use the correct column value based on sort_col
                    sort_value = (
                        first_session.updated_at
                        if sort_col == "updated_at"
                        else first_session.created_at
                    )
                    prev_cursor = self.encode_cursor(
                        id=first_item.id,
                        sort_column=sort_col,
                        sort_value=sort_value,
                    )

        return CursorPaginatedResponse(
            items=items,
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            has_more=has_more,
            has_previous=cursor is not None,
            total_estimate=None,
        )

    async def _fetch_approval_counts(
        self,
        session_ids: Sequence[uuid.UUID],
        status: ApprovalStatus,
    ) -> dict[uuid.UUID, int]:
        """Return the count of approvals with ``status`` per session id.

        Sessions with no matching approvals are absent from the mapping.
        """
        if not session_ids:
            return {}

        stmt = (
            select(Approval.session_id, func.count(Approval.id))
            .where(
                Approval.workspace_id == self.workspace_id,
                Approval.session_id.in_(list(session_ids)),
                Approval.status == status,
            )
            .group_by(Approval.session_id)
        )
        result = await self.session.execute(stmt)
        return {
            session_id: int(count or 0)
            for session_id, count in result.all()
            if session_id is not None
        }

    async def _fetch_cancelled_session_ids(
        self,
        session_ids: Sequence[uuid.UUID],
    ) -> set[uuid.UUID]:
        """Return the sessions whose latest turn the user stopped.

        Turns are not serialized, so a stopped run can save its cancelled marker
        after the next run's rows, and a run stopped before it wrote anything
        saves only its marker. The latest turn is the run whose first row is the
        latest, and it was stopped if that run has a marker.
        """
        if not session_ids:
            return set()

        history_filter = and_(
            AgentSessionHistory.workspace_id == self.workspace_id,
            AgentSessionHistory.session_id.in_(list(session_ids)),
        )
        run_starts = (
            select(
                AgentSessionHistory.session_id,
                AgentSessionHistory.curr_run_id,
                func.min(AgentSessionHistory.surrogate_id).label("first_row_id"),
            )
            .where(history_filter, AgentSessionHistory.curr_run_id.is_not(None))
            .group_by(AgentSessionHistory.session_id, AgentSessionHistory.curr_run_id)
            .subquery()
        )
        latest_start_ids = select(func.max(run_starts.c.first_row_id)).group_by(
            run_starts.c.session_id
        )
        latest_runs = (
            select(run_starts.c.session_id, run_starts.c.curr_run_id)
            .where(run_starts.c.first_row_id.in_(latest_start_ids))
            .subquery()
        )
        result = await self.session.execute(
            select(AgentSessionHistory.session_id).join(
                latest_runs,
                and_(
                    AgentSessionHistory.session_id == latest_runs.c.session_id,
                    AgentSessionHistory.curr_run_id == latest_runs.c.curr_run_id,
                    history_filter,
                    AgentSessionHistory.kind == MessageKind.CANCELLED.value,
                ),
            )
        )
        return set(result.scalars().all())

    async def _classify_sessions_for_group(
        self,
        sessions: Sequence[AgentSession],
        *,
        statuses: frozenset[AgentSessionStatusGroup],
    ) -> dict[uuid.UUID, AgentSessionStatusGroup]:
        """Classify sessions into display groups without full enrichment.

        Pulls only the signals group membership needs so scanned-but-discarded
        sessions skip workflow/user lookups, metadata construction, and
        serialization. The APPROVAL_REQUIRED path additionally skips the Temporal
        status fan-out, which it does not depend on.

        The group rules below must stay in sync with the status grouping in the
        sessions UI.
        """
        session_ids = [s.id for s in sessions]
        pending_counts = await self._fetch_approval_counts(
            session_ids, ApprovalStatus.PENDING
        )

        if statuses == {AgentSessionStatusGroup.APPROVAL_REQUIRED}:
            return {
                s.id: (
                    AgentSessionStatusGroup.APPROVAL_REQUIRED
                    if pending_counts.get(s.id, 0) > 0
                    else AgentSessionStatusGroup.COMPLETED
                )
                for s in sessions
            }

        run_statuses = await self._resolve_live_statuses(sessions)

        classifications: dict[uuid.UUID, AgentSessionStatusGroup] = {}
        for s in sessions:
            if pending_counts.get(s.id, 0) > 0:
                classifications[s.id] = AgentSessionStatusGroup.APPROVAL_REQUIRED
                continue
            run_status = run_statuses.get(s.id)
            if run_status is RunStatus.RUNNING:
                classifications[s.id] = AgentSessionStatusGroup.RUNNING
            elif run_status is RunStatus.ERROR:
                classifications[s.id] = AgentSessionStatusGroup.ERROR
            else:
                # A denied or cancelled approval is the user's decision, not a
                # failure, so it never makes the run an error.
                classifications[s.id] = AgentSessionStatusGroup.COMPLETED
        return classifications

    async def _list_items_by_status(
        self,
        *,
        limit: int,
        cursor: str | None,
        reverse: bool,
        order_by: str | None,
        sort: Literal["asc", "desc"] | None,
        search: str | None,
        statuses: frozenset[AgentSessionStatusGroup],
        case_id: uuid.UUID | None = None,
        entity_type: AgentSessionEntity | None = None,
        created_by: uuid.UUID | None = None,
        participating: bool = False,
        agent_preset_id: uuid.UUID | None = None,
        created_after: datetime | None = None,
        updated_after: datetime | None = None,
        created_before: datetime | None = None,
        updated_before: datetime | None = None,
    ) -> CursorPaginatedResponse[AgentSessionSearchItem]:
        """List items in any of the given statuses.

        Group membership requires enrichment (approval counts and live Temporal
        status), so this scans sessions in keyset batches, classifies each
        batch, and stops once enough matches are collected or the scan cap is
        reached.

        The cursor encodes the scan position (created_at/updated_at + id of the
        last scanned session), not the last returned item. This means "show
        more" resumes the scan where it left off rather than restarting from the
        top, so groups whose matching items sit beyond GROUP_SCAN_MAX_SESSIONS
        candidates are still reachable.
        """
        sort_col = "updated_at" if order_by == "updated_at" else "created_at"
        sort_desc = sort != "asc"
        scan_desc = sort_desc if not reverse else not sort_desc
        column = (
            AgentSession.updated_at
            if sort_col == "updated_at"
            else AgentSession.created_at
        )

        base_stmt = self._base_query(
            search,
            case_id=case_id,
            entity_type=entity_type,
            created_by=created_by,
            participating=participating,
            agent_preset_id=agent_preset_id,
            created_after=created_after,
            updated_after=updated_after,
            created_before=created_before,
            updated_before=updated_before,
        )
        # Narrow the scan with the SQL predicate each status implies. They are
        # necessary, not sufficient, so the batches below are still classified.
        # COMPLETED implies none, so naming it leaves the scan unnarrowed.
        if AgentSessionStatusGroup.COMPLETED not in statuses:
            pending_exists = (
                select(Approval.id)
                .where(
                    Approval.session_id == AgentSession.id,
                    Approval.status == ApprovalStatus.PENDING,
                )
                .exists()
            )
            # Only a non-errored session with a current run can be RUNNING; this
            # also bounds the live describe fan-out to those sessions.
            may_run = and_(
                AgentSession.last_error.is_(None),
                AgentSession.curr_run_id.is_not(None),
            )
            # ERROR comes from a persisted error or a current run that
            # reconciles to dead.
            may_error = or_(
                AgentSession.last_error.is_not(None),
                AgentSession.curr_run_id.is_not(None),
            )
            implied = {
                AgentSessionStatusGroup.APPROVAL_REQUIRED: pending_exists,
                AgentSessionStatusGroup.RUNNING: may_run,
                AgentSessionStatusGroup.ERROR: may_error,
            }
            base_stmt = base_stmt.where(
                or_(*(implied[status] for status in sorted(statuses)))
            )

        # Decode cursor as a scan-position keyset (sort_value + id of last
        # scanned session). This lets subsequent pages resume exactly where
        # the previous scan stopped instead of restarting from the top.
        last_key: tuple[Any, uuid.UUID] | None = None
        if cursor:
            try:
                cursor_data = self.decode_cursor(cursor)
                last_key = (cursor_data.sort_value, uuid.UUID(cursor_data.id))
            except (ValueError, KeyError) as e:
                # Surface malformed cursors as a client error so the router can
                # return 400 instead of silently restarting the scan.
                raise ValueError(f"Invalid status-filtered cursor: {e}") from e

        matches: list[AgentSession] = []
        scanned = 0
        exhausted = False

        while len(matches) < limit + 1 and scanned < GROUP_SCAN_MAX_SESSIONS:
            stmt = base_stmt
            if last_key is not None:
                last_value, last_id = last_key
                if scan_desc:
                    stmt = stmt.where(
                        or_(
                            column < last_value,
                            and_(column == last_value, AgentSession.id < last_id),
                        )
                    )
                else:
                    stmt = stmt.where(
                        or_(
                            column > last_value,
                            and_(column == last_value, AgentSession.id > last_id),
                        )
                    )
            order_clause = column.desc() if scan_desc else column.asc()
            id_order = AgentSession.id.desc() if scan_desc else AgentSession.id.asc()
            stmt = stmt.order_by(order_clause, id_order).limit(GROUP_SCAN_BATCH_SIZE)

            result = await self.session.execute(stmt)
            sessions = list(result.scalars().all())
            if not sessions:
                exhausted = True
                break

            scanned += len(sessions)
            last_session = sessions[-1]
            last_key = (getattr(last_session, sort_col), last_session.id)

            # Lightweight pass: classify the batch from raw signals only, so
            # discarded sessions never pay for full enrichment.
            classifications = await self._classify_sessions_for_group(
                sessions, statuses=statuses
            )
            matches.extend(
                session
                for session in sessions
                if classifications[session.id] in statuses
            )

            if len(sessions) < GROUP_SCAN_BATCH_SIZE:
                exhausted = True
                break

        # Full enrichment runs only for the sessions that make the page.
        page_sessions = matches[:limit]
        raw_has_more = len(matches) > limit or not exhausted
        next_cursor: str | None = None
        if raw_has_more:
            if last_key is not None:
                if len(matches) > limit:
                    # Item-based cursor: skip past the last item on this page.
                    last_session = page_sessions[-1]
                    next_cursor = self.encode_cursor(
                        id=last_session.id,
                        sort_column=sort_col,
                        sort_value=getattr(last_session, sort_col),
                    )
                else:
                    # Scan-position cursor: resume scanning from where we stopped.
                    scan_value, scan_id = last_key
                    next_cursor = self.encode_cursor(
                        id=scan_id,
                        sort_column=sort_col,
                        sort_value=scan_value,
                    )

        prev_cursor: str | None = None
        if cursor and page_sessions:
            first_session = page_sessions[0]
            prev_cursor = self.encode_cursor(
                id=first_session.id,
                sort_column=sort_col,
                sort_value=getattr(first_session, sort_col),
            )

        if reverse:
            page_sessions.reverse()

        page_items = await self._enrich_sessions(page_sessions)
        if reverse:
            next_cursor, prev_cursor = prev_cursor, next_cursor
            # In reverse mode "next" walks back toward newer items, which only
            # exists when this page produced an anchor cursor. Tying it to a bare
            # `cursor is not None` would advertise has_more=true with
            # next_cursor=None on an empty page, enabling a dead pagination
            # control.
            has_more = next_cursor is not None
            has_previous = raw_has_more
        else:
            has_more = raw_has_more
            has_previous = cursor is not None

        return CursorPaginatedResponse(
            items=page_items,
            next_cursor=next_cursor,
            prev_cursor=prev_cursor,
            has_more=has_more,
            has_previous=has_previous,
            total_estimate=None,
        )

    async def count_pending_items(self) -> int:
        """Count listed sessions that have a pending approval."""
        stmt = (
            select(func.count(distinct(AgentSession.id)))
            .select_from(AgentSession)
            .join(Approval, Approval.session_id == AgentSession.id)
            .where(
                Approval.workspace_id == self.workspace_id,
                Approval.status == ApprovalStatus.PENDING,
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.spawned_by_session_id.is_(None),
                AgentSession.forked_from_session_id.is_(None),
            )
        )
        count = await self.session.scalar(stmt)
        return int(count or 0)

    async def _preset_tools_by_session(
        self, sessions: Sequence[AgentSession]
    ) -> dict[uuid.UUID, tuple[list[str], list[str]]]:
        """Actions and MCP integrations of each session's agent preset.

        A session stores only the tools selected on it; a preset's tools live
        on the preset version the session is pinned to, or on the preset's
        current version when it is not pinned. Two small lookups for the page.
        """
        version_by_session: dict[uuid.UUID, uuid.UUID] = {}
        unpinned: dict[uuid.UUID, list[uuid.UUID]] = {}
        for session in sessions:
            if session.agent_preset_version_id is not None:
                version_by_session[session.id] = session.agent_preset_version_id
            elif session.agent_preset_id is not None:
                unpinned.setdefault(session.agent_preset_id, []).append(session.id)

        if unpinned:
            preset_stmt = select(AgentPreset.id, AgentPreset.current_version_id).where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.id.in_(unpinned),
            )
            for preset_id, version_id in (
                await self.session.execute(preset_stmt)
            ).all():
                if version_id is not None:
                    for session_id in unpinned[preset_id]:
                        version_by_session[session_id] = version_id

        if not version_by_session:
            return {}

        version_stmt = select(
            AgentPresetVersion.id,
            AgentPresetVersion.actions,
            AgentPresetVersion.mcp_integrations,
        ).where(
            AgentPresetVersion.workspace_id == self.workspace_id,
            AgentPresetVersion.id.in_(set(version_by_session.values())),
        )
        versions = {
            version_id: (actions or [], mcp_integrations or [])
            for version_id, actions, mcp_integrations in (
                await self.session.execute(version_stmt)
            ).all()
        }
        return {
            session_id: versions[version_id]
            for session_id, version_id in version_by_session.items()
            if version_id in versions
        }

    async def _triggers_by_session(
        self, sessions: Sequence[AgentSession]
    ) -> dict[uuid.UUID, TriggerSummary]:
        """The trigger that started each trigger-started preset session.

        Batched into one query for the page. Requires ``trigger:read`` (without
        it, returns empty so callers get ``None``). For triggers that exist in
        this workspace and pass their kind's read scope and entitlement, returns
        ``id``, ``name``, and ``kind``; otherwise (deleted, not in this
        workspace, or unreadable kind) returns an empty ``TriggerSummary()``
        with ``id``, ``name``, and ``kind`` all ``None``.
        """
        scopes = self.role.scopes or frozenset()
        if not has_scope(scopes, "trigger:read"):
            return {}

        trigger_id_by_session: dict[uuid.UUID, uuid.UUID] = {}
        for session in sessions:
            if (
                session.entity_type == AgentSessionEntity.AGENT_PRESET
                and session.created_by is None
                and session.trigger_chain
            ):
                trigger_id_by_session[session.id] = session.trigger_chain[-1]

        if not trigger_id_by_session:
            return {}

        rows = (
            (
                await self.session.execute(
                    select(Trigger.id, Trigger.name, Trigger.kind).where(
                        Trigger.workspace_id == self.workspace_id,
                        Trigger.id.in_(set(trigger_id_by_session.values())),
                    )
                )
            )
            .tuples()
            .all()
        )
        found: dict[uuid.UUID, tuple[str, str]] = {
            trigger_id: (name, raw_kind) for trigger_id, name, raw_kind in rows
        }

        readable_kinds: dict[str, TriggerKind | str | None] = {}
        entitlement_cache: dict[Entitlement, bool] = {}
        for _, raw_kind in found.values():
            if raw_kind in readable_kinds:
                continue
            read_scope: str | None
            entitlement: Entitlement | None
            resolved_kind: TriggerKind | str
            if raw_kind in KNOWN_TRIGGER_KINDS:
                resolved_kind = TriggerKind(raw_kind)
                handler = get_handler(resolved_kind)
                read_scope = handler.read_scope
                entitlement = handler.entitlement
            elif (ext_access := extension_kind_read_access(raw_kind)) is not None:
                resolved_kind = ext_access.kind
                read_scope = ext_access.read_scope
                entitlement = ext_access.entitlement
            else:
                readable_kinds[raw_kind] = None
                continue
            if read_scope is not None and not has_scope(scopes, read_scope):
                readable_kinds[raw_kind] = None
                continue
            if entitlement is not None:
                if self.role.organization_id is None:
                    readable_kinds[raw_kind] = None
                    continue
                entitled = entitlement_cache.get(entitlement)
                if entitled is None:
                    entitled = await is_org_entitled(
                        self.session, self.role.organization_id, entitlement
                    )
                    entitlement_cache[entitlement] = entitled
                if not entitled:
                    readable_kinds[raw_kind] = None
                    continue
            readable_kinds[raw_kind] = resolved_kind

        summaries: dict[uuid.UUID, TriggerSummary] = {}
        for session_id, trigger_id in trigger_id_by_session.items():
            row = found.get(trigger_id)
            if row is None:
                # Trigger was deleted or is outside this workspace: never expose its ID.
                summaries[session_id] = TriggerSummary()
                continue
            name, raw_kind = row
            kind = readable_kinds.get(raw_kind)
            if kind is None:
                # Trigger kind is unreadable by this caller: never expose its ID or name.
                summaries[session_id] = TriggerSummary()
                continue
            summaries[session_id] = TriggerSummary(id=trigger_id, name=name, kind=kind)
        return summaries

    async def _enrich_sessions(
        self,
        sessions: Sequence[AgentSession],
        *,
        include_tools: bool = False,
    ) -> list[AgentSessionSearchItem]:
        """Transform sessions to search items with workflow metadata.

        ``include_tools`` adds the tools and MCP integrations each session was
        given; the caller must have loaded those columns.
        """
        if not sessions:
            return []

        # Reading a preset's configuration needs `agent:read`; without it the
        # row shows only the tools stored on the session itself.
        can_read_presets = has_scope(self.role.scopes or frozenset(), "agent:read")
        tools_by_session = (
            await self._preset_tools_by_session(sessions)
            if include_tools and can_read_presets
            else {}
        )

        approval_session_ids = [s.id for s in sessions]
        approvals_by_session: dict[uuid.UUID, list[Approval]] = {}
        if approval_session_ids:
            approval_stmt = select(Approval).where(
                Approval.workspace_id == self.workspace_id,
                Approval.session_id.in_(approval_session_ids),
            )
            approval_result = await self.session.execute(approval_stmt)
            for approval in approval_result.scalars().all():
                if approval.session_id:
                    approvals_by_session.setdefault(approval.session_id, []).append(
                        approval
                    )

        # Fetch workflow metadata for sessions with entity_id
        workflow_ids = {s.entity_id for s in sessions if s.entity_id}
        # A channel thread a workflow started is owned by the channel, so its
        # workflow is only named by the run recorded on the session. Naming it
        # takes the scope that reading the run does.
        can_read_workflows = has_scope(self.role.scopes or frozenset(), "workflow:read")
        source_workflow_ids: dict[uuid.UUID, uuid.UUID] = {}
        for s in sessions:
            if (
                can_read_workflows
                and s.entity_type == AgentSessionEntity.EXTERNAL_CHANNEL
                and s.source_wf_exec_id
            ):
                try:
                    wf_id, _ = exec_id_to_parts(s.source_wf_exec_id)
                except ValueError:
                    continue
                source_workflow_ids[s.id] = wf_id
        workflow_ids.update(source_workflow_ids.values())
        workflows_by_id: dict[uuid.UUID, _WorkflowRef] = {}
        run_statuses = await self._resolve_live_statuses(sessions)
        cancelled_session_ids = await self._fetch_cancelled_session_ids(
            approval_session_ids
        )
        channel_threads = await channel_threads_by_session(
            self.session, self.role, sessions
        )
        triggers_by_session = await self._triggers_by_session(sessions)

        if workflow_ids:
            workflow_stmt = select(Workflow.id, Workflow.title, Workflow.alias).where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id.in_(list(workflow_ids)),
            )
            workflow_result = await self.session.execute(workflow_stmt)
            workflows_by_id = {
                wf_id: _WorkflowRef(id=wf_id, title=wf_title, alias=wf_alias)
                for wf_id, wf_title, wf_alias in workflow_result.tuples().all()
            }

        # Fetch creators for user-initiated sessions
        creator_ids = {s.created_by for s in sessions if s.created_by}
        users_by_id: dict[uuid.UUID, User] = {}
        if creator_ids:
            user_stmt = select(User).where(User.id.in_(list(creator_ids)))  # ty: ignore[missing-attribute]
            user_result = await self.session.execute(user_stmt)
            users_by_id = {u.id: u for u in user_result.scalars().all()}

        # Transform to AgentSessionSearchItem
        items: list[AgentSessionSearchItem] = []
        for session in sessions:
            session_approvals = approvals_by_session.get(session.id, [])

            # Calculate status
            pending_count = sum(
                1 for a in session_approvals if a.status == ApprovalStatus.PENDING
            )
            run_status = run_statuses.get(session.id)
            # Surface a Temporal-style status name the frontend's existing
            # mapping understands. This is derived from the persisted run
            # outcome, not a live describe of a stale execution.
            temporal_status_name = _RUN_STATUS_TO_TEMPORAL_NAME.get(run_status)
            last_error = session.last_error
            # Only a finished latest turn can read as cancelled.
            cancelled = (
                run_status not in (RunStatus.RUNNING, RunStatus.ERROR)
                and session.id in cancelled_session_ids
            )
            if cancelled:
                temporal_status_name = WorkflowExecutionStatus.CANCELED.name

            # Denied approvals are the user's decision, not a failure, so only a
            # pending approval or the latest run's own outcome sets the status.
            if pending_count > 0:
                status = AgentSessionItemStatus.PENDING
                status_group = AgentSessionStatusGroup.APPROVAL_REQUIRED
            elif run_status is RunStatus.ERROR:
                status = AgentSessionItemStatus.FAILED
                status_group = AgentSessionStatusGroup.ERROR
            elif run_status is RunStatus.RUNNING:
                status = AgentSessionItemStatus.COMPLETED
                status_group = AgentSessionStatusGroup.RUNNING
            else:
                status = AgentSessionItemStatus.COMPLETED
                status_group = AgentSessionStatusGroup.COMPLETED

            # Build preview text
            if pending_count > 0:
                preview = f"{pending_count} pending approval{'s' if pending_count != 1 else ''}"
            elif run_status is RunStatus.RUNNING:
                preview = "Execution in progress"
            elif run_status is RunStatus.ERROR:
                # Prefer the persisted error summary so the list row hints at why
                # without opening the run; fall back to a generic label.
                preview = last_error or "Execution failed"
            elif cancelled:
                preview = "Execution cancelled"
            elif run_status is None and not session_approvals:
                preview = "Agent session"
            else:
                preview = "Execution completed"

            # Get creator info
            created_by: UserSummary | None = None
            if session.created_by and session.created_by in users_by_id:
                user = users_by_id[session.created_by]
                created_by = UserSummary(
                    id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                )

            # Get workflow info
            workflow_summary: WorkflowSummary | None = None
            title = session.title or "Agent session"

            source_workflow_id = source_workflow_ids.get(session.id)
            source_workflow = (
                workflows_by_id.get(source_workflow_id) if source_workflow_id else None
            )
            if source_workflow is not None:
                workflow_summary = WorkflowSummary(
                    id=source_workflow.id,
                    title=source_workflow.title or "Untitled workflow",
                    alias=source_workflow.alias,
                    wf_exec_id=session.source_wf_exec_id,
                )
            elif session.entity_id and session.entity_id in workflows_by_id:
                workflow = workflows_by_id[session.entity_id]
                workflow_summary = WorkflowSummary(
                    id=workflow.id,
                    title=workflow.title or "Untitled workflow",
                    alias=workflow.alias,
                    wf_exec_id=session.source_wf_exec_id,
                )
                # Use workflow alias or title as the item title
                title = workflow.alias or workflow.title or title

            # Build metadata
            metadata: dict[str, Any] = {
                "entity_type": session.entity_type,
                "entity_id": str(session.entity_id) if session.entity_id else None,
                "pending_count": pending_count,
                "total_approvals": len(session_approvals),
                "temporal_status": temporal_status_name,
                "last_error": last_error,
                "approvals": [
                    {
                        "id": str(a.id),
                        "tool_name": a.tool_name,
                        "status": a.status,
                    }
                    for a in session_approvals
                ],
            }
            if include_tools:
                preset_tools, preset_mcp = tools_by_session.get(session.id, ([], []))
                metadata["tools"] = _merge_unique(session.tools, preset_tools)
                metadata["mcp_integrations"] = _merge_unique(
                    session.mcp_integrations, preset_mcp
                )

            items.append(
                AgentSessionSearchItem(
                    id=session.id,
                    type=(
                        AgentSessionItemType.APPROVAL
                        if session_approvals
                        else AgentSessionItemType.AGENT_RUN
                    ),
                    title=title,
                    preview=preview,
                    status=status,
                    status_group=status_group,
                    unread=pending_count > 0,
                    created_at=session.created_at,
                    updated_at=session.updated_at,
                    workflow=workflow_summary,
                    trigger=triggers_by_session.get(session.id),
                    created_by=created_by,
                    source_id=session.id,  # Always use parent session ID
                    source_type="agent_session",
                    metadata=metadata,
                    channel_thread=channel_threads.get(session.id),
                )
            )

        return items
