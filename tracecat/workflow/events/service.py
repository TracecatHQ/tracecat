"""Workflow event persistence."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from tracecat.db.models import Workflow, WorkflowEvent
from tracecat.identifiers.workflow import WorkflowID
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.events.enums import WorkflowEventType, WorkflowUpdateSection
from tracecat.workflow.events.schemas import (
    RunViewedEvent,
    WorkflowEventVariant,
    WorkflowUpdatedEvent,
)

RUN_VIEW_EVENT_DEDUP_WINDOW = timedelta(minutes=5)
WORKFLOW_UPDATE_COALESCE_WINDOW = timedelta(minutes=5)
MAX_ACTIVITY_EVENTS = 500

# Keys are WorkflowUpdate fields and WorkflowEditDocument sections.
_WORKFLOW_FIELD_TO_SECTION: dict[str, WorkflowUpdateSection] = {
    "metadata": WorkflowUpdateSection.METADATA,
    "title": WorkflowUpdateSection.METADATA,
    "description": WorkflowUpdateSection.METADATA,
    "status": WorkflowUpdateSection.METADATA,
    "alias": WorkflowUpdateSection.METADATA,
    "error_handler": WorkflowUpdateSection.METADATA,
    "icon_url": WorkflowUpdateSection.METADATA,
    "version": WorkflowUpdateSection.METADATA,
    "definition": WorkflowUpdateSection.DEFINITION,
    "entrypoint": WorkflowUpdateSection.DEFINITION,
    "expects": WorkflowUpdateSection.DEFINITION,
    "expects_order": WorkflowUpdateSection.DEFINITION,
    "returns": WorkflowUpdateSection.DEFINITION,
    "config": WorkflowUpdateSection.DEFINITION,
    "layout": WorkflowUpdateSection.LAYOUT,
    "schedules": WorkflowUpdateSection.SCHEDULES,
    "case_trigger": WorkflowUpdateSection.CASE_TRIGGER,
}


def workflow_update_sections(fields: Iterable[str]) -> set[WorkflowUpdateSection]:
    """Map workflow field or edit document section names to their sections.

    Raises:
        KeyError: If a name has no section, so new fields cannot go unrecorded.
    """
    return {_WORKFLOW_FIELD_TO_SECTION[field] for field in fields}


def changed_workflow_fields(
    workflow: Workflow, updates: Mapping[str, Any]
) -> list[str]:
    """Return the sorted names of ``updates`` whose values differ on ``workflow``."""
    # getattr: update payloads name Workflow columns dynamically.
    return sorted(
        key for key, value in updates.items() if getattr(workflow, key) != value
    )


class WorkflowEventsService(BaseWorkspaceService):
    """Record and list stored workflow events."""

    service_name = "workflow_events"

    def add_event(
        self,
        workflow_id: WorkflowID,
        event: WorkflowEventVariant,
    ) -> WorkflowEvent:
        """Add a workflow event to the session without committing."""
        db_event = WorkflowEvent(
            workspace_id=self.workspace_id,
            workflow_id=workflow_id,
            type=event.type,
            data=event.model_dump(exclude={"type"}, mode="json"),
            user_id=self.role.user_id,
        )
        self.session.add(db_event)
        return db_event

    async def record_workflow_updated(
        self,
        workflow_id: WorkflowID,
        changed_sections: Iterable[WorkflowUpdateSection],
    ) -> WorkflowEvent | None:
        """Add a ``workflow_updated`` event to the session without committing.

        Layout-only changes are not recorded. Folds into the workflow's latest
        event when that is the same user's update within the coalesce window.
        """
        sections = set(changed_sections) - {WorkflowUpdateSection.LAYOUT}
        if not sections:
            return None
        if self.role.user_id is not None:
            latest = await self._latest_event(workflow_id)
            if (
                latest is not None
                and latest.type == WorkflowEventType.WORKFLOW_UPDATED
                and latest.user_id == self.role.user_id
                and latest.created_at
                >= datetime.now(UTC) - WORKFLOW_UPDATE_COALESCE_WINDOW
            ):
                previous = WorkflowUpdatedEvent.model_validate(latest.data)
                merged = WorkflowUpdatedEvent(
                    changed_sections=sorted(sections | set(previous.changed_sections))
                )
                latest.data = merged.model_dump(exclude={"type"}, mode="json")
                return latest
        return self.add_event(
            workflow_id, WorkflowUpdatedEvent(changed_sections=sorted(sections))
        )

    async def _latest_event(self, workflow_id: WorkflowID) -> WorkflowEvent | None:
        statement = (
            select(WorkflowEvent)
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == workflow_id,
            )
            .order_by(
                WorkflowEvent.created_at.desc(), WorkflowEvent.surrogate_id.desc()
            )
            .limit(1)
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def record_run_viewed(
        self, workflow_id: WorkflowID, wf_exec_id: str
    ) -> WorkflowEvent | None:
        """Add a ``run_viewed`` event to the session without committing.

        Returns:
            The new event, or ``None`` when the actor is not a user, the
            workflow was deleted, or the same user already viewed this run
            within the dedupe window.
        """
        if self.role.user_id is None:
            return None
        cutoff = datetime.now(UTC) - RUN_VIEW_EVENT_DEDUP_WINDOW
        workflow_exists = (
            select(Workflow.id)
            .where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_id,
            )
            .exists()
        )
        already_viewed = (
            select(WorkflowEvent.id)
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == workflow_id,
                WorkflowEvent.type == WorkflowEventType.RUN_VIEWED,
                WorkflowEvent.user_id == self.role.user_id,
                WorkflowEvent.data["wf_exec_id"].astext == wf_exec_id,
                WorkflowEvent.created_at >= cutoff,
            )
            .exists()
        )
        result = await self.session.execute(select(workflow_exists, already_viewed))
        exists, viewed = result.tuples().one()
        if not exists or viewed:
            return None
        return self.add_event(workflow_id, RunViewedEvent(wf_exec_id=wf_exec_id))

    async def list_events(
        self, workflow_id: WorkflowID, *, since: datetime
    ) -> tuple[Sequence[WorkflowEvent], bool]:
        """List a workflow's newest stored events since ``since``.

        Returns:
            Up to ``MAX_ACTIVITY_EVENTS`` events, newest first, and whether
            older events in the window were left out.
        """
        statement = (
            select(WorkflowEvent)
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == workflow_id,
                WorkflowEvent.created_at >= since,
            )
            .order_by(
                WorkflowEvent.created_at.desc(), WorkflowEvent.surrogate_id.desc()
            )
            .limit(MAX_ACTIVITY_EVENTS + 1)
        )
        events = (await self.session.execute(statement)).scalars().all()
        return events[:MAX_ACTIVITY_EVENTS], len(events) > MAX_ACTIVITY_EVENTS
