"""Service layer for case duration metrics backed by case events."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Literal, NamedTuple

from slugify import slugify
from sqlalchemy import (
    DateTime,
    bindparam,
    column,
    delete,
    exists,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
    tuple_,
    union_all,
)
from sqlalchemy import case as sql_case
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement

from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationChangeVia,
    CaseDurationComputation,
    CaseDurationDefinitionCreate,
    CaseDurationDefinitionRead,
    CaseDurationDefinitionUpdate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
    CaseDurationMetric,
    CaseDurationRead,
    ChangeValue,
    change_anchor_from_storage,
    change_anchor_to_storage,
)
from tracecat.cases.durations.sync_queue import (
    CaseDurationSyncReason,
    enqueue_case_duration_sync_after_commit,
    sync_workspace_case_durations_inline,
)
from tracecat.cases.durations.types import (
    AnchorKey,
    AnchorProbe,
    EndProbe,
    EventMatch,
    PlannedDefinition,
    ProbePlan,
)
from tracecat.cases.enums import CaseEventType
from tracecat.concurrency import cooperative_every
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    Case,
    CaseDuration,
    CaseEvent,
    CaseEventChange,
    ChangeSet,
)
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


def _anchor_event_types(
    anchor: CaseDurationEventAnchor,
) -> tuple[CaseEventType, ...]:
    """The event types an anchor matches: a status change also matches the
    close and reopen events, which are status changes too."""
    if anchor.event_type is CaseEventType.STATUS_CHANGED:
        return (
            CaseEventType.STATUS_CHANGED,
            CaseEventType.CASE_CLOSED,
            CaseEventType.CASE_REOPENED,
        )
    return (anchor.event_type,)


# A change anchor matches a change line on an event of any type. Hand edits
# of stored records (``duration_changed``) are not anchor events.
_CHANGE_ANCHOR_EVENT_TYPES = frozenset(CaseEventType) - {CaseEventType.DURATION_CHANGED}


def _definition_event_types(
    definition: CaseDurationDefinitionRead,
) -> set[CaseEventType]:
    """The event types either of a definition's anchors matches."""
    event_types: set[CaseEventType] = set()
    for anchor in (definition.start_anchor, definition.end_anchor):
        if isinstance(anchor, CaseDurationChangeAnchor):
            event_types.update(_CHANGE_ANCHOR_EVENT_TYPES)
        else:
            event_types.update(_anchor_event_types(anchor))
    return event_types


def _anchor_requires_event_scan(anchor: CaseDurationAnchor) -> bool:
    """Whether SQL can't match this anchor, so its events are scanned in Python.

    Only legacy event anchors (a timestamp path or filters the typed filters
    can't express) need a scan; change anchors never do.
    """
    if isinstance(anchor, CaseDurationChangeAnchor):
        return False
    return anchor._timestamp_path != "created_at" or anchor._has_unsupported_filters


def _definition_has_change_anchor(definition: CaseDurationDefinitionRead) -> bool:
    return isinstance(definition.start_anchor, CaseDurationChangeAnchor) or isinstance(
        definition.end_anchor, CaseDurationChangeAnchor
    )


def _definition_requires_event_scan(definition: CaseDurationDefinitionRead) -> bool:
    return _anchor_requires_event_scan(
        definition.start_anchor
    ) or _anchor_requires_event_scan(definition.end_anchor)


def _sql_field_key_condition(
    field_key: InstrumentedAttribute[str], field: str
) -> ColumnElement[bool]:
    """Match a change anchor's field to line keys, expanding wildcards.

    ``task:*:status`` matches ``task:<id>:status`` for every task, and
    ``attachment:*`` matches every ``attachment:<id>`` key.
    """
    if field.startswith("task:*:"):
        attribute = field.removeprefix("task:*:").replace("_", r"\_")
        return field_key.like(f"task:%:{attribute}", escape="\\")
    if field.endswith(":*"):
        return field_key.startswith(field.removesuffix("*"), autoescape=True)
    return field_key == field


