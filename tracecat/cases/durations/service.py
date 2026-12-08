"""Service layer for case duration metrics backed by case events."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Literal, NamedTuple

from slugify import slugify
from sqlalchemy import (
    DateTime,
    bindparam,
    column,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy import case as sql_case
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement

from tracecat.auth.types import Role
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationComputation,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
    CaseDurationMetric,
    CaseDurationRead,
)
from tracecat.cases.enums import CaseEventType
from tracecat.concurrency import cooperative_every
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import Case, CaseEvent
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB
from tracecat.exceptions import (
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.managed_resources.guard import ensure_unmanaged, hold_for_customer_write
from tracecat.query.execution import transaction_settings
from tracecat.service import BaseWorkspaceService, requires_entitlement
from tracecat.tables.common import coerce_to_utc_datetime
from tracecat.tiers.enums import Entitlement
from tracecat.workspace_sync.enums import SyncResourceType

type _AnchorKey = tuple[Any, ...]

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


@dataclass(frozen=True, slots=True)
class _AnchorProbe:
    """One anchor to match on every case in a batch.

    ``bounds`` lines up with the batch's case IDs: each case's earliest
    allowed event time, or None where that case has no bound.
    """

    anchor: CaseDurationEventAnchor
    bounds: list[datetime | None]


@dataclass(frozen=True, slots=True)
class _EventMatch:
    """The event an anchor matched, and the time it counts from."""

    event_id: uuid.UUID
    at: datetime


@dataclass(frozen=True, slots=True)
class _EndProbe:
    """An end anchor and the start probe whose matches bound it."""

    anchor: CaseDurationEventAnchor
    start_slot: int


@dataclass(frozen=True, slots=True)
class _PlannedDefinition:
    """A definition and the positions of its start and end probes."""

    definition: CaseDurationDefinitionRead
    start_slot: int
    end_slot: int


@dataclass(frozen=True, slots=True)
class _ProbePlan:
    """The distinct probes a set of definitions needs, and who uses which."""

    start_anchors: list[CaseDurationEventAnchor]
    end_probes: list[_EndProbe]
    rows: list[_PlannedDefinition]


def _anchor_key(anchor: CaseDurationEventAnchor) -> _AnchorKey:
    """What makes two anchors match the same events, so they share a probe.

    Only probed anchors get a key: anchors with legacy filters or timestamp
    paths are scanned in Python instead.
    """
    return (
        anchor.event_type,
        anchor.selection,
        _freeze_filter_value(anchor.filters.model_dump(exclude_defaults=True)),
    )


def _freeze_filter_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list | tuple | set):
        return tuple(_freeze_filter_value(item) for item in value)
    if isinstance(value, dict):
        return tuple(
            sorted((key, _freeze_filter_value(item)) for key, item in value.items())
        )
    return value


def _plan_probes(definitions: Sequence[CaseDurationDefinitionRead]) -> _ProbePlan:
    """Share probes between definitions.

    Definitions with the same start anchor share a start probe. An end probe
    is shared only by definitions that also share the start anchor, because
    the start match bounds it.
    """
    start_slots: dict[_AnchorKey, int] = {}
    end_slots: dict[tuple[_AnchorKey, _AnchorKey], int] = {}
    start_anchors: list[CaseDurationEventAnchor] = []
    end_probes: list[_EndProbe] = []
    rows: list[_PlannedDefinition] = []
    for definition in definitions:
        start_key = _anchor_key(definition.start_anchor)
        if start_key not in start_slots:
            start_slots[start_key] = len(start_anchors)
            start_anchors.append(definition.start_anchor)
        start_slot = start_slots[start_key]
        end_key = (_anchor_key(definition.end_anchor), start_key)
        if end_key not in end_slots:
            end_slots[end_key] = len(end_probes)
            end_probes.append(_EndProbe(definition.end_anchor, start_slot))
        rows.append(_PlannedDefinition(definition, start_slot, end_slots[end_key]))
    return _ProbePlan(start_anchors=start_anchors, end_probes=end_probes, rows=rows)


def _computation(
    definition: CaseDurationDefinitionRead,
    start: _EventMatch | None,
    end: _EventMatch | None,
) -> CaseDurationComputation:
    """One definition's duration from its start and end matches.

    An end before the start is dropped, so the duration stays open.
    """
    started_at = start.at if start else None
    ended_at = end.at if end else None
    if started_at and ended_at and ended_at < started_at:
        end = None
        ended_at = None
    return CaseDurationComputation(
        duration_id=definition.id,
        name=definition.name,
        description=definition.description,
        start_event_id=start.event_id if start else None,
        end_event_id=end.event_id if end else None,
        started_at=started_at,
        ended_at=ended_at,
        duration=ended_at - started_at if started_at and ended_at else None,
    )


class _AnchorStorage(NamedTuple):
    event_type: CaseEventType
    timestamp_path: str
    field_filters: dict[str, Any]
    selection: CaseDurationAnchorSelection


class CaseDurationDefinitionService(BaseWorkspaceService):
    """Manage case duration definitions stored in the database."""

    service_name = "case_duration_definitions"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_definitions(self) -> list[CaseDurationDefinitionRead]:
        """Return all duration definitions configured for the workspace."""

        stmt = (
            select(CaseDurationDefinitionDB)
            .where(CaseDurationDefinitionDB.workspace_id == self.workspace_id)
            .order_by(
                CaseDurationDefinitionDB.created_at.asc(),
                CaseDurationDefinitionDB.id.asc(),
            )
        )
        result = await self.session.execute(stmt)
        return [self._to_read_model(row) for row in result.scalars().all()]

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def get_definition(
        self, duration_id: uuid.UUID
    ) -> CaseDurationDefinitionRead:
        """Retrieve a single case duration definition."""

        entity = await self._get_definition_entity(duration_id)
        return self._to_read_model(entity)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def create_definition(
        self, params: CaseDurationDefinitionCreate
    ) -> CaseDurationDefinitionRead:
        """Create a new case duration definition."""
        await hold_for_customer_write(self.session, self.workspace_id)

        await self._ensure_unique_name(params.name)

        entity = CaseDurationDefinitionDB(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            **self._anchor_attributes(params.start_anchor, "start"),
            **self._anchor_attributes(params.end_anchor, "end"),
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
        return self._to_read_model(entity)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def update_definition(
        self, duration_id: uuid.UUID, params: CaseDurationDefinitionUpdate
    ) -> CaseDurationDefinitionRead:
        """Update an existing case duration definition."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DURATION,
            local_id=duration_id,
        )

        entity = await self._get_definition_entity(duration_id)
        updates = params.model_dump(exclude_unset=True)
        if not updates:
            return self._to_read_model(entity)

        set_fields = params.model_fields_set

        if (new_name := updates.get("name")) is not None:
            await self._ensure_unique_name(new_name, exclude_id=entity.id)
            entity.name = new_name

        if "description" in updates:
            entity.description = updates["description"]

        if "start_anchor" in set_fields:
            start_anchor = params.start_anchor
            if start_anchor is None:
                raise TracecatValidationError(
                    "Start anchor cannot be null when updating a duration definition."
                )
            self._apply_anchor(entity, start_anchor, "start")

        if "end_anchor" in set_fields:
            end_anchor = params.end_anchor
            if end_anchor is None:
                raise TracecatValidationError(
                    "End anchor cannot be null when updating a duration definition."
                )
            self._apply_anchor(entity, end_anchor, "end")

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
        return self._to_read_model(entity)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def delete_definition(self, duration_id: uuid.UUID) -> None:
        """Delete a case duration definition."""
        await ensure_unmanaged(
            self.session,
            workspace_id=self.workspace_id,
            resource_type=SyncResourceType.CASE_DURATION,
            local_id=duration_id,
        )

        entity = await self._get_definition_entity(duration_id)
        await self.session.delete(entity)
        await self.session.commit()

    async def _get_definition_entity(
        self, duration_id: uuid.UUID
    ) -> CaseDurationDefinitionDB:
        stmt = select(CaseDurationDefinitionDB).where(
            CaseDurationDefinitionDB.id == duration_id,
            CaseDurationDefinitionDB.workspace_id == self.workspace_id,
        )
        result = await self.session.execute(stmt)
        entity = result.scalars().first()
        if entity is None:
            raise TracecatNotFoundError(
                f"Case duration definition {duration_id} not found in this workspace"
            )
        return entity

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

    def _to_read_model(
        self, entity: CaseDurationDefinitionDB
    ) -> CaseDurationDefinitionRead:
        return CaseDurationDefinitionRead(
            id=entity.id,
            name=entity.name,
            description=entity.description,
            start_anchor=self._anchor_from_entity(entity, "start"),
            end_anchor=self._anchor_from_entity(entity, "end"),
        )

    def _anchor_from_entity(
        self, entity: CaseDurationDefinitionDB, prefix: Literal["start", "end"]
    ) -> CaseDurationEventAnchor:
        storage = self._read_anchor_storage(entity, prefix)
        raw_filters = storage.field_filters
        event_type = storage.event_type
        selection = storage.selection
        timestamp_path = storage.timestamp_path
        filters, has_unsupported_filters = self._filters_from_storage(
            event_type, raw_filters
        )
        allow_empty_required_filters = False
        if has_unsupported_filters:
            anchor = CaseDurationEventAnchor.model_construct(
                event_type=event_type,
                filters=filters,
                selection=selection,
            )
        else:
            try:
                anchor = CaseDurationEventAnchor(
                    event_type=event_type,
                    filters=filters,
                    selection=selection,
                )
            except ValueError:
                if not raw_filters and filters.is_empty():
                    allow_empty_required_filters = True
                else:
                    has_unsupported_filters = True
                anchor = CaseDurationEventAnchor.model_construct(
                    event_type=event_type,
                    filters=filters,
                    selection=selection,
                )
        anchor._has_unsupported_filters = has_unsupported_filters
        anchor._allow_empty_required_filters = allow_empty_required_filters
        anchor._timestamp_path = timestamp_path
        anchor._legacy_field_filters = raw_filters
        return anchor

    def _anchor_attributes(
        self, anchor: CaseDurationEventAnchor, prefix: Literal["start", "end"]
    ) -> dict[str, Any]:
        filters = self._filters_to_storage(anchor.filters)
        return {
            f"{prefix}_event_type": anchor.event_type,
            f"{prefix}_timestamp_path": anchor._timestamp_path,
            f"{prefix}_field_filters": filters,
            f"{prefix}_selection": anchor.selection,
        }

    def _read_anchor_storage(
        self, entity: CaseDurationDefinitionDB, prefix: Literal["start", "end"]
    ) -> _AnchorStorage:
        if prefix == "start":
            event_type = entity.start_event_type
            timestamp_path = entity.start_timestamp_path
            field_filters = entity.start_field_filters
            selection = entity.start_selection
        else:
            event_type = entity.end_event_type
            timestamp_path = entity.end_timestamp_path
            field_filters = entity.end_field_filters
            selection = entity.end_selection
        return _AnchorStorage(
            event_type,
            timestamp_path or "created_at",
            dict(field_filters or {}),
            selection,
        )

    def _write_anchor_storage(
        self,
        entity: CaseDurationDefinitionDB,
        anchor: CaseDurationEventAnchor,
        prefix: Literal["start", "end"],
    ) -> None:
        filters = self._filters_to_storage(anchor.filters)
        if prefix == "start":
            entity.start_event_type = anchor.event_type
            entity.start_timestamp_path = anchor._timestamp_path
            entity.start_field_filters = filters
            entity.start_selection = anchor.selection
        else:
            entity.end_event_type = anchor.event_type
            entity.end_timestamp_path = anchor._timestamp_path
            entity.end_field_filters = filters
            entity.end_selection = anchor.selection

    def _apply_anchor(
        self,
        entity: CaseDurationDefinitionDB,
        anchor: CaseDurationEventAnchor,
        prefix: Literal["start", "end"],
    ) -> None:
        self._write_anchor_storage(entity, anchor, prefix)

    def _json_compatible(self, value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, dict):
            return {key: self._json_compatible(item) for key, item in value.items()}
        if isinstance(value, list | tuple | set):
            return [self._json_compatible(item) for item in value]
        return value

    def _filters_to_storage(self, filters: CaseDurationEventFilters) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if filters.new_values:
            payload["new_values"] = self._json_compatible(filters.new_values)
        if filters.tag_refs:
            payload["tag_refs"] = self._json_compatible(filters.tag_refs)
        if filters.field_ids:
            payload["field_ids"] = self._json_compatible(filters.field_ids)
        if filters.dropdown_definition_id is not None:
            payload["dropdown_definition_id"] = self._json_compatible(
                filters.dropdown_definition_id
            )
        if filters.dropdown_option_ids:
            payload["dropdown_option_ids"] = self._json_compatible(
                filters.dropdown_option_ids
            )
        return payload

    def _filters_from_storage(
        self, event_type: CaseEventType, raw_filters: dict[str, Any]
    ) -> tuple[CaseDurationEventFilters, bool]:
        if not raw_filters:
            return CaseDurationEventFilters(), False

        if self._storage_filters_are_typed(raw_filters):
            return CaseDurationEventFilters.model_validate(raw_filters), False

        filters = self._known_legacy_filters_to_typed(event_type, raw_filters)
        if filters is not None:
            return filters, False
        return CaseDurationEventFilters(), True

    def _storage_filters_are_typed(self, raw_filters: dict[str, Any]) -> bool:
        typed_keys = {
            "new_values",
            "tag_refs",
            "field_ids",
            "dropdown_definition_id",
            "dropdown_option_ids",
        }
        return all(key in typed_keys for key in raw_filters)

    def _known_legacy_filters_to_typed(
        self, event_type: CaseEventType, raw_filters: dict[str, Any]
    ) -> CaseDurationEventFilters | None:
        if event_type in {
            CaseEventType.PRIORITY_CHANGED,
            CaseEventType.SEVERITY_CHANGED,
            CaseEventType.STATUS_CHANGED,
        }:
            if set(raw_filters) == {"data.new"}:
                values = self._normalize_string_filter_values(raw_filters["data.new"])
                return CaseDurationEventFilters(new_values=values) if values else None
            return None

        if event_type in {CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED}:
            if set(raw_filters) == {"data.tag_ref"}:
                values = self._normalize_string_filter_values(
                    raw_filters["data.tag_ref"]
                )
                return CaseDurationEventFilters(tag_refs=values) if values else None
            return None

        if event_type is CaseEventType.FIELDS_CHANGED:
            if set(raw_filters) == {"data.changes.field"}:
                values = self._normalize_string_filter_values(
                    raw_filters["data.changes.field"]
                )
                return CaseDurationEventFilters(field_ids=values) if values else None
            return None

        if event_type is CaseEventType.DROPDOWN_VALUE_CHANGED:
            if set(raw_filters) == {"data.definition_id", "data.new_option_id"}:
                definition_id = raw_filters["data.definition_id"]
                if not isinstance(definition_id, str):
                    return None
                option_ids = self._normalize_string_filter_values(
                    raw_filters["data.new_option_id"]
                )
                if not option_ids:
                    return None
                return CaseDurationEventFilters(
                    dropdown_definition_id=definition_id,
                    dropdown_option_ids=option_ids,
                )
        return None

    def _normalize_string_filter_values(self, value: Any) -> list[str]:
        if isinstance(value, Enum):
            return [str(value.value)]
        if isinstance(value, str):
            return [value]
        if isinstance(value, list | tuple | set):
            return [
                str(item.value) if isinstance(item, Enum) else item
                for item in value
                if isinstance(item, str | Enum)
            ]
        return []


