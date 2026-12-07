"""Case event persistence service."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import partial

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.cases.agent_sessions.service import (
    CaseAgentSessionInteractionService,
)
from tracecat.cases.change_lines import change_lines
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
    CaseEventRead,
    CaseEventsWithUsers,
    CaseEventVariant,
    CaseViewedEvent,
    CommentDeletedEventRead,
    CommentReplyDeletedEventRead,
    TaskAssigneeChangedEventRead,
)
from tracecat.cases.triggers.outbox import enqueue_case_trigger, enqueue_case_triggers
from tracecat.cases.triggers.types import CaseCommentWorkflowTrigger
from tracecat.change_sets.enums import ChangeActorType, ChangeVia
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.change_sets.service import ChangeSetService, read_change_set
from tracecat.change_sets.types import AgentActor
from tracecat.db.models import Case, CaseEvent, CaseEventChange, ChangeSet, User
from tracecat.service import BaseWorkspaceService

CASE_VIEW_EVENT_DEDUP_WINDOW = timedelta(minutes=5)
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

    async def list_events_with_users(self, case: Case) -> CaseEventsWithUsers:
        """List a case's events with their actors and the users they mention.

        Returns:
            The events, newest first, each with an ``actor``, and every user
            they mention (actors, people they ran on behalf of, assignees,
            comment authors).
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
                CaseEvent.case_id == case.id,
            )
            .order_by(CaseEvent.created_at.desc(), CaseEvent.surrogate_id.desc())
        )
        rows = (await self.session.execute(statement)).tuples().all()
        names = await self.change_sets.display_names(
            change_set for _, change_set in rows if change_set is not None
        )
        user_ids: set[uuid.UUID] = set()
        events: list[CaseEventRead] = []
        for db_evt, change_set in rows:
            actor = _event_actor(db_evt, change_set, names)
            evt = CaseEventRead.model_validate(
                {
                    "type": db_evt.type,
                    "user_id": db_evt.user_id,
                    "created_at": db_evt.created_at,
                    "actor": actor,
                    **db_evt.data,
                }
            )
            user_ids.update(_referenced_user_ids(evt))
            if actor.actor_type == ChangeActorType.USER and actor.actor_id:
                user_ids.add(actor.actor_id)
            if actor.on_behalf_of_user_id is not None:
                user_ids.add(actor.on_behalf_of_user_id)
            events.append(evt)
        # Same query as auth.users.search_users, which can't be imported here
        # without a cycle (auth.users -> organization -> cases.service).
        users = (
            await self.session.scalars(
                select(User).where(User.__table__.c.id.in_(user_ids))
            )
            if user_ids
            else []
        )
        return CaseEventsWithUsers(
            events=events,
            users=[UserRead.model_validate(u, from_attributes=True) for u in users],
        )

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
    ) -> CaseEvent:
        """Create a non-committing activity record for a case.

        The event's change lines (``case_event_change``) go out in the same
        flush. With ``publish_case_trigger``, a case trigger outbox row is added
        in the same transaction when the event may start a workflow.
        ``comment_workflow`` is the workflow a user picked on a comment; it
        always gets a row. ``agent`` credits the event to that agent instead of
        the request's actor.
        """
        change_set_id = await self.change_sets.current_id(
            system=system_generated, agent=agent
        )
        db_event = self._new_event(
            case,
            event,
            change_set_id=change_set_id,
            user_id=None if system_generated else self.role.user_id,
        )
        self.session.add(db_event)
        self.session.add_all(self._new_lines(db_event, event))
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
            enqueue_case_duration_sync_after_commit(
                self.session,
                workspace_id=case.workspace_id,
                case_id=case.id,
                event_type=event_type,
                reason="case_event",
                inline_fallback=partial(
                    sync_case_duration,
                    case.workspace_id,
                    case.id,
                    event_types={event_type},
                ),
            )

        return db_event

    async def create_events(
        self,
        items: Sequence[tuple[Case, CaseEventVariant]],
        *,
        publish_case_triggers: bool = True,
    ) -> list[CaseEvent]:
        """Create non-committing activity records for many cases in one flush.

        Writes change lines, publishes case triggers and syncs durations like
        ``create_event``, checking trigger subscriptions once per event type
        and syncing each case once per event type. Agent session interactions
        are not recorded.

        Args:
            items: The events, each with its case.
            publish_case_triggers: Add case trigger outbox rows. Off for side
                effects of a configuration change, such as a deleted tag.
        """
        if not items:
            return []
        change_set_id = await self.change_sets.current_id()
        db_events: list[CaseEvent] = []
        for case, event in items:
            db_event = self._new_event(
                case, event, change_set_id=change_set_id, user_id=self.role.user_id
            )
            db_events.append(db_event)
            self.session.add(db_event)
            self.session.add_all(self._new_lines(db_event, event))
        await self.session.flush()
        if publish_case_triggers:
            await enqueue_case_triggers(self.session, events=db_events)

        synced: set[tuple[uuid.UUID, str]] = set()
        for (case, _), db_event in zip(items, db_events, strict=True):
            event_type = CaseEventType(db_event.type).value
            if (case.id, event_type) in synced:
                continue
            synced.add((case.id, event_type))
            enqueue_case_duration_sync_after_commit(
                self.session,
                workspace_id=case.workspace_id,
                case_id=case.id,
                event_type=event_type,
                reason="case_event",
                inline_fallback=partial(
                    sync_case_duration,
                    case.workspace_id,
                    case.id,
                    event_types={event_type},
                ),
            )
        return db_events

    def _new_event(
        self,
        case: Case,
        event: CaseEventVariant,
        *,
        change_set_id: uuid.UUID,
        user_id: uuid.UUID | None,
    ) -> CaseEvent:
        return CaseEvent(
            # Set here, not at flush, so change lines can name the event.
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            case_id=case.id,
            type=event.type,
            data=event.model_dump(exclude={"type"}, mode="json"),
            user_id=user_id,
            change_set_id=change_set_id,
        )

    def _new_lines(
        self, db_event: CaseEvent, event: CaseEventVariant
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
            for line in change_lines(event)
        ]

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


def _event_actor(
    event: CaseEvent,
    change_set: ChangeSet | None,
    names: dict[uuid.UUID, str],
) -> ChangeSetRead:
    """The actor of an event, from its change set or, for older events, its user."""
    if change_set is not None:
        return read_change_set(change_set, names)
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
        case _:
            pass
    if evt.root.user_id is not None:
        user_ids.add(evt.root.user_id)
    return user_ids