def _sql_value_in(
    value: ColumnElement[Any] | InstrumentedAttribute[Any],
    expected: Sequence[ChangeValue],
) -> ColumnElement[bool]:
    """Whether a JSONB value is one of ``expected``; None matches SQL NULL."""
    conditions: list[ColumnElement[bool]] = []
    if scalars := [item for item in expected if item is not None]:
        conditions.append(
            value.in_([bindparam(None, item, type_=JSONB) for item in scalars])
        )
    if any(item is None for item in expected):
        conditions.append(value.is_(None))
    return or_(*conditions)


def _ensure_anchors_compatible(
    start: CaseDurationAnchor, end: CaseDurationAnchor
) -> None:
    """Reject a change anchor paired with a legacy event anchor.

    Legacy anchors (see ``_anchor_requires_event_scan``) are matched by a
    Python scan of case events, which can't evaluate a change anchor.

    Raises:
        TracecatValidationError: If one anchor is a change anchor and the
            other a legacy event anchor.
    """
    kinds = {isinstance(anchor, CaseDurationChangeAnchor) for anchor in (start, end)}
    if kinds == {True, False} and any(
        _anchor_requires_event_scan(anchor) for anchor in (start, end)
    ):
        raise TracecatValidationError(
            "A change anchor can't be paired with a legacy event anchor. "
            "Redefine both anchors."
        )


def _anchor_key(anchor: CaseDurationAnchor) -> AnchorKey:
    """What makes two anchors match the same events, so they share a probe.

    Only probed anchors get a key: anchors with legacy filters or timestamp
    paths are scanned in Python instead.
    """
    if isinstance(anchor, CaseDurationChangeAnchor):
        return ("change", anchor.model_dump_json())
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


def _plan_probes(definitions: Sequence[CaseDurationDefinitionRead]) -> ProbePlan:
    """Share probes between definitions.

    Definitions with the same start anchor share a start probe. An end probe
    is shared only by definitions that also share the start anchor, because
    the start match bounds it.

    Raises:
        ValueError: If a definition needs a Python scan. Its anchors' keys
            leave out what makes them unprobeable, so they could wrongly share
            a probe with a probeable anchor.
    """
    if scanned := [d.id for d in definitions if _definition_requires_event_scan(d)]:
        raise ValueError(f"Definitions {scanned} need a Python scan, not a probe")
    start_slots: dict[AnchorKey, int] = {}
    end_slots: dict[tuple[AnchorKey, AnchorKey], int] = {}
    start_anchors: list[CaseDurationAnchor] = []
    end_probes: list[EndProbe] = []
    rows: list[PlannedDefinition] = []
    for definition in definitions:
        start_key = _anchor_key(definition.start_anchor)
        if start_key not in start_slots:
            start_slots[start_key] = len(start_anchors)
            start_anchors.append(definition.start_anchor)
        start_slot = start_slots[start_key]
        end_key = (_anchor_key(definition.end_anchor), start_key)
        if end_key not in end_slots:
            end_slots[end_key] = len(end_probes)
            end_probes.append(EndProbe(definition.end_anchor, start_slot))
        rows.append(PlannedDefinition(definition, start_slot, end_slots[end_key]))
    return ProbePlan(start_anchors=start_anchors, end_probes=end_probes, rows=rows)


