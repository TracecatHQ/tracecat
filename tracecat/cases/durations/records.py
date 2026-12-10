"""Case duration records added, edited or removed by hand."""

from __future__ import annotations

import uuid

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from tracecat.cases.durations.schemas import (
    CaseDurationCreate,
    CaseDurationRead,
    CaseDurationUpdate,
)
from tracecat.cases.durations.service import (
    CaseDurationService,
    load_definition_entity,
)
from tracecat.cases.event_schemas import CaseDurationSnapshot, DurationChangedEvent
from tracecat.cases.events import CaseEventsService
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    Case,
    CaseDuration,
    CaseDurationDefinition,
    CaseEvent,
)
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.service import requires_entitlement
from tracecat.tiers.enums import Entitlement


class CaseDurationRecordsService(CaseDurationService):
    """Deprecated: edits a case's stored duration records by hand.

    Each edit is recorded as a ``duration_changed`` case event. Reads compute
    durations from case events, but show a record edited here, under its own
    ID, until a later event of a type its definition's anchors use. The
    endpoints are deprecated and will be removed with the ``case_duration``
    table.

    Kept apart from ``CaseDurationService`` because case events sync
    durations through that service, so it cannot import the events service.
    """

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def create_duration(
        self, case: Case | uuid.UUID, params: CaseDurationCreate
    ) -> CaseDurationRead:
        """Create a persisted case duration record."""

        case_obj = await self._resolve_case(case)
        definition = await self._definition(params.definition_id)
        await self._ensure_unique_case_duration(case_obj.id, params.definition_id)
        await self._validate_event_references(
            case_obj.id, params.start_event_id, params.end_event_id
        )

        entity = CaseDuration(
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            case_id=case_obj.id,
            definition_id=params.definition_id,
            start_event_id=params.start_event_id,
            end_event_id=params.end_event_id,
            started_at=params.started_at,
            ended_at=params.ended_at,
            duration=params.duration,
        )
        self.session.add(entity)
        try:
            await self._record_duration_change(
                case_obj,
                entity.id,
                definition_name=definition.name,
                old=None,
                new=CaseDurationSnapshot.model_validate(entity),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(exc, "uq_case_duration_case_definition"):
                raise
            raise TracecatValidationError(
                "A duration for this definition already exists on the case"
            ) from exc
        await self.session.refresh(entity)
        return self._to_read_model(entity)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def update_duration(
        self, case: Case | uuid.UUID, duration_id: uuid.UUID, params: CaseDurationUpdate
    ) -> CaseDurationRead:
        """Update a persisted case duration record."""

        case_obj = await self._resolve_case(case)
        updates = params.model_dump(exclude_unset=True)
        if "definition_id" in updates and updates["definition_id"] is None:
            raise TracecatValidationError("definition_id cannot be null")
        # An empty update changes nothing, so it reads without locking.
        entity = await self._get_case_duration_entity(
            duration_id, case_obj.id, for_update=bool(updates)
        )
        if not updates:
            return self._to_read_model(entity)

        await self._validate_event_references(
            case_obj.id, updates.get("start_event_id"), updates.get("end_event_id")
        )
        old = CaseDurationSnapshot.model_validate(entity)

        if (definition_id := updates.get("definition_id")) is not None:
            await self._definition(definition_id)
            await self._ensure_unique_case_duration(
                case_obj.id, definition_id, exclude_id=entity.id
            )
            entity.definition_id = definition_id

        for field in (
            "start_event_id",
            "end_event_id",
            "started_at",
            "ended_at",
            "duration",
        ):
            if field in updates:
                setattr(entity, field, updates[field])

        self.session.add(entity)
        try:
            new = CaseDurationSnapshot.model_validate(entity)
            if new != old:
                definition = await self._definition(new.definition_id)
                await self._record_duration_change(
                    case_obj,
                    entity.id,
                    definition_name=definition.name,
                    old=old,
                    new=new,
                )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(exc, "uq_case_duration_case_definition"):
                raise
            raise TracecatValidationError(
                "A duration for this definition already exists on the case"
            ) from exc
        await self.session.refresh(entity)
        return self._to_read_model(entity)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def delete_duration(
        self, case: Case | uuid.UUID, duration_id: uuid.UUID
    ) -> None:
        """Delete a persisted case duration record."""

        case_obj = await self._resolve_case(case)
        entity = await self._get_case_duration_entity(
            duration_id, case_obj.id, for_update=True
        )
        definition = await self._definition(entity.definition_id)
        await self._record_duration_change(
            case_obj,
            entity.id,
            definition_name=definition.name,
            old=CaseDurationSnapshot.model_validate(entity),
            new=None,
        )
        await self.session.delete(entity)
        await self.session.commit()

    async def _definition(self, definition_id: uuid.UUID) -> CaseDurationDefinition:
        # The endpoints check their own write scope; reading the definition
        # here must not also need case:read.
        return await load_definition_entity(
            self.session, self.workspace_id, definition_id
        )

    async def _record_duration_change(
        self,
        case: Case,
        duration_id: uuid.UUID,
        *,
        definition_name: str,
        old: CaseDurationSnapshot | None,
        new: CaseDurationSnapshot | None,
    ) -> None:
        """Record a duration record added, edited or removed by hand."""
        await CaseEventsService(session=self.session, role=self.role).create_event(
            case=case,
            event=DurationChangedEvent(
                duration_id=duration_id,
                definition_name=definition_name,
                old=old,
                new=new,
            ),
            # A recompute would overwrite the record edited by hand.
            sync_durations=False,
        )

    async def _validate_event_references(
        self, case_id: uuid.UUID, *event_ids: uuid.UUID | None
    ) -> None:
        requested = {event_id for event_id in event_ids if event_id is not None}
        if not requested:
            return
        found = set(
            await self.session.scalars(
                select(CaseEvent.id)
                .where(
                    CaseEvent.workspace_id == self.workspace_id,
                    CaseEvent.case_id == case_id,
                    CaseEvent.id.in_(requested),
                )
                .with_for_update(read=True, key_share=True)
            )
        )
        if found != requested:
            raise TracecatNotFoundError("Duration event not found on case")

    async def _ensure_unique_case_duration(
        self,
        case_id: uuid.UUID,
        definition_id: uuid.UUID,
        *,
        exclude_id: uuid.UUID | None = None,
    ) -> None:
        stmt = select(CaseDuration.id).where(
            CaseDuration.workspace_id == self.workspace_id,
            CaseDuration.case_id == case_id,
            CaseDuration.definition_id == definition_id,
        )
        if exclude_id is not None:
            stmt = stmt.where(CaseDuration.id != exclude_id)
        result = await self.session.execute(stmt)
        if result.scalars().first() is not None:
            raise TracecatValidationError(
                "A duration for this definition already exists on the case"
            )

    async def _get_case_duration_entity(
        self, duration_id: uuid.UUID, case_id: uuid.UUID, *, for_update: bool = False
    ) -> CaseDuration:
        # Reads list a duration with no stored record under its definition's
        # ID, so that ID finds the case's record for the definition, if any.
        stmt = (
            select(CaseDuration)
            .where(
                or_(
                    CaseDuration.id == duration_id,
                    CaseDuration.definition_id == duration_id,
                ),
                CaseDuration.workspace_id == self.workspace_id,
                CaseDuration.case_id == case_id,
            )
            # A record's own ID wins over a definition ID.
            .order_by((CaseDuration.id == duration_id).desc())
            .limit(1)
        )
        if for_update:
            # Lock and reload, so the caller's before-and-after history
            # describes the row as no concurrent edit can change it.
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        result = await self.session.execute(stmt)
        entity = result.scalars().first()
        if entity is None:
            raise TracecatNotFoundError(
                f"Case duration {duration_id} not found for this case"
            )
        return entity

    def _to_read_model(self, entity: CaseDuration) -> CaseDurationRead:
        return CaseDurationRead.model_validate(entity)
