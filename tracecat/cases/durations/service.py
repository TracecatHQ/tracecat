"""Service layer for case duration metrics backed by case events."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from slugify import slugify
from sqlalchemy import (
    DateTime,
    bindparam,
    column,
    delete,
    func,
    literal,
    literal_column,
    select,
    true,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.cases.durations.conversion import (
    anchors_to_store,
    move_is_done,
    writes_convert_anchors,
)
from tracecat.cases.durations.legacy_scan import compute_scanned_durations
from tracecat.cases.durations.probe_plan import (
    AnchorProbe,
    plan_probes,
    requires_event_scan,
)
from tracecat.cases.durations.probe_sql import (
    anchor_event_types,
    change_match,
    event_match,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationCapabilities,
    CaseDurationChangeAnchor,
    CaseDurationComputation,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
    CaseDurationMetric,
    CaseDurationRead,
)
from tracecat.cases.durations.storage import (
    StoredAnchor,
    anchor_columns,
    read_anchors,
    read_computed_anchors,
    read_stored_anchors,
    shown_columns,
    write_anchor,
)
from tracecat.cases.durations.sync_queue import (
    CaseDurationSyncReason,
    enqueue_case_duration_sync_after_commit,
    sync_workspace_case_durations_inline,
)
from tracecat.cases.durations.types import EventMatch
from tracecat.cases.enums import CaseEventType
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import Case, CaseDuration, CaseEvent
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB
from tracecat.exceptions import (
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.managed_resources.guard import ensure_unmanaged, hold_for_customer_write
from tracecat.query.execution import transaction_settings
from tracecat.service import BaseWorkspaceService, requires_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.enums import SyncResourceType

# Many probes push the estimate past jit_above_cost, and compiling them cost
# about 100 ms against about 30 ms of execution (40 definitions, 50 cases).
# Case search turns JIT off for the same reason.
_PROBE_PLANNER_SETTINGS: Mapping[str, str] = {"jit": "off"}

# A lower time bound that admits every event, so one predicate covers cases
# with and without a start match.
_NO_LOWER_BOUND = literal_column(
    "'-infinity'::timestamptz", type_=DateTime(timezone=True)
)

# Sorts durations with no stored record after those with one.
_NO_RECORD = datetime.max.replace(tzinfo=UTC)


def _computed_read_model(
    case_id: uuid.UUID,
    computation: CaseDurationComputation,
    *,
    record_id: uuid.UUID | None,
) -> CaseDurationRead:
    """A computed duration in the read model.

    Identified by its stored record's ID when one exists, as before durations
    were computed on read, otherwise by its definition's ID.
    """
    return CaseDurationRead(
        id=record_id or computation.duration_id,
        case_id=case_id,
        definition_id=computation.duration_id,
        start_event_id=computation.start_event_id,
        end_event_id=computation.end_event_id,
        started_at=computation.started_at,
        ended_at=computation.ended_at,
        duration=computation.duration,
    )


# A change anchor matches a change line on an event of any type. Hand edits
# of stored records (``duration_changed``) are not anchor events.
_CHANGE_ANCHOR_EVENT_TYPES = frozenset(CaseEventType) - {CaseEventType.DURATION_CHANGED}


def _definition_event_types(
    definition: CaseDurationDefinitionRead,
) -> set[CaseEventType]:
    """The event types either of a definition's anchors matches.

    Pass the definition as it is shown (``to_definition_read``): a converted
    side then counts as the event anchor it was converted from, whose events
    the stored-record sync ran after before durations moved to change
    anchors. A change anchor built as one counts every event type.
    """
    event_types: set[CaseEventType] = set()
    for anchor in (definition.start_anchor, definition.end_anchor):
        if isinstance(anchor, CaseDurationChangeAnchor):
            event_types.update(_CHANGE_ANCHOR_EVENT_TYPES)
        else:
            event_types.update(anchor_event_types(anchor))
    return event_types


def to_definition_read(entity: CaseDurationDefinitionDB) -> CaseDurationDefinitionRead:
    """A stored definition in the read model, with its anchors as definitions
    show them: a converted side as the event anchor it was converted from."""
    return _definition_read(entity, read_anchors(entity))


def to_computed_definition(
    entity: CaseDurationDefinitionDB,
) -> CaseDurationDefinitionRead:
    """A stored definition with the anchors durations are computed from: a
    converted side as its change anchor."""
    return _definition_read(entity, read_computed_anchors(entity))


def _definition_read(
    entity: CaseDurationDefinitionDB,
    anchors: tuple[CaseDurationAnchor, CaseDurationAnchor],
) -> CaseDurationDefinitionRead:
    start_anchor, end_anchor = anchors
    return CaseDurationDefinitionRead(
        id=entity.id,
        name=entity.name,
        description=entity.description,
        start_anchor=start_anchor,
        end_anchor=end_anchor,
    )


async def load_definitions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    definition_ids: Sequence[uuid.UUID] | None = None,
) -> list[CaseDurationDefinitionRead]:
    """A workspace's duration definitions, oldest first, as the read model
    shows them, with no scope or entitlement check: callers check them.

    Args:
        definition_ids: Return only these definitions; None returns all.
            IDs that match no definition are ignored.
    """
    entities = await _load_definition_entities(
        session, workspace_id, definition_ids=definition_ids
    )
    return [to_definition_read(entity) for entity in entities]


async def load_computed_definitions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    definition_ids: Sequence[uuid.UUID] | None = None,
) -> list[CaseDurationDefinitionRead]:
    """Like ``load_definitions``, with the anchors durations are computed
    from (see ``to_computed_definition``)."""
    entities = await _load_definition_entities(
        session, workspace_id, definition_ids=definition_ids
    )
    return [to_computed_definition(entity) for entity in entities]


async def _load_definition_entities(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    definition_ids: Sequence[uuid.UUID] | None,
) -> Sequence[CaseDurationDefinitionDB]:
    stmt = select(CaseDurationDefinitionDB).where(
        CaseDurationDefinitionDB.workspace_id == workspace_id
    )
    if definition_ids is not None:
        stmt = stmt.where(CaseDurationDefinitionDB.id.in_(definition_ids))
    stmt = stmt.order_by(
        CaseDurationDefinitionDB.created_at.asc(),
        CaseDurationDefinitionDB.id.asc(),
    )
    return (await session.scalars(stmt)).all()


async def load_definition_entity(
    session: AsyncSession, workspace_id: uuid.UUID, definition_id: uuid.UUID
) -> CaseDurationDefinitionDB:
    """One stored definition, with no scope or entitlement check.

    Raises:
        TracecatNotFoundError: If the workspace has no such definition.
    """
    entity = await session.scalar(
        select(CaseDurationDefinitionDB).where(
            CaseDurationDefinitionDB.id == definition_id,
            CaseDurationDefinitionDB.workspace_id == workspace_id,
        )
    )
    if entity is None:
        raise TracecatNotFoundError(
            f"Case duration definition {definition_id} not found in this workspace"
        )
    return entity


def _stored_if_resent(
    written: CaseDurationAnchor | None, stored: StoredAnchor
) -> CaseDurationAnchor:
    """The stored anchor when a side is unset or sent back as it reads.

    The edit dialog sends both anchors on every save, as the read model
    shows them, and the read model leaves out a legacy event anchor's
    timestamp path and raw filters. Writing that copy back would overwrite
    them, so a side that reads the same as the stored one is the stored one,
    which ``anchors_to_store`` keeps as it is stored, conversion included.
    """
    shown = stored.shown
    if written is None:
        return shown
    if written.model_dump(mode="json") == shown.model_dump(mode="json"):
        return shown
    return written


class CaseDurationDefinitionService(BaseWorkspaceService):
    """Manage case duration definitions stored in the database."""

    service_name = "case_duration_definitions"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_definitions(
        self, *, definition_ids: Sequence[uuid.UUID] | None = None
    ) -> list[CaseDurationDefinitionRead]:
        """Return the workspace's duration definitions, oldest first.

        Args:
            definition_ids: Return only these definitions; None returns all.
                IDs that match no definition are ignored.
        """
        return await load_definitions(
            self.session, self.workspace_id, definition_ids=definition_ids
        )

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_definition(
        self, duration_id: uuid.UUID
    ) -> CaseDurationDefinitionRead:
        """Retrieve a single case duration definition."""
        entity = await load_definition_entity(
            self.session, self.workspace_id, duration_id
        )
        return to_definition_read(entity)

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_capabilities(self) -> CaseDurationCapabilities:
        """What definitions this deployment can store."""
        return CaseDurationCapabilities(change_anchors=await move_is_done(self.session))

    @require_scope("case:create")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def create_definition(
        self, params: CaseDurationDefinitionCreate
    ) -> CaseDurationDefinitionRead:
        """Create a new case duration definition.

        Raises:
            TracecatValidationError: If the name is taken, a change anchor is
                paired with a legacy event anchor, or a change anchor is given
                before the move to change anchors is done.
        """
        await hold_for_customer_write(self.session, self.workspace_id)

        await self._ensure_unique_name(params.name)
        # Value-change event anchors are stored as change anchors, next to
        # the event anchors, once the move is done.
        start, end = anchors_to_store(
            params.start_anchor,
            params.end_anchor,
            move_done=await writes_convert_anchors(self.session),
        )

        entity = CaseDurationDefinitionDB(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            **anchor_columns(start, "start"),
            **anchor_columns(end, "end"),
        )
        self.session.add(entity)
        try:
            await self._backfill_after_definition_change(
                reason="duration_definition_created"
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(
                exc, "uq_case_duration_definition_workspace_name"
            ):
                raise
            raise TracecatValidationError(
                f"A duration named '{params.name}' already exists"
            ) from exc
        await self.session.refresh(entity)
        return to_definition_read(entity)

    @require_scope("case:update")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def update_definition(
        self, duration_id: uuid.UUID, params: CaseDurationDefinitionUpdate
    ) -> CaseDurationDefinitionRead:
        """Update an existing case duration definition.

        A side given an event anchor stores it, and once the move is done also
        its conversion; a side given a change anchor that isn't the
        conversion of its stored event anchor clears the event anchor. A side
        sent back as it reads keeps its stored columns, converted or not,
        including a legacy anchor's timestamp path and raw filters, which the
        read model leaves out. Change anchors built as such are rejected until
        the move is done.
        """
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DURATION,
            local_id=duration_id,
        )

        entity = await load_definition_entity(
            self.session, self.workspace_id, duration_id
        )
        updates = params.model_dump(exclude_unset=True)
        if not updates:
            return to_definition_read(entity)

        set_fields = params.model_fields_set
        writes_anchors = bool({"start_anchor", "end_anchor"} & set_fields)
        # Before any attribute change: its SELECT would autoflush the change
        # and lock the row, then wait on the move's advisory lock while the
        # move, holding that lock, waits on the row (a deadlock).
        move_done = (
            await writes_convert_anchors(self.session) if writes_anchors else False
        )

        if (new_name := updates.get("name")) is not None:
            await self._ensure_unique_name(new_name, exclude_id=entity.id)
            entity.name = new_name

        if "description" in updates:
            entity.description = updates["description"]

        changes_measure = False
        if writes_anchors:
            if params.start_anchor is None and "start_anchor" in set_fields:
                raise TracecatValidationError(
                    "Start anchor cannot be null when updating a duration definition."
                )
            if params.end_anchor is None and "end_anchor" in set_fields:
                raise TracecatValidationError(
                    "End anchor cannot be null when updating a duration definition."
                )
            existing = read_stored_anchors(entity)
            # Convert the new pair together: a legacy side keeps both as given.
            start, end = anchors_to_store(
                _stored_if_resent(params.start_anchor, existing[0]),
                _stored_if_resent(params.end_anchor, existing[1]),
                move_done=move_done,
                existing=existing,
            )
            # A side stored as it was keeps its columns untouched.
            if start != existing[0]:
                write_anchor(entity, start, "start")
            if end != existing[1]:
                write_anchor(entity, end, "end")
            # Converting a side, or keeping its conversion, computes the same
            # durations, so only a change to the anchors as shown backfills.
            changes_measure = shown_columns(start, end) != shown_columns(*existing)

        self.session.add(entity)
        try:
            if changes_measure:
                await self._backfill_after_definition_change(
                    reason="duration_definition_updated"
                )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(
                exc, "uq_case_duration_definition_workspace_name"
            ):
                raise
            raise TracecatValidationError(
                f"A duration named '{params.name}' already exists"
            ) from exc
        await self.session.refresh(entity)
        return to_definition_read(entity)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def delete_definition(self, duration_id: uuid.UUID) -> None:
        """Delete a case duration definition."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DURATION,
            local_id=duration_id,
        )

        entity = await load_definition_entity(
            self.session, self.workspace_id, duration_id
        )
        await self.session.delete(entity)
        await self.session.commit()

    async def _backfill_after_definition_change(
        self, *, reason: CaseDurationSyncReason
    ) -> None:
        """Rewrite the workspace's stored durations after commit.

        Kept for rollback compatibility; removed in the contract release.
        Reads compute durations from events, but a rolled-back API reads the
        stored rows, so they must still follow definition changes.
        """
        enqueue_case_duration_sync_after_commit(
            self.session,
            workspace_id=self.workspace_id,
            reason=reason,
            inline_fallback=self._sync_existing_case_durations_inline_after_commit,
        )

    async def _sync_existing_case_durations_inline_after_commit(self) -> bool:
        """Backfill workspace cases through the locked per-case sync path.

        Each case syncs in its own transaction under the case's advisory lock,
        so two concurrent fallbacks (or a fallback racing the consumer) can no
        longer insert the same ``(case_id, definition_id)`` row and roll back
        a whole workspace-wide transaction. Returns False when any case was
        skipped because its lock was held, so the caller's bounded retry can
        re-run this backfill.
        """
        return await sync_workspace_case_durations_inline(
            workspace_id=self.workspace_id
        )

    async def _ensure_unique_name(
        self, name: str, *, exclude_id: uuid.UUID | None = None
    ) -> None:
        stmt = select(CaseDurationDefinitionDB.id).where(
            CaseDurationDefinitionDB.workspace_id == self.workspace_id,
            CaseDurationDefinitionDB.name == name,
        )
        if exclude_id is not None:
            stmt = stmt.where(CaseDurationDefinitionDB.id != exclude_id)
        result = await self.session.execute(stmt)
        if result.scalars().first() is not None:
            raise TracecatValidationError(f"A duration named '{name}' already exists")


