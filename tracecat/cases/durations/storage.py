"""How duration definition anchors are stored in their table's columns.

Each side (start and end) of a ``case_duration_definition`` row holds either
an event anchor, in the ``<side>_event_type``, ``_timestamp_path``,
``_field_filters`` and ``_selection`` columns, or a change anchor, as a
versioned document in ``<side>_anchor`` with no event type. A check
constraint keeps exactly one of the two set.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
    change_anchor_from_storage,
    change_anchor_to_storage,
)
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB

type AnchorSide = Literal["start", "end"]


@dataclass(frozen=True, slots=True)
class _AnchorStorage:
    event_type: CaseEventType | None
    timestamp_path: str
    field_filters: dict[str, Any]
    selection: CaseDurationAnchorSelection
    document: dict[str, Any] | None


def read_anchors(
    entity: CaseDurationDefinitionDB,
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """A stored definition's start and end anchors."""
    start_anchor: CaseDurationAnchor = (
        change_anchor_from_storage(entity.start_anchor)
        if entity.start_anchor is not None
        else _read_event_anchor(entity, "start")
    )
    end_anchor: CaseDurationAnchor = (
        change_anchor_from_storage(entity.end_anchor)
        if entity.end_anchor is not None
        else _read_event_anchor(entity, "end")
    )
    return start_anchor, end_anchor


def _read_event_anchor(
    entity: CaseDurationDefinitionDB, side: AnchorSide
) -> CaseDurationEventAnchor:
    storage = _read_storage(entity, side)
    if storage.event_type is None:
        raise ValueError(
            f"Duration definition {entity.id} has no {side} event type "
            "and no change anchor"
        )
    return event_anchor_from_columns(
        storage.event_type,
        timestamp_path=storage.timestamp_path,
        field_filters=storage.field_filters,
        selection=storage.selection,
    )


def event_anchor_from_columns(
    event_type: CaseEventType,
    *,
    timestamp_path: str,
    field_filters: dict[str, Any],
    selection: CaseDurationAnchorSelection,
) -> CaseDurationEventAnchor:
    """An event anchor from its stored columns, legacy filters included.

    The raw filters are kept on the anchor, so writing it back stores them as
    they were.
    """
    raw_filters = dict(field_filters)
    filters, has_unsupported_filters = filters_from_storage(event_type, raw_filters)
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


def anchor_columns(anchor: CaseDurationAnchor, side: AnchorSide) -> dict[str, Any]:
    """Column values for one side's anchor.

    A change anchor is stored as a document in ``<side>_anchor`` with no
    event type; an event anchor in the event columns with no document.
    """
    storage = _storage_for(anchor)
    return {
        f"{side}_event_type": storage.event_type,
        f"{side}_timestamp_path": storage.timestamp_path,
        f"{side}_field_filters": storage.field_filters,
        f"{side}_selection": storage.selection,
        f"{side}_anchor": storage.document,
    }


def _storage_for(anchor: CaseDurationAnchor) -> _AnchorStorage:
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
        # An anchor read from storage or a Git sync spec writes its filters
        # back as they were, legacy ones included; a new one writes its typed
        # filters.
        field_filters=(
            dict(anchor._legacy_field_filters)
            if anchor._legacy_field_filters
            else _filters_to_storage(anchor.filters)
        ),
        selection=anchor.selection,
        document=None,
    )


def _read_storage(entity: CaseDurationDefinitionDB, side: AnchorSide) -> _AnchorStorage:
    if side == "start":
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


def write_anchor(
    entity: CaseDurationDefinitionDB,
    anchor: CaseDurationAnchor,
    side: AnchorSide,
) -> None:
    storage = _storage_for(anchor)
    if side == "start":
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


def _json_compatible(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {key: _json_compatible(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set):
        return [_json_compatible(item) for item in value]
    return value


def _filters_to_storage(filters: CaseDurationEventFilters) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if filters.new_values:
        payload["new_values"] = _json_compatible(filters.new_values)
    if filters.tag_refs:
        payload["tag_refs"] = _json_compatible(filters.tag_refs)
    if filters.field_ids:
        payload["field_ids"] = _json_compatible(filters.field_ids)
    if filters.dropdown_definition_id is not None:
        payload["dropdown_definition_id"] = _json_compatible(
            filters.dropdown_definition_id
        )
    if filters.dropdown_option_ids:
        payload["dropdown_option_ids"] = _json_compatible(filters.dropdown_option_ids)
    return payload


def filters_from_storage(
    event_type: CaseEventType, raw_filters: dict[str, Any]
) -> tuple[CaseDurationEventFilters, bool]:
    if not raw_filters:
        return CaseDurationEventFilters(), False

    if _storage_filters_are_typed(raw_filters):
        return CaseDurationEventFilters.model_validate(raw_filters), False

    filters = _known_legacy_filters_to_typed(event_type, raw_filters)
    if filters is not None:
        return filters, False
    return CaseDurationEventFilters(), True


def _storage_filters_are_typed(raw_filters: dict[str, Any]) -> bool:
    typed_keys = {
        "new_values",
        "tag_refs",
        "field_ids",
        "dropdown_definition_id",
        "dropdown_option_ids",
    }
    return all(key in typed_keys for key in raw_filters)


def _known_legacy_filters_to_typed(
    event_type: CaseEventType, raw_filters: dict[str, Any]
) -> CaseDurationEventFilters | None:
    if event_type in {
        CaseEventType.PRIORITY_CHANGED,
        CaseEventType.SEVERITY_CHANGED,
        CaseEventType.STATUS_CHANGED,
    }:
        if set(raw_filters) == {"data.new"}:
            values = _normalize_string_filter_values(raw_filters["data.new"])
            return CaseDurationEventFilters(new_values=values) if values else None
        return None

    if event_type in {CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED}:
        if set(raw_filters) == {"data.tag_ref"}:
            values = _normalize_string_filter_values(raw_filters["data.tag_ref"])
            return CaseDurationEventFilters(tag_refs=values) if values else None
        return None

    if event_type is CaseEventType.FIELDS_CHANGED:
        if set(raw_filters) == {"data.changes.field"}:
            values = _normalize_string_filter_values(raw_filters["data.changes.field"])
            return CaseDurationEventFilters(field_ids=values) if values else None
        return None

    if event_type is CaseEventType.DROPDOWN_VALUE_CHANGED:
        if set(raw_filters) == {"data.definition_id", "data.new_option_id"}:
            definition_id = raw_filters["data.definition_id"]
            if not isinstance(definition_id, str):
                return None
            option_ids = _normalize_string_filter_values(
                raw_filters["data.new_option_id"]
            )
            if not option_ids:
                return None
            return CaseDurationEventFilters(
                dropdown_definition_id=definition_id,
                dropdown_option_ids=option_ids,
            )
    return None


def _normalize_string_filter_values(value: Any) -> list[str]:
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
