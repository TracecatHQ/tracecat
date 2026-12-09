"""Case event persistence service."""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import partial

from sqlalchemy import exists, false, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from tracecat.auth.types import Role
from tracecat.cases.agent_sessions.service import (
    CaseAgentSessionInteractionService,
)
from tracecat.cases.change_lines import CASE_KEY, ChangeLine, change_lines
from tracecat.cases.durations.materialization import sync_case_duration
from tracecat.cases.durations.sync_queue import (
    enqueue_case_duration_sync_after_commit,
)
from tracecat.cases.enums import (
    CaseAgentSessionInteractionOperation,
    CaseEventType,
)
from tracecat.cases.event_schemas import (
    AssigneeChangedEventRead,
    CaseDeletedEventRead,
    CaseEventRead,
    CaseEventsWithUsers,
    CaseEventVariant,
    CaseViewedEvent,
    CommentDeletedEventRead,
    CommentReplyDeletedEventRead,
    CreatedEventRead,
    TaskAssigneeChangedEventRead,
)
from tracecat.cases.triggers.outbox import enqueue_case_trigger, enqueue_case_triggers
from tracecat.cases.triggers.types import CaseCommentWorkflowTrigger
from tracecat.cases.types import CaseOverrides
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.change_sets.overrides import select_overrides
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.change_sets.service import ChangeSetService, is_automated
from tracecat.change_sets.types import AgentActor
from tracecat.contexts import ctx_run
from tracecat.db.models import (
    Case,
    CaseDurationDefinition,
    CaseEvent,
    CaseEventChange,
    ChangeSet,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.service import BaseWorkspaceService

CASE_VIEW_EVENT_DEDUP_WINDOW = timedelta(minutes=5)
_BULK_CHUNK_SIZE = 1000
"""Events written per flush when a definition delete records many cases."""
_CHILD_MUTATION_EVENTS = frozenset(
    {
        CaseEventType.ATTACHMENT_CREATED,
        CaseEventType.ATTACHMENT_DELETED,
        CaseEventType.COMMENT_DELETED,
        CaseEventType.COMMENT_REPLY_DELETED,
        CaseEventType.DROPDOWN_VALUE_CHANGED,
        CaseEventType.TABLE_ROW_LINKED,
        CaseEventType.TABLE_ROW_UNLINKED,
        CaseEventType.TAG_ADDED,
        CaseEventType.TAG_REMOVED,
    }
)


def enqueue_case_event_duration_sync(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    case_id: uuid.UUID,
    event_type: str,
) -> None:
    """Sync a case's stored durations for an event type after commit.

    Kept for rollback compatibility; removed in the contract release.
    """
    enqueue_case_duration_sync_after_commit(
        session,
        workspace_id=workspace_id,
        case_id=case_id,
        event_type=event_type,
        reason="case_event",
        inline_fallback=partial(
            sync_case_duration, workspace_id, case_id, event_types={event_type}
        ),
    )


class CaseEventsService(BaseWorkspaceService):
    """Service for managing case events."""

    service_name = "case_events"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.agent_session_interactions = CaseAgentSessionInteractionService(
            session=self.session,
            role=self.role,
        )
        self.change_sets = ChangeSetService(session=self.session, role=self.role)

    async def list_events(self, case: Case) -> Sequence[CaseEvent]:
        """List all events for a case."""
        statement = (
            select(CaseEvent)
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id == case.id,
            )
            .order_by(CaseEvent.created_at.desc(), CaseEvent.surrogate_id.desc())
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def list_events_with_users(self, case_id: uuid.UUID) -> CaseEventsWithUsers:
        """List a case's events with their actors and the users they mention.

        Reads by ID, so a deleted case's events, which end with its case
        deleted event, stay readable.

        Args:
            case_id: The case, live or deleted.

        Returns:
            The events, newest first, each with an ``actor``, and every user
            they mention (actors, people they ran on behalf of, assignees,
            comment authors).

        Raises:
            TracecatNotFoundError: The case does not exist and has no events.
        """
        statement = (
            select(CaseEvent, ChangeSet)
            .outerjoin(
                ChangeSet,
                (ChangeSet.id == CaseEvent.change_set_id)
                & (ChangeSet.workspace_id == CaseEvent.workspace_id),
            )
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id == case_id,
            )
            .order_by(CaseEvent.created_at.desc(), CaseEvent.surrogate_id.desc())
        )
        rows = (await self.session.execute(statement)).tuples().all()
        if not rows and not await self._case_exists(case_id):
            raise TracecatNotFoundError(f"Case with ID {case_id} not found")
        overrides = await self._overrides(case_id)
        # An override's change set is its event's, so it is among these.
        actors = await self.change_sets.named_actors(
            [change_set for _, change_set in rows if change_set is not None]
        )
        user_ids: set[uuid.UUID] = set()
        event_actors: list[ChangeSetRead] = []
        events: list[CaseEventRead] = []
        for db_evt, change_set in rows:
            actor = (
                actors[change_set.id]
                if change_set is not None
                else _legacy_event_actor(db_evt)
            )
            overrider_id = overrides.overriders.get(db_evt.id)
            overridden_by = (
                actors.get(overrider_id) if overrider_id is not None else None
            )
            evt = CaseEventRead.model_validate(
                {
                    "type": db_evt.type,
                    "user_id": db_evt.user_id,
                    "created_at": db_evt.created_at,
                    "actor": actor,
                    "overridden_by": overridden_by,
                    "is_override": db_evt.id in overrides.override_event_ids,
                    **db_evt.data,
                }
            )
            user_ids |= _referenced_user_ids(evt)
            event_actors.append(actor)
            if overridden_by is not None:
                event_actors.append(overridden_by)
            events.append(evt)
        return CaseEventsWithUsers(
            events=events,
            users=await self.change_sets.users_named(event_actors, extra_ids=user_ids),
        )

    async def _case_exists(self, case_id: uuid.UUID) -> bool:
        case = await self.session.scalar(
            select(Case.id).where(
                Case.workspace_id == self.workspace_id, Case.id == case_id
            )
        )
        return case is not None

    async def _overrides(self, case_id: uuid.UUID) -> CaseOverrides:
        """Which of a case's events were overridden, by whom, and which overrode."""
        overridden = aliased(CaseEventChange)
        rows = await self.session.execute(
            select_overrides(
                self.workspace_id,
                CaseEventChange,
                overridden,
                CaseEventChange.event_id,
                overridden.event_id,
                CaseEventChange.change_set_id,
            )
            .where(CaseEventChange.case_id == case_id)
            .order_by(CaseEventChange.created_at, CaseEventChange.id)
        )
        result = CaseOverrides(overriders={}, override_event_ids=set())
        for event_id, overridden_event_id, change_set_id in rows.tuples():
            result.override_event_ids.add(event_id)
            if change_set_id is not None:
                result.overriders.setdefault(overridden_event_id, change_set_id)
        return result

    async def create_event(
        self,
        case: Case,
        event: CaseEventVariant,
        *,
        publish_case_trigger: bool = True,
        comment_workflow: CaseCommentWorkflowTrigger | None = None,
        sync_durations: bool = True,
        system_generated: bool = False,
        record_agent_interaction: bool = True,
        agent: AgentActor | None = None,
        extra_lines: Sequence[ChangeLine] = (),
    ) -> CaseEvent:
        """Create a non-committing activity record for a case.

        The event's change lines (``case_event_change``) go out in the same
        flush, followed by ``extra_lines``. With ``publish_case_trigger``, a
        case trigger outbox row is added in the same transaction when the
        event may start a workflow. ``comment_workflow`` is the workflow a user
        picked on a comment; it always gets a row. ``agent`` credits the event
        to that agent instead of the request's actor.
        """
        change_set = await self.change_sets.current(
            system=system_generated, agent=agent
        )
        db_event = self._new_event(
            case.id,
            event,
            change_set_id=change_set.id,
            user_id=None if system_generated else self.role.user_id,
        )
        lines = self._new_lines(db_event, event, extra_lines)
        if change_set.human:
            await self._link_superseded(lines)
        self.session.add(db_event)
        self.session.add_all(lines)
        await self.session.flush()

        if (
            record_agent_interaction
            and not system_generated
            and event.type in _CHILD_MUTATION_EVENTS
        ):
            await self.agent_session_interactions.record_from_context(
                case_id=case.id,
                operation=CaseAgentSessionInteractionOperation.UPDATE,
            )

        event_type = (
            db_event.type.value if hasattr(db_event.type, "value") else db_event.type
        )

        if publish_case_trigger:
            await enqueue_case_trigger(
                self.session, event=db_event, comment_workflow=comment_workflow
            )

        if sync_durations:
            self._enqueue_duration_sync(case.id, event_type)

        return db_event

    async def create_events(
        self, items: Sequence[tuple[Case, CaseEventVariant]]
    ) -> list[CaseEvent]:
        """Create non-committing activity records for many cases in one flush.

        Writes change lines, publishes case triggers and syncs durations like
        ``create_event``, checking trigger subscriptions once per event type
        and syncing each case once per event type. Agent session interactions
        are not recorded.
        """
        if not items:
            return []
        change_set = await self.change_sets.current()
        db_events: list[CaseEvent] = []
        lines: list[CaseEventChange] = []
        for case, event in items:
            db_event = self._new_event(
                case.id, event, change_set_id=change_set.id, user_id=self.role.user_id
            )
            db_events.append(db_event)
            lines.extend(self._new_lines(db_event, event))
        if change_set.human:
            await self._link_superseded(lines)
        self.session.add_all(db_events)
        self.session.add_all(lines)
        await self.session.flush()
        await enqueue_case_triggers(self.session, events=db_events)

        synced: set[tuple[uuid.UUID, str]] = set()
        for (case, _), db_event in zip(items, db_events, strict=True):
            event_type = CaseEventType(db_event.type).value
            if (case.id, event_type) in synced:
                continue
            synced.add((case.id, event_type))
            self._enqueue_duration_sync(case.id, event_type)
        return db_events

    async def record_removed_values(
        self, items: Sequence[tuple[uuid.UUID, CaseEventVariant]]
    ) -> None:
        """Record the values a delete elsewhere removes from cases.

        One event per affected case, with its change lines, in the request's
        change set, without committing. Rows are written in chunks so a
        definition used by many cases stays cheap. A definition delete is a
        configuration change, not a change someone made to a case, so these
        events start no case triggers and record no agent session
        interaction. A duration may start or end on such an event, so each
        affected case's durations sync after commit, unless the workspace has
        no duration definitions. For the same reason, these lines never look
        up the line they supersede, so a definition delete is never an
        override.

        Args:
            items: Each affected case's ID and its event.
        """
        if not items:
            return
        change_set_id = await self.change_sets.current_id()
        sync_durations = await self._has_duration_definitions()
        # A table delete can remove several rows from one case: sync it once.
        queued: set[tuple[uuid.UUID, str]] = set()
        for chunk in itertools.batched(items, _BULK_CHUNK_SIZE):
            written: list[CaseEvent | CaseEventChange] = []
            for case_id, event in chunk:
                db_event = self._new_event(
                    case_id,
                    event,
                    change_set_id=change_set_id,
                    user_id=self.role.user_id,
                )
                written.append(db_event)
                written.extend(self._new_lines(db_event, event))
                if sync_durations and (case_id, event.type.value) not in queued:
                    queued.add((case_id, event.type.value))
                    self._enqueue_duration_sync(case_id, event.type.value)
            self.session.add_all(written)
            await self.session.flush()
            # Not read again here: keep the session's identity map small.
            for row in written:
                self.session.expunge(row)

    async def _has_duration_definitions(self) -> bool:
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        CaseDurationDefinition.workspace_id == self.workspace_id
                    )
                )
            )
        )

    def _enqueue_duration_sync(self, case_id: uuid.UUID, event_type: str) -> None:
        enqueue_case_event_duration_sync(
            self.session, self.workspace_id, case_id, event_type
        )

    def _new_event(
        self,
        case_id: uuid.UUID,
        event: CaseEventVariant,
        *,
        change_set_id: uuid.UUID,
        user_id: uuid.UUID | None,
    ) -> CaseEvent:
        data = event.model_dump(exclude={"type"}, mode="json")
        if event.wf_exec_id is None and (run_ctx := ctx_run.get()) is not None:
            # An event made inside a workflow run names that run.
            data["wf_exec_id"] = run_ctx.wf_exec_id
        return CaseEvent(
            # Set here, not at flush, so change lines can name the event.
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            case_id=case_id,
            type=event.type,
            data=data,
            user_id=user_id,
            change_set_id=change_set_id,
        )

    def _new_lines(
        self,
        db_event: CaseEvent,
        event: CaseEventVariant,
        extra_lines: Sequence[ChangeLine] = (),
    ) -> list[CaseEventChange]:
        return [
            CaseEventChange(
                workspace_id=self.workspace_id,
                case_id=db_event.case_id,
                event_id=db_event.id,
                change_set_id=db_event.change_set_id,
                field_key=line.field_key,
                old_value=line.old,
                new_value=line.new,
            )
            for line in [*change_lines(event), *extra_lines]
        ]

    async def _link_superseded(self, lines: Sequence[CaseEventChange]) -> None:
        """Point each of a person's lines at the line it replaces, in one query.

        The replaced line is the latest line of the same case and field from
        another change set; the line is an override (``is_override``) when
        that one is automated. Lines of this transaction's own change set are
        skipped, so changing a field twice in one request still points at the
        value from before the request. The ``case`` line of a create or a
        delete supersedes nothing: deleting a case an agent created is not an
        override.

        Flushing first writes the change itself, which locks the row it
        changes (the case, its fields row, a comment, a task). A concurrent
        automated write to the same field holds or waits for that lock, so it
        either committed before this lookup's snapshot and is found, or comes
        after this line. Tag changes and row links lock the case first, so
        they take turns the same way. A sub-case change writes the child's
        ``parent_id``, so changes to the same child take turns on the child
        row; the ``FOR SHARE`` lock on the parent alone would not serialize
        them. Row unlinks take no lock, so a concurrent write to the same
        link can be missed; the line then points at the one before.
        """
        keys = {
            (line.case_id, line.field_key)
            for line in lines
            if line.field_key != CASE_KEY
        }
        if not keys:
            return
        await self.session.flush()
        automated = func.coalesce(is_automated(ChangeSet), false())
        rows = await self.session.execute(
            select(
                CaseEventChange.case_id,
                CaseEventChange.field_key,
                CaseEventChange.id,
                automated,
            )
            .distinct(CaseEventChange.case_id, CaseEventChange.field_key)
            .outerjoin(
                ChangeSet,
                (ChangeSet.id == CaseEventChange.change_set_id)
                & (ChangeSet.workspace_id == CaseEventChange.workspace_id),
            )
            .where(
                CaseEventChange.workspace_id == self.workspace_id,
                tuple_(CaseEventChange.case_id, CaseEventChange.field_key).in_(keys),
                CaseEventChange.change_set_id.is_distinct_from(lines[0].change_set_id),
            )
            .order_by(
                CaseEventChange.case_id,
                CaseEventChange.field_key,
                CaseEventChange.created_at.desc(),
                CaseEventChange.id.desc(),
            )
        )
        superseded = {
            (case_id, field_key): (line_id, is_override)
            for case_id, field_key, line_id, is_override in rows.tuples()
        }
        for line in lines:
            if (found := superseded.get((line.case_id, line.field_key))) is not None:
                line.supersedes_change_id, line.is_override = found

    async def create_case_viewed_event(
        self,
        case: Case,
        *,
        dedupe_window: timedelta = CASE_VIEW_EVENT_DEDUP_WINDOW,
    ) -> CaseEvent | None:
        """Record a case viewed event if the current user has not viewed recently."""
        if not self.role.user_id:
            return None

        now_utc = datetime.now(UTC)
        statement = (
            select(CaseEvent)
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id == case.id,
                CaseEvent.type == CaseEventType.CASE_VIEWED,
                CaseEvent.user_id == self.role.user_id,
            )
            .order_by(CaseEvent.created_at.desc())
            .limit(1)
        )
        last_event = (await self.session.execute(statement)).scalars().first()
        if last_event:
            last_created_at = last_event.created_at
            if last_created_at.tzinfo is None:
                if datetime.now() - last_created_at < dedupe_window:
                    return None
            elif now_utc - last_created_at < dedupe_window:
                return None

        return await self.create_event(case=case, event=CaseViewedEvent())