class CaseDurationService(BaseWorkspaceService):
    """Compute case durations from case events.

    Reading durations reads definitions, so it needs ``case:read``.
    """

    service_name = "case_durations"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_durations(self, case: Case | uuid.UUID) -> list[CaseDurationRead]:
        """List a case's durations, computed from its events.

        Args:
            case: The case, or its ID.

        Returns:
            One duration per definition, as ``list_durations_for_cases``
            returns them.
        """

        case_obj = await self._resolve_case(case)
        return (await self.list_durations_for_cases([case_obj]))[case_obj.id]

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_durations_for_cases(
        self,
        cases: Sequence[Case],
        *,
        definition_ids: Sequence[uuid.UUID] | None = None,
    ) -> dict[uuid.UUID, list[CaseDurationRead]]:
        """List durations for many cases, computed from their events.

        A duration keeps its stored record's ID when the case has one for
        the definition, so IDs stay what they were before durations were
        computed on read; otherwise its ID is its definition's ID. A record
        edited by hand through the deprecated record endpoints shows its
        stored values until a later event of a type the definition's
        anchors use, and a record removed by hand is left out until then.

        Args:
            cases: Cases in the active workspace.
            definition_ids: Compute only these definitions; None computes
                every definition. IDs that match no definition are ignored.

        Returns:
            Each case's durations: those with a stored record first, in the
            order the records were stored, then the rest in definition order.
        """
        if not cases:
            return {}
        case_ids = list(dict.fromkeys(case.id for case in cases))
        entities = await _load_definition_entities(
            self.session, self.workspace_id, definition_ids=definition_ids
        )
        if not entities:
            return {case_id: [] for case_id in case_ids}
        return await self._read_durations(case_ids, entities)

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_duration(
        self, case: Case | uuid.UUID, duration_id: uuid.UUID
    ) -> CaseDurationRead:
        """Get one of a case's durations, computed from its events.

        Args:
            case: The case, or its ID.
            duration_id: The stored record's ID, or the definition's ID.

        Raises:
            TracecatNotFoundError: Neither a record of this case nor a
                definition in the workspace has this ID, or the case's record
                for the definition was removed by hand.
        """

        case_obj = await self._resolve_case(case)
        record_definition_id = await self.session.scalar(
            select(CaseDuration.definition_id).where(
                CaseDuration.workspace_id == self.workspace_id,
                CaseDuration.case_id == case_obj.id,
                CaseDuration.id == duration_id,
            )
        )
        entity = await load_definition_entity(
            self.session, self.workspace_id, record_definition_id or duration_id
        )
        reads = (await self._read_durations([case_obj.id], [entity]))[case_obj.id]
        if not reads:
            raise TracecatNotFoundError(
                f"Case duration {duration_id} not found for this case"
            )
        return reads[0]

    async def sync_case_durations(
        self, case: Case | uuid.UUID
    ) -> list[CaseDurationComputation]:
        """Store a case's computed durations in ``case_duration``.

        Kept for rollback compatibility; removed in the contract release.
        Reads compute durations from events, but a rolled-back API reads
        these rows. The values are the ones reads compute.
        """
        if not await self.has_entitlement(Entitlement.CASE_ADDONS):
            return []
        case_obj = await self._resolve_case(case)
        computations = (await self.compute_durations([case_obj]))[case_obj.id]

        seen = [computation.duration_id for computation in computations]
        if computations:
            stmt = pg_insert(CaseDuration).values(
                [
                    {
                        "workspace_id": self.workspace_id,
                        "case_id": case_obj.id,
                        "definition_id": computation.duration_id,
                        "start_event_id": computation.start_event_id,
                        "end_event_id": computation.end_event_id,
                        "started_at": computation.started_at,
                        "ended_at": computation.ended_at,
                        "duration": computation.duration,
                    }
                    for computation in computations
                ]
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["case_id", "definition_id"],
                set_={
                    "start_event_id": stmt.excluded.start_event_id,
                    "end_event_id": stmt.excluded.end_event_id,
                    "started_at": stmt.excluded.started_at,
                    "ended_at": stmt.excluded.ended_at,
                    "duration": stmt.excluded.duration,
                    "updated_at": func.now(),
                },
            )
            # RETURNING + populate_existing refreshes any CaseDuration rows
            # already loaded in this session, which the bulk upsert bypasses.
            upserted = await self.session.scalars(
                stmt.returning(CaseDuration),
                execution_options={"populate_existing": True},
            )
            upserted.all()

        delete_stmt = delete(CaseDuration).where(
            CaseDuration.workspace_id == self.workspace_id,
            CaseDuration.case_id == case_obj.id,
        )
        if computations:
            delete_stmt = delete_stmt.where(CaseDuration.definition_id.not_in(seen))
        await self.session.execute(delete_stmt)

        return computations

    async def _read_durations(
        self,
        case_ids: Sequence[uuid.UUID],
        entities: Sequence[CaseDurationDefinitionDB],
    ) -> dict[uuid.UUID, list[CaseDurationRead]]:
        """Compute durations and apply the cases' stored records.

        Durations are computed from the definitions' computed anchors (see
        ``to_computed_definition``). Stored records keep duration IDs and
        order as they were before durations were computed on read, and
        records edited by hand stay visible until an event of a type the
        definition's anchors, as shown, use, as the stored-record reads
        showed them. Removed in the contract release.
        """
        computed = await self._compute_for_cases(
            case_ids, [to_computed_definition(entity) for entity in entities]
        )
        shown = {entity.id: to_definition_read(entity) for entity in entities}
        definition_ids = [entity.id for entity in entities]
        records = await self._stored_records(case_ids, definition_ids)
        edits = await self._latest_hand_edits(case_ids, definition_ids)
        # Only edited records need the time of the latest anchor event.
        anchor_events = await self._latest_anchor_events(
            {case_id for case_id, _ in edits},
            {
                event_type
                for _, definition_id in edits
                for event_type in _definition_event_types(shown[definition_id])
            },
        )
        position = {definition_id: i for i, definition_id in enumerate(definition_ids)}

        results: dict[uuid.UUID, list[CaseDurationRead]] = {}
        for case_id in case_ids:
            reads: list[tuple[datetime, int, CaseDurationRead]] = []
            for computation in computed[case_id]:
                key = (case_id, computation.duration_id)
                record = records.get(key)
                edited_at = edits.get(key)
                definition = shown[computation.duration_id]
                if edited_at is not None and self._edit_is_current(
                    edited_at, case_id, definition, anchor_events
                ):
                    # A record removed by hand stays removed until then.
                    if record is None:
                        continue
                    read = CaseDurationRead.model_validate(record)
                else:
                    read = _computed_read_model(
                        case_id,
                        computation,
                        record_id=record.id if record else None,
                    )
                reads.append(
                    (
                        record.created_at if record else _NO_RECORD,
                        position[computation.duration_id],
                        read,
                    )
                )
            reads.sort(key=lambda item: (item[0], item[1]))
            results[case_id] = [read for _, _, read in reads]
        return results

    def _edit_is_current(
        self,
        edited_at: datetime,
        case_id: uuid.UUID,
        definition: CaseDurationDefinitionRead,
        anchor_events: Mapping[tuple[uuid.UUID, CaseEventType], datetime],
    ) -> bool:
        """Whether no event the definition's anchors use came after the edit.

        A stored-record sync ran only after such an event, so until one comes
        the stored record shows the edit.
        """
        return all(
            at < edited_at
            for event_type in _definition_event_types(definition)
            if (at := anchor_events.get((case_id, event_type))) is not None
        )

    async def _stored_records(
        self, case_ids: Sequence[uuid.UUID], definition_ids: Sequence[uuid.UUID]
    ) -> dict[tuple[uuid.UUID, uuid.UUID], CaseDuration]:
        """The cases' stored duration records, by case and definition."""
        result = await self.session.scalars(
            select(CaseDuration).where(
                CaseDuration.workspace_id == self.workspace_id,
                CaseDuration.case_id.in_(case_ids),
                CaseDuration.definition_id.in_(definition_ids),
            )
        )
        return {(record.case_id, record.definition_id): record for record in result}

    async def _latest_hand_edits(
        self, case_ids: Sequence[uuid.UUID], definition_ids: Sequence[uuid.UUID]
    ) -> dict[tuple[uuid.UUID, uuid.UUID], datetime]:
        """When each case's stored record for a definition was last edited by hand.

        Hand edits are ``duration_changed`` events. A removal names the
        definition only in ``old``.
        """
        definition_id = func.coalesce(
            CaseEvent.data["new"]["definition_id"].astext,
            CaseEvent.data["old"]["definition_id"].astext,
        )
        rows = await self.session.execute(
            select(CaseEvent.case_id, definition_id, func.max(CaseEvent.created_at))
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id.in_(case_ids),
                CaseEvent.type == CaseEventType.DURATION_CHANGED,
                definition_id.in_([str(item) for item in definition_ids]),
            )
            .group_by(CaseEvent.case_id, definition_id)
        )
        return {
            (case_id, uuid.UUID(edited_definition_id)): edited_at
            for case_id, edited_definition_id, edited_at in rows.tuples()
        }

    async def _latest_anchor_events(
        self, case_ids: set[uuid.UUID], event_types: set[CaseEventType]
    ) -> dict[tuple[uuid.UUID, CaseEventType], datetime]:
        """Each case's latest event of each type."""
        if not case_ids or not event_types:
            return {}
        rows = await self.session.execute(
            select(CaseEvent.case_id, CaseEvent.type, func.max(CaseEvent.created_at))
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id.in_(case_ids),
                CaseEvent.type.in_(event_types),
            )
            .group_by(CaseEvent.case_id, CaseEvent.type)
        )
        return {(case_id, event_type): at for case_id, event_type, at in rows.tuples()}

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def compute_durations(
        self,
        cases: Sequence[Case],
        *,
        definition_ids: Sequence[uuid.UUID] | None = None,
    ) -> dict[uuid.UUID, list[CaseDurationComputation]]:
        """Compute durations for multiple cases efficiently.

        Fetches definitions once, then batches each unique anchor lookup across all
        cases so PostgreSQL handles event filtering and first/last selection.

        Args:
            cases: Sequence of Case objects (must belong to workspace).
            definition_ids: Compute only these definitions; None computes
                every definition. IDs that match no definition are ignored.

        Returns:
            Dict mapping case_id to list of computed durations.
        """
        if not cases:
            return {}

        definitions = await load_computed_definitions(
            self.session, self.workspace_id, definition_ids=definition_ids
        )
        if not definitions:
            return {case.id: [] for case in cases}

        case_ids = list(dict.fromkeys(case.id for case in cases))
        return await self._compute_for_cases(
            case_ids,
            definitions,
        )

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def compute_time_series(
        self, cases: Sequence[Case]
    ) -> list[CaseDurationMetric]:
        """Compute durations as metrics optimized for time-series platforms.

        Returns flat, OTEL-aligned Gauge metrics suitable for direct ingestion
        into Grafana, Elasticsearch, Splunk, and other observability platforms.

        Each metric contains:
        - timestamp: When the duration was measured (ended_at)
        - metric_name: "case_duration_seconds" (includes unit)
        - value: Duration in seconds
        - duration_type: The type of duration (e.g., "ttr", "tta")
        - Case dimensions: priority, severity, status (for groupby)
        - Case identifiers: case_id, case_short_id (for drill-down)

        Args:
            cases: Sequence of Case objects (must belong to workspace).

        Returns:
            Flat list of duration metrics, one per completed (case, duration) pair.
        """
        if not cases:
            return []

        durations_by_case = await self.compute_durations(cases)
        return self._format_time_series(cases, durations_by_case)

    def _format_time_series(
        self,
        cases: Sequence[Case],
        durations_by_case: dict[uuid.UUID, list[CaseDurationComputation]],
    ) -> list[CaseDurationMetric]:
        """Format computed durations as time-series metrics.

        Pure formatting function that converts internal models to OTEL-aligned
        metric format for time-series platforms.
        """
        metrics: list[CaseDurationMetric] = []

        for case in cases:
            durations = durations_by_case.get(case.id, [])
            for computation in durations:
                # Skip incomplete durations (no end time or duration)
                if computation.duration is None or computation.ended_at is None:
                    continue

                metrics.append(
                    CaseDurationMetric(
                        # Timestamp is when duration was measured (end point)
                        timestamp=computation.ended_at,
                        # Metric identity
                        metric_name="case_duration_seconds",
                        value=computation.duration.total_seconds(),
                        # Duration identification
                        duration_name=computation.name,
                        duration_slug=slugify(computation.name, separator="_"),
                        # Case dimensions (low cardinality)
                        case_priority=case.priority.value,
                        case_severity=case.severity.value,
                        case_status=case.status.value,
                        # Case identifiers (high cardinality, for drill-down)
                        case_id=str(case.id),
                        case_short_id=case.short_id,
                    )
                )
        return metrics

    async def _compute_for_cases(
        self,
        case_ids: Sequence[uuid.UUID],
        definitions: Sequence[CaseDurationDefinitionRead],
    ) -> dict[uuid.UUID, list[CaseDurationComputation]]:
        """Compute every definition for every case, in definition order.

        Definitions with legacy anchors that SQL can't match are computed by
        scanning each case's events in Python; the rest use SQL probes. Writes
        keep a legacy anchor from pairing with a change anchor, so a scanned
        definition has only event anchors.
        """
        scanned: list[CaseDurationDefinitionRead] = []
        probed: list[CaseDurationDefinitionRead] = []
        for definition in definitions:
            if requires_event_scan(definition):
                scanned.append(definition)
            else:
                probed.append(definition)
        results = await self._compute_probed_durations(case_ids, probed)
        if not scanned:
            return results
        scan_results = await compute_scanned_durations(
            self.session, self.workspace_id, case_ids, scanned
        )
        for case_id in case_ids:
            by_definition = {
                computation.duration_id: computation
                for computation in results[case_id] + scan_results[case_id]
            }
            results[case_id] = [by_definition[d.id] for d in definitions]
        return results

    async def _compute_probed_durations(
        self,
        case_ids: Sequence[uuid.UUID],
        definitions: Sequence[CaseDurationDefinitionRead],
    ) -> dict[uuid.UUID, list[CaseDurationComputation]]:
        """Compute durations in two statements: start anchors, then end anchors."""
        results_by_case: dict[uuid.UUID, list[CaseDurationComputation]] = {
            case_id: [] for case_id in case_ids
        }
        if not definitions:
            return results_by_case

        plan = plan_probes(definitions)
        no_bounds: list[datetime | None] = [None] * len(case_ids)
        async with transaction_settings(self.session, _PROBE_PLANNER_SETTINGS):
            starts = await self._find_matching_events_db(
                case_ids,
                [AnchorProbe(anchor, no_bounds) for anchor in plan.start_anchors],
            )
            ends = await self._find_matching_events_db(
                case_ids,
                [
                    AnchorProbe(
                        end.anchor,
                        [
                            match.at
                            if (match := starts[end.start_slot].get(case_id))
                            else None
                            for case_id in case_ids
                        ],
                    )
                    for end in plan.end_probes
                ],
            )

        for row in plan.rows:
            for case_id in case_ids:
                results_by_case[case_id].append(
                    CaseDurationComputation.from_matches(
                        row.definition,
                        starts[row.start_slot].get(case_id),
                        ends[row.end_slot].get(case_id),
                    )
                )
        return results_by_case

    async def _find_matching_events_db(
        self,
        case_ids: Sequence[uuid.UUID],
        probes: Sequence[AnchorProbe],
    ) -> list[dict[uuid.UUID, EventMatch]]:
        """Find each probe's matching event per case, in one statement.

        Each probe is a ``LATERAL`` subquery per case that keeps the first
        match in anchor order (``LIMIT 1``). An event anchor reads the case's
        events of the anchor's type from ``ix_case_event_anchor_lookup``. A
        single type is read in index order; ``status_changed`` covers three
        types, so its candidates are sorted. A change anchor reads the case's
        change lines for the field (see ``probe_sql.change_match``).

        Returns:
            One dict per probe, in probe order, from case ID to the matching
            event's ID and time. Cases with no match are absent.
        """
        results: list[dict[uuid.UUID, EventMatch]] = [{} for _ in probes]
        if not probes:
            return results

        parts: list[Select[Any]] = []
        for index, probe in enumerate(probes):
            anchor = probe.anchor
            bounds = (
                func.unnest(
                    bindparam(None, list(case_ids), type_=ARRAY(PG_UUID(as_uuid=True))),
                    bindparam(
                        None,
                        list(probe.bounds),
                        type_=ARRAY(DateTime(timezone=True)),
                    ),
                )
                .table_valued(
                    column("case_id", PG_UUID(as_uuid=True)),
                    column("earliest_after", DateTime(timezone=True)),
                )
                .render_derived(name=f"duration_bounds_{index}")
            )
            lower_bound = func.coalesce(bounds.c.earliest_after, _NO_LOWER_BOUND)
            match_query = (
                change_match(self.workspace_id, anchor, bounds.c.case_id, lower_bound)
                if isinstance(anchor, CaseDurationChangeAnchor)
                else event_match(
                    self.workspace_id, anchor, bounds.c.case_id, lower_bound
                )
            )
            match = match_query.lateral(f"duration_match_{index}")
            parts.append(
                select(
                    literal(index).label("probe"),
                    bounds.c.case_id,
                    match.c.event_id,
                    match.c.created_at,
                )
                .select_from(bounds)
                .join(match, true())
            )

        rows = await self.session.execute(union_all(*parts))
        for index, case_id, event_id, created_at in rows.tuples():
            results[index][case_id] = EventMatch(event_id, created_at)
        return results

    async def _resolve_case(self, case: Case | uuid.UUID) -> Case:
        if isinstance(case, Case):
            if case.workspace_id != self.workspace_id:
                raise TracecatNotFoundError(
                    "Case does not belong to the active workspace"
                )
            return case

        stmt = select(Case).where(
            Case.id == case,
            Case.workspace_id == self.workspace_id,
        )
        result = await self.session.execute(stmt)
        resolved = result.scalars().first()
        if resolved is None:
            raise TracecatNotFoundError(f"Case {case} not found in this workspace")
        return resolved
