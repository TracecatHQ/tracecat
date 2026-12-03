"""Workflow event persistence."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from tracecat.authz.controls import require_scope
from tracecat.db.models import Workflow, WorkflowEvent
from tracecat.identifiers.workflow import WorkflowID, WorkflowUUID
from tracecat.service import BaseWorkspaceService
from tracecat.workflow.events.enums import WorkflowEventType, WorkflowUpdateSection

RUN_VIEW_EVENT_DEDUP_WINDOW = timedelta(minutes=5)
WORKFLOW_UPDATE_COALESCE_WINDOW = timedelta(minutes=5)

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
    "object": WorkflowUpdateSection.DEFINITION,
    "layout": WorkflowUpdateSection.LAYOUT,
    "schedules": WorkflowUpdateSection.SCHEDULES,
    "case_trigger": WorkflowUpdateSection.CASE_TRIGGER,
}


def workflow_update_sections(
    fields_or_sections: Iterable[str],
    *,
    include_layout: bool = True,
) -> list[str]:
    """Normalize workflow field or section names into canonical section names."""
    sections: set[WorkflowUpdateSection] = set()
    for name in fields_or_sections:
        section = _WORKFLOW_FIELD_TO_SECTION.get(name)
        if section is None:
            continue
        if not include_layout and section == WorkflowUpdateSection.LAYOUT:
            continue
        sections.add(section)
    return sorted(section.value for section in sections)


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
        workflow_id: WorkflowID | uuid.UUID,
        event_type: WorkflowEventType,
        data: Mapping[str, Any] | None = None,
    ) -> WorkflowEvent:
        """Add a workflow event to the session without committing."""
        event = WorkflowEvent(
            workspace_id=self.workspace_id,
            workflow_id=WorkflowUUID.new(workflow_id),
            type=event_type.value,
            data=dict(data or {}),
            user_id=self.role.user_id,
        )
        self.session.add(event)
        return event

    async def record_workflow_updated(
        self,
        workflow_id: WorkflowID | uuid.UUID,
        changed_fields: Iterable[str],
        *,
        coalesce_window: timedelta = WORKFLOW_UPDATE_COALESCE_WINDOW,
    ) -> WorkflowEvent | None:
        """Add a ``workflow_updated`` event to the session without committing.

        Folds into the workflow's latest event when that is the same user's
        update within ``coalesce_window``, so a burst of edits is one entry.
        """
        fields = set(workflow_update_sections(changed_fields, include_layout=False))
        if not fields:
            return None
        if self.role.user_id is not None:
            latest = await self._latest_event(workflow_id)
            if (
                latest is not None
                and latest.type == WorkflowEventType.WORKFLOW_UPDATED.value
                and latest.user_id == self.role.user_id
                and latest.created_at >= datetime.now(UTC) - coalesce_window
            ):
                merged = fields | set(latest.data.get("changed_fields", []))
                latest.data = {**latest.data, "changed_fields": sorted(merged)}
                return latest
        return self.add_event(
            workflow_id,
            WorkflowEventType.WORKFLOW_UPDATED,
            {"changed_fields": sorted(fields)},
        )

    async def _latest_event(
        self, workflow_id: WorkflowID | uuid.UUID
    ) -> WorkflowEvent | None:
        statement = (
            select(WorkflowEvent)
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == WorkflowUUID.new(workflow_id),
            )
            .order_by(
                WorkflowEvent.created_at.desc(), WorkflowEvent.surrogate_id.desc()
            )
            .limit(1)
        )
        return (await self.session.execute(statement)).scalar_one_or_none()

    @require_scope("workflow:read")
    async def record_run_viewed(
        self,
        workflow_id: WorkflowID,
        wf_exec_id: str,
        *,
        dedupe_window: timedelta = RUN_VIEW_EVENT_DEDUP_WINDOW,
    ) -> WorkflowEvent | None:
        """Record that the current user viewed a run, at most once per window.

        Returns:
            The new event, or ``None`` when the actor is not a user or the same
            user already viewed this run within ``dedupe_window``.
        """
        if self.role.user_id is None:
            return None
        cutoff = datetime.now(UTC) - dedupe_window
        statement = (
            select(WorkflowEvent.id)
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == WorkflowUUID.new(workflow_id),
                WorkflowEvent.type == WorkflowEventType.RUN_VIEWED.value,
                WorkflowEvent.user_id == self.role.user_id,
                WorkflowEvent.data["wf_exec_id"].astext == wf_exec_id,
                WorkflowEvent.created_at >= cutoff,
            )
            .limit(1)
        )
        if (await self.session.execute(statement)).first() is not None:
            return None
        event = self.add_event(
            workflow_id, WorkflowEventType.RUN_VIEWED, {"wf_exec_id": wf_exec_id}
        )
        await self.session.commit()
        return event

    async def list_events(
        self, workflow_id: WorkflowID, *, since: datetime
    ) -> Sequence[WorkflowEvent]:
        """List stored events for a workflow since ``since``, newest first."""
        statement = (
            select(WorkflowEvent)
            .where(
                WorkflowEvent.workspace_id == self.workspace_id,
                WorkflowEvent.workflow_id == WorkflowUUID.new(workflow_id),
                WorkflowEvent.created_at >= since,
            )
            .order_by(
                WorkflowEvent.created_at.desc(), WorkflowEvent.surrogate_id.desc()
            )
        )
        result = await self.session.execute(statement)
        return result.scalars().all()
