"""Service layer for case duration metrics backed by case events."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from slugify import slugify
from sqlalchemy import (
    DateTime,
    bindparam,
    column,
    func,
    literal,
    literal_column,
    select,
    true,
    union_all,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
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
from tracecat.cases.durations.probe_sql import change_match, event_match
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
    write_anchor,
)
from tracecat.cases.durations.types import EventMatch
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import Case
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


def _computed_read_model(
    case_id: uuid.UUID, computation: CaseDurationComputation
) -> CaseDurationRead:
    """A computed duration in the read model, identified by its definition."""
    return CaseDurationRead(
        id=computation.duration_id,
        case_id=case_id,
        definition_id=computation.duration_id,
        start_event_id=computation.start_event_id,
        end_event_id=computation.end_event_id,
        started_at=computation.started_at,
        ended_at=computation.ended_at,
        duration=computation.duration,
    )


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

        self.session.add(entity)
        try:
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
            One duration per definition, in definition order. Each duration's
            ``id`` is its definition's ID.
        """

        case_obj = await self._resolve_case(case)
        return (await self.list_durations_for_cases([case_obj]))[case_obj.id]

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_durations_for_cases(
        self,
        cases: Sequence[Case],
        *,
        definition_ids: Sequence[uuid.UUID] | None = None,
    ) -> dict[uuid.UUID, list[CaseDurationRead]]:
        """List durations for many cases, computed from their events.

        Args:
            cases: Cases in the active workspace.
            definition_ids: Compute only these definitions; None computes
                every definition. IDs that match no definition are ignored.

        Returns:
            Each case's durations, as ``list_durations`` returns them.
        """

        computations_by_case = await self.compute_durations(
            cases, definition_ids=definition_ids
        )
        return {
            case_id: [
                _computed_read_model(case_id, computation)
                for computation in computations
            ]
            for case_id, computations in computations_by_case.items()
        }

    @require_scope("case:read")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_duration(
        self, case: Case | uuid.UUID, duration_id: uuid.UUID
    ) -> CaseDurationRead:
        """Compute one of a case's durations.

        Args:
            case: The case, or its ID.
            duration_id: The duration definition's ID.

        Raises:
            TracecatNotFoundError: The workspace has no such definition.
        """

        case_obj = await self._resolve_case(case)
        definition = to_computed_definition(
            await load_definition_entity(self.session, self.workspace_id, duration_id)
        )
        computations = await self._compute_for_cases([case_obj.id], [definition])
        return _computed_read_model(case_obj.id, computations[case_obj.id][0])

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