def _computation(
    definition: CaseDurationDefinitionRead,
    start: EventMatch | None,
    end: EventMatch | None,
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
    event_type: CaseEventType | None
    timestamp_path: str
    field_filters: dict[str, Any]
    selection: CaseDurationAnchorSelection
    document: dict[str, Any] | None


class CaseDurationDefinitionService(BaseWorkspaceService):
    """Manage case duration definitions stored in the database."""

    service_name = "case_duration_definitions"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)

    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def list_definitions(
        self, *, definition_ids: Sequence[uuid.UUID] | None = None
    ) -> list[CaseDurationDefinitionRead]:
        """Return the workspace's duration definitions, oldest first.

        Args:
            definition_ids: Return only these definitions; None returns all.
                IDs that match no definition are ignored.
        """

        stmt = select(CaseDurationDefinitionDB).where(
            CaseDurationDefinitionDB.workspace_id == self.workspace_id
        )
        if definition_ids is not None:
            stmt = stmt.where(CaseDurationDefinitionDB.id.in_(definition_ids))
        stmt = stmt.order_by(
            CaseDurationDefinitionDB.created_at.asc(),
            CaseDurationDefinitionDB.id.asc(),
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

    @require_scope("case:create")
    @requires_entitlement(Entitlement.CASE_ADDONS)
    async def create_definition(
        self, params: CaseDurationDefinitionCreate
    ) -> CaseDurationDefinitionRead:
        """Create a new case duration definition."""
        await hold_for_customer_write(self.session, self.workspace_id)

        await self._ensure_unique_name(params.name)
        _ensure_anchors_compatible(params.start_anchor, params.end_anchor)

        entity = CaseDurationDefinitionDB(
            workspace_id=self.workspace_id,
            name=params.name,
            description=params.description,
            **self._anchor_attributes(params.start_anchor, "start"),
            **self._anchor_attributes(params.end_anchor, "end"),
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
        return self._to_read_model(entity)

    @require_scope("case:update")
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
        anchor_state_before = self._anchor_storage_state(entity)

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

        if {"start_anchor", "end_anchor"} & set_fields:
            current = self._to_read_model(entity)
            _ensure_anchors_compatible(current.start_anchor, current.end_anchor)

        self.session.add(entity)
        try:
            if self._anchor_storage_state(entity) != anchor_state_before:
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
        start_anchor: CaseDurationAnchor = (
            change_anchor_from_storage(entity.start_anchor)
            if entity.start_anchor is not None
            else self._anchor_from_entity(entity, "start")
        )
        end_anchor: CaseDurationAnchor = (
            change_anchor_from_storage(entity.end_anchor)
            if entity.end_anchor is not None
            else self._anchor_from_entity(entity, "end")
        )
        return CaseDurationDefinitionRead(
            id=entity.id,
            name=entity.name,
            description=entity.description,
            start_anchor=start_anchor,
            end_anchor=end_anchor,
        )

    def _anchor_from_entity(
        self, entity: CaseDurationDefinitionDB, prefix: Literal["start", "end"]
    ) -> CaseDurationEventAnchor:
        storage = self._read_anchor_storage(entity, prefix)
        raw_filters = storage.field_filters
        event_type = storage.event_type
        if event_type is None:
            raise ValueError(
                f"Duration definition {entity.id} has no {prefix} event type "
                "and no change anchor"
            )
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
        self, anchor: CaseDurationAnchor, prefix: Literal["start", "end"]
    ) -> dict[str, Any]:
        """Column values for one side's anchor.

        A change anchor is stored as a document in ``<side>_anchor`` with no
        event type; an event anchor in the event columns with no document.
        """
        storage = self._anchor_storage(anchor)
        return {
            f"{prefix}_event_type": storage.event_type,
            f"{prefix}_timestamp_path": storage.timestamp_path,
            f"{prefix}_field_filters": storage.field_filters,
            f"{prefix}_selection": storage.selection,
            f"{prefix}_anchor": storage.document,
        }

    def _anchor_storage(self, anchor: CaseDurationAnchor) -> _AnchorStorage:
        if isinstance(anchor, CaseDurationChangeAnchor):
            return _AnchorStorage(
                event_type=None,
                timestamp_path="created_at",
                field_filters={},
                selection=anchor.selection,
                document=change_anchor_to_storage(anchor),
            )
        return _AnchorStorage(
            event_type=anchor.event_type,
            timestamp_path=anchor._timestamp_path,
            field_filters=self._filters_to_storage(anchor.filters),
            selection=anchor.selection,
            document=None,
        )

    def _anchor_storage_state(
        self, entity: CaseDurationDefinitionDB
    ) -> tuple[_AnchorStorage, _AnchorStorage]:
        """Both sides' stored anchors, change-anchor documents included, to
        tell whether an update changed what the definition measures."""
        return (
            self._read_anchor_storage(entity, "start"),
            self._read_anchor_storage(entity, "end"),
        )

    def _read_anchor_storage(
        self, entity: CaseDurationDefinitionDB, prefix: Literal["start", "end"]
    ) -> _AnchorStorage:
        if prefix == "start":
            event_type = entity.start_event_type
            timestamp_path = entity.start_timestamp_path
            field_filters = entity.start_field_filters
            selection = entity.start_selection
            document = entity.start_anchor
        else:
            event_type = entity.end_event_type
            timestamp_path = entity.end_timestamp_path
            field_filters = entity.end_field_filters
            selection = entity.end_selection
            document = entity.end_anchor
        return _AnchorStorage(
            event_type,
            timestamp_path or "created_at",
            dict(field_filters or {}),
            selection,
            document,
        )

    def _apply_anchor(
        self,
        entity: CaseDurationDefinitionDB,
        anchor: CaseDurationAnchor,
        prefix: Literal["start", "end"],
    ) -> None:
        storage = self._anchor_storage(anchor)
        if prefix == "start":
            entity.start_event_type = storage.event_type
            entity.start_timestamp_path = storage.timestamp_path
            entity.start_field_filters = storage.field_filters
            entity.start_selection = storage.selection
            entity.start_anchor = storage.document
        else:
            entity.end_event_type = storage.event_type
            entity.end_timestamp_path = storage.timestamp_path
            entity.end_field_filters = storage.field_filters
            entity.end_selection = storage.selection
            entity.end_anchor = storage.document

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
        # Share the entitlement cache, so a read checks the org's tier once,
        # not once per service.
        self.definitions._entitlement_cache = self._entitlement_cache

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
        definitions = await self.definitions.list_definitions(
            definition_ids=definition_ids
        )
        if not definitions:
            return {case_id: [] for case_id in case_ids}
        return await self._read_durations(case_ids, definitions)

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
        definition = await self.definitions.get_definition(
            record_definition_id or duration_id
        )
        reads = (await self._read_durations([case_obj.id], [definition]))[case_obj.id]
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
        definitions: Sequence[CaseDurationDefinitionRead],
    ) -> dict[uuid.UUID, list[CaseDurationRead]]:
        """Compute durations and apply the cases' stored records.

        Stored records keep duration IDs and order as they were before
        durations were computed on read, and records edited by hand stay
        visible until the definition's anchors see a newer event, as the
        stored-record reads showed them. Removed in the contract release.
        """
        computed = await self._compute_for_cases(case_ids, definitions)
        definition_ids = [definition.id for definition in definitions]
        records = await self._stored_records(case_ids, definition_ids)
        edits = await self._latest_hand_edits(case_ids, definition_ids)
        definitions_by_id = {definition.id: definition for definition in definitions}
        # Only edited records need the time of the latest anchor event.
        anchor_events = await self._latest_anchor_events(
            {case_id for case_id, _ in edits},
            {
                event_type
                for _, definition_id in edits
                for event_type in _definition_event_types(
                    definitions_by_id[definition_id]
                )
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
                definition = definitions_by_id[computation.duration_id]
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

        definitions = await self.definitions.list_definitions(
            definition_ids=definition_ids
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
        scanning each case's events in Python; the rest use SQL probes. A
        legacy anchor paired with a change anchor can't be computed either
        way (writes reject the pair), so it stays open.
        """
        scanned: list[CaseDurationDefinitionRead] = []
        probed: list[CaseDurationDefinitionRead] = []
        uncomputable: list[CaseDurationDefinitionRead] = []
        for definition in definitions:
            if not _definition_requires_event_scan(definition):
                probed.append(definition)
            elif _definition_has_change_anchor(definition):
                uncomputable.append(definition)
            else:
                scanned.append(definition)
        if uncomputable:
            self.logger.warning(
                "Duration definitions pair a change anchor with a legacy anchor",
                definition_ids=[str(d.id) for d in uncomputable],
            )
        results = await self._compute_probed_durations(case_ids, probed)
        if not scanned and not uncomputable:
            return results
        scan_results = await self._compute_scanned_durations(case_ids, scanned)
        for case_id in case_ids:
            by_definition = {
                computation.duration_id: computation
                for computation in results[case_id] + scan_results[case_id]
            }
            for definition in uncomputable:
                by_definition[definition.id] = _computation(definition, None, None)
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

        plan = _plan_probes(definitions)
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
                    _computation(
                        row.definition,
                        starts[row.start_slot].get(case_id),
                        ends[row.end_slot].get(case_id),
                    )
                )
        return results_by_case

    async def _compute_scanned_durations(
        self,
        case_ids: Sequence[uuid.UUID],
        definitions: Sequence[CaseDurationDefinitionRead],
    ) -> dict[uuid.UUID, list[CaseDurationComputation]]:
        if not definitions:
            return {case_id: [] for case_id in case_ids}
        event_types = {
            event_type
            for definition in definitions
            for anchor in (definition.start_anchor, definition.end_anchor)
            if isinstance(anchor, CaseDurationEventAnchor)
            for event_type in _anchor_event_types(anchor)
        }
        events_by_case = await self._list_case_events_for_cases(case_ids, event_types)
        results_by_case: dict[uuid.UUID, list[CaseDurationComputation]] = {}
        async for case_id in cooperative_every(case_ids, every=8):
            results_by_case[case_id] = await self._compute_durations_from_events(
                events_by_case.get(case_id, []),
                definitions,
            )
        return results_by_case

    async def _list_case_events_for_cases(
        self, case_ids: Sequence[uuid.UUID], event_types: set[CaseEventType]
    ) -> dict[uuid.UUID, list[CaseEvent]]:
        """The cases' events of the given types, oldest first."""
        stmt = (
            select(CaseEvent)
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id.in_(case_ids),
                CaseEvent.type.in_(event_types),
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
            start_anchor = definition.start_anchor
            end_anchor = definition.end_anchor
            if not isinstance(start_anchor, CaseDurationEventAnchor) or not isinstance(
                end_anchor, CaseDurationEventAnchor
            ):
                # Change anchors are probed in SQL, never scanned.
                results.append(_computation(definition, None, None))
                continue
            start_match = await self._find_matching_event(events, start_anchor)
            end_match = await self._find_matching_event(
                events,
                end_anchor,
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
    ) -> EventMatch | None:
        best_match: EventMatch | None = None
        created_at_ordered = anchor._timestamp_path == "created_at"
        reverse_scan = (
            created_at_ordered and anchor.selection is CaseDurationAnchorSelection.LAST
        )
        event_iter = reversed(events) if reverse_scan else events
        event_types = _anchor_event_types(anchor)

        async for event in cooperative_every(event_iter, every=128):
            if reverse_scan and earliest_after and event.created_at < earliest_after:
                break
            if event.type not in event_types:
                continue
            if not self._matches_anchor_filters(event, anchor):
                continue
            timestamp = self._extract_timestamp(event, anchor)
            if timestamp is None:
                continue
            if earliest_after and timestamp < earliest_after:
                continue
            if created_at_ordered:
                return EventMatch(event.id, timestamp)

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
                best_match = EventMatch(event.id, timestamp)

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
        probes: Sequence[AnchorProbe],
    ) -> list[dict[uuid.UUID, EventMatch]]:
        """Find each probe's matching event per case, in one statement.

        Each probe is a ``LATERAL`` subquery per case that keeps the first
        match in anchor order (``LIMIT 1``). An event anchor reads the case's
        events of the anchor's type from ``ix_case_event_anchor_lookup``. A
        single type is read in index order; ``status_changed`` covers three
        types, so its candidates are sorted. A change anchor reads the case's
        change lines for the field (see ``_change_match``).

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
                self._change_match(anchor, bounds.c.case_id, lower_bound)
                if isinstance(anchor, CaseDurationChangeAnchor)
                else self._event_match(anchor, bounds.c.case_id, lower_bound)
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

    def _event_match(
        self,
        anchor: CaseDurationEventAnchor,
        case_id: ColumnElement[uuid.UUID],
        lower_bound: ColumnElement[datetime],
    ) -> Select[Any]:
        """The case's first event matching an event anchor, in anchor order."""
        return (
            select(
                CaseEvent.id.label("event_id"),
                CaseEvent.created_at.label("created_at"),
            )
            .where(
                CaseEvent.workspace_id == self.workspace_id,
                CaseEvent.case_id == case_id,
                self._sql_event_type_condition(anchor),
                CaseEvent.created_at >= lower_bound,
                *self._build_sql_filter_conditions(anchor),
            )
            .order_by(*self._sql_anchor_order_by(anchor))
            .limit(1)
        )

    def _change_match(
        self,
        anchor: CaseDurationChangeAnchor,
        case_id: ColumnElement[uuid.UUID],
        lower_bound: ColumnElement[datetime],
    ) -> Select[Any]:
        """The case's first change line matching a change anchor, in anchor order.

        Lines are read from ``ix_case_event_change_case_field_created`` and
        ordered by ``created_at`` then ``id``. The previous value is the new
        value of the field's line just before, not the line's stored old
        value, which a concurrent writer can leave stale. A field's first line
        has no line before it, so its own old value is used.

        The match reports its event and the event's time, so a change anchor
        and an event anchor on the same event agree.
        """
        line = CaseEventChange
        conditions: list[ColumnElement[bool]] = [
            line.workspace_id == self.workspace_id,
            line.case_id == case_id,
            _sql_field_key_condition(line.field_key, anchor.field),
            line.created_at >= lower_bound,
        ]
        if anchor.to_values is not None:
            conditions.append(_sql_value_in(line.new_value, anchor.to_values))
        if anchor.from_values is not None:
            previous = aliased(CaseEventChange, name="previous_line")
            earlier_lines = (
                select(previous.new_value)
                .where(
                    previous.workspace_id == self.workspace_id,
                    previous.case_id == line.case_id,
                    previous.field_key == line.field_key,
                    tuple_(previous.created_at, previous.id)
                    < tuple_(line.created_at, line.id),
                )
                .correlate(line)
            )
            previous_value = (
                earlier_lines.order_by(previous.created_at.desc(), previous.id.desc())
                .limit(1)
                .scalar_subquery()
            )
            # A field's first line has no line before it: case creation writes
            # none for status, nor for unset fields. Its own old value is then
            # the only record of what the field held.
            from_value = sql_case(
                (earlier_lines.exists(), previous_value),
                else_=line.old_value,
            )
            conditions.append(_sql_value_in(from_value, anchor.from_values))
        if anchor.actor is not None:
            conditions.extend(self._actor_conditions(anchor, line))
        order_by = (
            (line.created_at.desc(), line.id.desc())
            if anchor.selection is CaseDurationAnchorSelection.LAST
            else (line.created_at.asc(), line.id.asc())
        )
        return (
            select(
                line.event_id.label("event_id"),
                CaseEvent.created_at.label("created_at"),
            )
            .join(CaseEvent, CaseEvent.id == line.event_id)
            .where(*conditions, CaseEvent.workspace_id == self.workspace_id)
            .order_by(*order_by)
            .limit(1)
        )

    def _actor_conditions(
        self, anchor: CaseDurationChangeAnchor, line: type[CaseEventChange]
    ) -> list[ColumnElement[bool]]:
        """Conditions on the line's change set for an anchor's actor filter."""
        actor = anchor.actor
        if actor is None:
            return []
        conditions: list[ColumnElement[bool]] = []
        if actor.overrides_only:
            conditions.append(line.is_override.is_(True))
        change_set_conditions: list[ColumnElement[bool]] = []
        if actor.types:
            change_set_conditions.append(
                ChangeSet.actor_type.in_([t.value for t in actor.types])
            )
        if actor.via:
            via_conditions: list[ColumnElement[bool]] = []
            named = [
                v.value for v in actor.via if v is not CaseDurationChangeVia.DIRECT
            ]
            if named:
                via_conditions.append(ChangeSet.via.in_(named))
            if CaseDurationChangeVia.DIRECT in actor.via:
                via_conditions.append(ChangeSet.via.is_(None))
            change_set_conditions.append(or_(*via_conditions))
        if change_set_conditions:
            conditions.append(
                exists().where(
                    ChangeSet.id == line.change_set_id,
                    ChangeSet.workspace_id == self.workspace_id,
                    *change_set_conditions,
                )
            )
        return conditions

    def _sql_event_type_condition(
        self, anchor: CaseDurationEventAnchor
    ) -> ColumnElement[bool]:
        event_types = _anchor_event_types(anchor)
        if len(event_types) == 1:
            return CaseEvent.type == event_types[0]
        return CaseEvent.type.in_(event_types)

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