def _legacy_event_actor(event: CaseEvent) -> ChangeSetRead:
    """The actor of an event recorded before change sets, from its user."""
    # Older events recorded only the user and, for workflow actions, the run.
    wf_exec_id = (event.data or {}).get("wf_exec_id")
    return ChangeSetRead(
        actor_type=(
            ChangeActorType.USER
            if event.user_id is not None
            else ChangeActorType.UNKNOWN
        ),
        actor_id=event.user_id,
        via=ChangeVia.WORKFLOW if wf_exec_id else None,
        wf_exec_id=wf_exec_id,
    )


def _referenced_user_ids(evt: CaseEventRead) -> set[uuid.UUID]:
    """User IDs an event names in its own fields."""
    user_ids: set[uuid.UUID] = set()
    match evt.root:
        case (
            AssigneeChangedEventRead(old=old, new=new)
            | TaskAssigneeChangedEventRead(old=old, new=new)
        ):
            user_ids.update(uid for uid in (old, new) if uid is not None)
        case (
            CommentDeletedEventRead(author_id=author_id)
            | CommentReplyDeletedEventRead(author_id=author_id)
        ) if author_id is not None:
            user_ids.add(author_id)
        case (
            CreatedEventRead(snapshot=snapshot)
            | CaseDeletedEventRead(snapshot=snapshot)
        ) if snapshot is not None and snapshot.assignee_id is not None:
            user_ids.add(snapshot.assignee_id)
        case _:
            pass
    if evt.root.user_id is not None:
        user_ids.add(evt.root.user_id)
    return user_ids