class CaseDurationService(BaseWorkspaceService):
    """Compute case durations from case events."""

    service_name = "case_durations"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.definitions = CaseDurationDefinitionService(
            session=self.session,
            role=self.role,
        )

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
        definition = await self.definitions.get_definition(duration_id)
        computations = await self._compute_for_cases([case_obj.id], [definition])
        return _computed_read_model(case_obj.id, computations[case_obj.id][0])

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

        definitions = await self.definitions.list_definitions()
        if definition_ids is not None:
            wanted = set(definition_ids)
            definitions = [d for d in definitions if d.id in wanted]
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
        scanning each case's events in Python; the rest use SQL probes.
        """
        scanned: list[CaseDurationDefinitionRead] = []
        probed: list[CaseDurationDefinitionRead] = []
        for definition in definitions:
            if self._definition_requires_event_scan(definition):
                scanned.append(definition)
            else:
                probed.append(definition)
        results = await self._compute_probed_durations(case_ids, probed)
        if not scanned:
            return results
        scan_results = await self._compute_scanned_durations(case_ids, scanned)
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
        if not case_ids or not definitions:
            return results_by_case

        plan = _plan_probes(definitions)
        no_bounds: list[datetime | None] = [None] * len(case_ids)
        async with transaction_settings(self.session, _PROBE_PLANNER_SETTINGS):
            starts = await self._find_matching_events_db(
                case_ids,
                [_AnchorProbe(anchor, no_bounds) for anchor in plan.start_anchors],
            )
            ends = await self._find_matching_events_db(
                case_ids,
                [
                    _AnchorProbe(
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
                    _computation(
                        row.definition,
                        starts[row.start_slot].get(case_id),
                        ends[row.end_slot].get(case_id),
                    )
                )
        return results_by_case

    def _definition_requires_event_scan(
        self, definition: CaseDurationDefinitionRead
    ) -> bool:
        return self._anchor_requires_event_scan(
            definition.start_anchor
        ) or self._anchor_requires_event_scan(definition.end_anchor)

    def _anchor_requires_event_scan(self, anchor: CaseDurationEventAnchor) -> bool:
        return anchor._timestamp_path != "created_at" or anchor._has_unsupported_filters

    async def _compute_scanned_durations(
        self,
        case_ids: Sequence[uuid.UUID],
        definitions: Sequence[CaseDurationDefinitionRead],
    ) -> dict[uuid.UUID, list[CaseDurationComputation]]:
        if not case_ids:
            return {}
        events_by_case = await self._list_case_events_for_cases(case_ids)
        results_by_case: dict[uuid.UUID, list[CaseDurationComputation]] = {}
        async for case_id in cooperative_every(case_ids, every=8):
            results_by_case[case_id] = await self._compute_durations_from_events(
                events_by_case.get(case_id, []),
                definitions,
            )
        return results_by_case

    async def _list_case_events_for_cases(
        self, case_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[CaseEvent]]:
        stmt = (
            select(CaseEvent)
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id.in_(case_ids),
            )
            .order_by(
                CaseEvent.case_id.asc(),
                CaseEvent.created_at.asc(),
                CaseEvent.surrogate_id.asc(),
            )
        )
        result = await self.session.execute(stmt)
        events_by_case: dict[uuid.UUID, list[CaseEvent]] = {
            case_id: [] for case_id in case_ids
        }
        for event in result.scalars().all():
            events_by_case[event.case_id].append(event)
        return events_by_case

    async def _compute_durations_from_events(
        self,
        events: Sequence[CaseEvent],
        definitions: Sequence[CaseDurationDefinitionRead],
    ) -> list[CaseDurationComputation]:
        results: list[CaseDurationComputation] = []
        async for definition in cooperative_every(definitions, every=32):
            start_match = await self._find_matching_event(
                events,
                definition.start_anchor,
            )
            end_match = await self._find_matching_event(
                events,
                definition.end_anchor,
                earliest_after=start_match.at if start_match else None,
            )

            results.append(_computation(definition, start_match, end_match))

        return results

    async def _find_matching_event(
        self,
        events: Sequence[CaseEvent],
        anchor: CaseDurationEventAnchor,
        *,
        earliest_after: datetime | None = None,
    ) -> _EventMatch | None:
        best_match: _EventMatch | None = None
        created_at_ordered = anchor._timestamp_path == "created_at"
        reverse_scan = (
            created_at_ordered and anchor.selection is CaseDurationAnchorSelection.LAST
        )
        event_iter = reversed(events) if reverse_scan else events

        async for event in cooperative_every(event_iter, every=128):
            if reverse_scan and earliest_after and event.created_at < earliest_after:
                break
            if anchor.event_type is CaseEventType.STATUS_CHANGED:
                if event.type not in (
                    CaseEventType.STATUS_CHANGED,
                    CaseEventType.CASE_CLOSED,
                    CaseEventType.CASE_REOPENED,
                ):
                    continue
            elif event.type != anchor.event_type:
                continue
            if not self._matches_anchor_filters(event, anchor):
                continue
            timestamp = self._extract_timestamp(event, anchor)
            if timestamp is None:
                continue
            if earliest_after and timestamp < earliest_after:
                continue
            if created_at_ordered:
                return _EventMatch(event.id, timestamp)

            if (
                best_match is None
                or (
                    anchor.selection is CaseDurationAnchorSelection.FIRST
                    and timestamp < best_match.at
                )
                or (
                    anchor.selection is CaseDurationAnchorSelection.LAST
                    and timestamp >= best_match.at
                )
            ):
                best_match = _EventMatch(event.id, timestamp)

        return best_match

    def _matches_anchor_filters(
        self, event: CaseEvent, anchor: CaseDurationEventAnchor
    ) -> bool:
        field_filters = (
            anchor._legacy_field_filters
            if anchor._has_unsupported_filters
            else self._anchor_filters_to_field_filters(anchor)
        )
        return self._matches_filters(event, field_filters)

    def _anchor_filters_to_field_filters(
        self, anchor: CaseDurationEventAnchor
    ) -> dict[str, Any]:
        filters = anchor.filters
        field_filters: dict[str, Any] = {}
        if filters.new_values:
            field_filters["data.new"] = filters.new_values
        if filters.tag_refs:
            field_filters["data.tag_ref"] = filters.tag_refs
        if filters.field_ids:
            field_filters["data.changes.field"] = filters.field_ids
        if filters.dropdown_definition_id is not None:
            field_filters["data.definition_id"] = filters.dropdown_definition_id
        if filters.dropdown_option_ids:
            field_filters["data.new_option_id"] = filters.dropdown_option_ids
        return field_filters

    def _matches_filters(self, event: CaseEvent, filters: dict[str, Any]) -> bool:
        for path, expected in filters.items():
            actual = self._resolve_field(event, path)
            actual_normalized = self._normalize_filter_value(actual)
            expected_normalized = self._normalize_filter_value(expected)
            if isinstance(expected_normalized, list):
                if actual_normalized is None:
                    return False
                if isinstance(actual_normalized, list):
                    if not any(
                        item in expected_normalized for item in actual_normalized
                    ):
                        return False
                elif actual_normalized not in expected_normalized:
                    return False
            elif isinstance(actual_normalized, list):
                if expected_normalized not in actual_normalized:
                    return False
            elif actual_normalized != expected_normalized:
                return False
        return True

    def _normalize_filter_value(self, value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, list | tuple | set):
            return [self._normalize_filter_value(item) for item in value]
        return value

    def _extract_timestamp(
        self, event: CaseEvent, anchor: CaseDurationEventAnchor
    ) -> datetime | None:
        value = self._resolve_field(event, anchor._timestamp_path)
        try:
            return coerce_to_utc_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None

    def _resolve_field(self, event: CaseEvent, path: str) -> Any:
        value: Any = event
        for part in path.split("."):
            if isinstance(value, list):
                collected = []
                for item in value:
                    if isinstance(item, dict):
                        resolved = item.get(part)
                    else:
                        resolved = getattr(item, part, None)
                    if resolved is not None:
                        collected.append(resolved)
                if not collected:
                    return None
                value = collected
            elif isinstance(value, dict):
                value = value.get(part)
            else:
                value = getattr(value, part, None)
            if value is None:
                return None
        return value

    async def _find_matching_events_db(
        self,
        case_ids: Sequence[uuid.UUID],
        probes: Sequence[_AnchorProbe],
    ) -> list[dict[uuid.UUID, _EventMatch]]:
        """Find each probe's matching event per case, in one statement.

        Each probe is a ``LATERAL`` subquery per case that reads the case's
        events of the anchor's type from ``ix_case_event_anchor_lookup`` and
        keeps the first match in anchor order (``LIMIT 1``). A single type is
        read in index order; ``status_changed`` covers three types, so its
        candidates are sorted.

        Returns:
            One dict per probe, in probe order, from case ID to the matching
            event's ID and time. Cases with no match are absent.
        """
        results: list[dict[uuid.UUID, _EventMatch]] = [{} for _ in probes]
        if not case_ids or not probes:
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
            match = (
                select(
                    CaseEvent.id.label("event_id"),
                    CaseEvent.created_at.label("created_at"),
                )
                .where(
                    CaseEvent.workspace_id == self.workspace_id,
                    CaseEvent.case_id == bounds.c.case_id,
                    self._sql_event_type_condition(anchor),
                    CaseEvent.created_at
                    >= func.coalesce(bounds.c.earliest_after, _NO_LOWER_BOUND),
                    *self._build_sql_filter_conditions(anchor),
                )
                .order_by(*self._sql_anchor_order_by(anchor))
                .limit(1)
                .lateral(f"duration_match_{index}")
            )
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
            results[index][case_id] = _EventMatch(event_id, created_at)
        return results

    def _sql_event_type_condition(
        self, anchor: CaseDurationEventAnchor
    ) -> ColumnElement[bool]:
        if anchor.event_type is CaseEventType.STATUS_CHANGED:
            return CaseEvent.type.in_(
                (
                    CaseEventType.STATUS_CHANGED,
                    CaseEventType.CASE_CLOSED,
                    CaseEventType.CASE_REOPENED,
                )
            )
        return CaseEvent.type == anchor.event_type

    def _sql_anchor_order_by(
        self, anchor: CaseDurationEventAnchor
    ) -> tuple[ColumnElement[Any], ColumnElement[Any]]:
        return (
            (CaseEvent.created_at.desc(), CaseEvent.surrogate_id.desc())
            if anchor.selection is CaseDurationAnchorSelection.LAST
            else (CaseEvent.created_at.asc(), CaseEvent.surrogate_id.asc())
        )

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

    def _build_sql_filter_conditions(
        self, anchor: CaseDurationEventAnchor
    ) -> list[ColumnElement[bool]]:
        filters = anchor.filters
        conditions: list[ColumnElement[bool]] = []
        if anchor._has_unsupported_filters:
            conditions.append(false())
            return conditions
        if filters.new_values:
            conditions.append(
                self._build_jsonb_list_filter(CaseEvent.data["new"], filters.new_values)
            )
        if filters.tag_refs:
            conditions.append(
                self._build_jsonb_list_filter(
                    CaseEvent.data["tag_ref"], filters.tag_refs
                )
            )
        if filters.field_ids:
            conditions.append(self._build_jsonb_change_field_filter(filters.field_ids))
        if filters.dropdown_definition_id is not None:
            conditions.append(
                CaseEvent.data["definition_id"]
                == self._jsonb_bindparam(filters.dropdown_definition_id)
            )
        if filters.dropdown_option_ids:
            conditions.append(
                self._build_jsonb_list_filter(
                    CaseEvent.data["new_option_id"], filters.dropdown_option_ids
                )
            )
        return conditions

    def _build_jsonb_list_filter(
        self, value_expr: ColumnElement[Any], expected: list[Any]
    ) -> ColumnElement[bool]:
        if not expected:
            return false()

        scalar_expected = [
            self._jsonb_bindparam(item) for item in expected if item is not None
        ]
        scalar_matches = value_expr.in_(scalar_expected) if scalar_expected else false()

        array_value = sql_case(
            (func.jsonb_typeof(value_expr) == "array", value_expr),
            else_=literal([], type_=JSONB),
        )
        elem = (
            func.jsonb_array_elements(array_value)
            .table_valued(column("value", JSONB))
            .alias("filter_elem")
        )
        array_matches = (
            select(literal(True))
            .select_from(elem)
            .where(elem.c.value.in_([self._jsonb_bindparam(item) for item in expected]))
            .correlate(CaseEvent)
            .exists()
        )
        return or_(scalar_matches, array_matches)

    def _build_jsonb_change_field_filter(
        self, field_ids: list[str]
    ) -> ColumnElement[bool]:
        if not field_ids:
            return false()

        changes_value = sql_case(
            (
                func.jsonb_typeof(CaseEvent.data["changes"]) == "array",
                CaseEvent.data["changes"],
            ),
            else_=literal([], type_=JSONB),
        )
        elem = (
            func.jsonb_array_elements(changes_value)
            .table_valued(column("value", JSONB))
            .alias("change_elem")
        )
        return (
            select(literal(True))
            .select_from(elem)
            .where(
                elem.c.value["field"].in_(
                    [self._jsonb_bindparam(field_id) for field_id in field_ids]
                )
            )
            .correlate(CaseEvent)
            .exists()
        )

    def _jsonb_bindparam(self, value: Any) -> ColumnElement[Any]:
        return bindparam(None, value, type_=JSONB)
