"""How duration definition anchors are stored in their table's columns.

Each side (start and end) of a ``case_duration_definition`` row has event
columns (``<side>_event_type``, ``_timestamp_path``, ``_field_filters`` and
``_selection``) and a change anchor column (``<side>_anchor``, a versioned
JSON document). A side holds:

- An event anchor: the event columns, and no document.
- A change anchor converted from an event anchor (by the one-off move or on
  write): the event anchor stays in the event columns, unchanged, and the
  document holds the change anchor and a copy of the event columns it was
  converted from (``converted_from``). App versions from before change
  anchors keep reading the event columns, so rolling back is safe.
- A change anchor built as one: the document, with no event type.

Reading for computation, the document wins over the event columns,
unless an older app version wrote the event columns after a rollback: they
then win. That is a ``converted_from`` that no longer matches them, or event
columns filled in next to a document without one. If that edit left one side
a legacy event anchor, the other side reads as the event anchor it was
converted from too, as a legacy anchor can't pair with a change anchor.

Everywhere else (the API, MCP, the UI and Git export), a converted side is
shown as the event anchor it was converted from (``StoredAnchor.shown``):
the converted document is how durations are computed, not part of the
definition a user wrote. Only a change anchor built as one is shown as a
change anchor.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.orm.attributes import get_attribute, set_attribute

from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
    has_legacy_anchor,
)
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB

type AnchorSide = Literal["start", "end"]


CHANGE_ANCHOR_STORAGE_VERSION = 2
"""Version of the stored change anchor document. Event anchors, version 1,
are stored in their own columns."""

_CONVERTED_FROM_KEY = "converted_from"


@dataclass(frozen=True, slots=True)
class StoredAnchor:
    """One side's anchor as stored.

    ``converted_from`` is the event anchor a change anchor was converted
    from; it stays in the event columns.
    """

    anchor: CaseDurationAnchor
    converted_from: CaseDurationEventAnchor | None = None

    @property
    def event(self) -> CaseDurationEventAnchor | None:
        """The event anchor in this side's event columns, if it has one."""
        if isinstance(self.anchor, CaseDurationEventAnchor):
            return self.anchor
        return self.converted_from

    @property
    def shown(self) -> CaseDurationAnchor:
        """The anchor as definitions show it: the event anchor a change
        anchor was converted from, else the anchor itself."""
        if self.converted_from is not None:
            return self.converted_from
        return self.anchor


@dataclass(frozen=True, slots=True)
class _SideColumns:
    """One side's columns on the definition model."""

    event_type: InstrumentedAttribute[CaseEventType | None]
    timestamp_path: InstrumentedAttribute[str]
    field_filters: InstrumentedAttribute[dict[str, Any]]
    selection: InstrumentedAttribute[CaseDurationAnchorSelection]
    document: InstrumentedAttribute[dict[str, Any] | None]


_COLUMNS: Mapping[AnchorSide, _SideColumns] = {
    "start": _SideColumns(
        event_type=CaseDurationDefinitionDB.start_event_type,
        timestamp_path=CaseDurationDefinitionDB.start_timestamp_path,
        field_filters=CaseDurationDefinitionDB.start_field_filters,
        selection=CaseDurationDefinitionDB.start_selection,
        document=CaseDurationDefinitionDB.start_anchor,
    ),
    "end": _SideColumns(
        event_type=CaseDurationDefinitionDB.end_event_type,
        timestamp_path=CaseDurationDefinitionDB.end_timestamp_path,
        field_filters=CaseDurationDefinitionDB.end_field_filters,
        selection=CaseDurationDefinitionDB.end_selection,
        document=CaseDurationDefinitionDB.end_anchor,
    ),
}


@dataclass(frozen=True, slots=True)
class _EventColumns:
    """The values of one side's event columns."""

    event_type: CaseEventType | None
    timestamp_path: str
    field_filters: dict[str, Any]
    selection: CaseDurationAnchorSelection

    def document(self) -> dict[str, Any]:
        """The columns as JSON, as ``converted_from`` records them."""
        return {
            "event_type": self.event_type.value if self.event_type else None,
            "timestamp_path": self.timestamp_path,
            "field_filters": self.field_filters,
            "selection": self.selection.value,
        }


def change_anchor_to_storage(
    anchor: CaseDurationChangeAnchor,
    converted_from: CaseDurationEventAnchor | None = None,
) -> dict[str, Any]:
    """The JSON document a change anchor is stored as.

    A plain dict because it is written to a JSONB column; the anchor model
    validates it on the way back in.
    """
    document: dict[str, Any] = {
        "version": CHANGE_ANCHOR_STORAGE_VERSION,
        **anchor.model_dump(mode="json"),
    }
    if converted_from is not None:
        document[_CONVERTED_FROM_KEY] = _event_columns(converted_from).document()
    return document


def change_anchor_from_storage(document: dict[str, Any]) -> CaseDurationChangeAnchor:
    """Read a stored change anchor document.

    Raises:
        ValueError: If the document has another version or is invalid.
    """
    version = document.get("version")
    if version != CHANGE_ANCHOR_STORAGE_VERSION:
        raise ValueError(f"Unsupported change anchor version: {version}")
    fields = {
        key: value
        for key, value in document.items()
        if key not in ("version", _CONVERTED_FROM_KEY)
    }
    return CaseDurationChangeAnchor.model_validate(fields)


def read_anchors(
    entity: CaseDurationDefinitionDB,
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """A stored definition's start and end anchors, as definitions show them
    (see ``StoredAnchor.shown``)."""
    start, end = read_stored_anchors(entity)
    return start.shown, end.shown


def read_computed_anchors(
    entity: CaseDurationDefinitionDB,
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """A stored definition's start and end anchors, as durations are
    computed from them: converted sides as their change anchors."""
    start, end = read_stored_anchors(entity)
    return start.anchor, end.anchor


def read_stored_anchors(
    entity: CaseDurationDefinitionDB,
) -> tuple[StoredAnchor, StoredAnchor]:
    """A stored definition's start and end anchors, with what each change
    anchor was converted from."""
    start = _read_side(entity, "start")
    end = _read_side(entity, "end")
    if has_legacy_anchor(start.anchor, end.anchor):
        # An older app version left one side legacy after a rollback. Legacy
        # anchors are matched by a Python scan of case events, which can't
        # evaluate a change anchor, so a converted side reads as its event
        # anchor.
        start, end = as_event_anchor(start), as_event_anchor(end)
    return start, end


def as_event_anchor(stored: StoredAnchor) -> StoredAnchor:
    """A converted change anchor as the event anchor it was converted from."""
    if stored.converted_from is None:
        return stored
    return StoredAnchor(stored.converted_from)


def _read_side(entity: CaseDurationDefinitionDB, side: AnchorSide) -> StoredAnchor:
    columns = _read_event_columns(entity, side)
    event = _event_anchor(columns)
    document: dict[str, Any] | None = get_attribute(entity, _COLUMNS[side].document.key)
    if document is None:
        if event is None:
            raise ValueError(
                f"Duration definition {entity.id} has no {side} event type "
                "and no change anchor"
            )
        return StoredAnchor(event)
    change = change_anchor_from_storage(document)
    if event is None:
        return StoredAnchor(change)
    # Event columns next to a document, other than the ones it was converted
    # from, were written by an app version without change anchors after a
    # rollback: its edit wins.
    if document.get(_CONVERTED_FROM_KEY) != columns.document():
        return StoredAnchor(event)
    return StoredAnchor(change, converted_from=event)


def is_stored_as(anchor: CaseDurationAnchor, stored: StoredAnchor) -> bool:
    """Whether a written anchor is the one a side shows, with the same
    stored columns, so writing it leaves the side as it is stored.

    Event anchors compare by their stored columns, so a Git spec that names
    another timestamp path or raw filters isn't the stored anchor.
    """
    shown = stored.shown
    if isinstance(anchor, CaseDurationEventAnchor) and isinstance(
        shown, CaseDurationEventAnchor
    ):
        return _event_columns(anchor) == _event_columns(shown)
    return anchor == shown


def anchor_columns(stored: StoredAnchor, side: AnchorSide) -> dict[str, Any]:
    """Column values for one side's stored anchor, by column name.

    An event anchor is stored in the event columns with no document. A
    change anchor is stored as a document; the event anchor it was converted
    from, if any, stays in the event columns, and otherwise they are empty.
    """
    anchor = stored.anchor
    converted_from = stored.converted_from
    if isinstance(anchor, CaseDurationEventAnchor):
        events = _event_columns(anchor)
        document = None
    elif converted_from is not None:
        events = _event_columns(converted_from)
        document = change_anchor_to_storage(anchor, converted_from)
    else:
        events = _EventColumns(
            event_type=None,
            timestamp_path="created_at",
            field_filters={},
            selection=anchor.selection,
        )
        document = change_anchor_to_storage(anchor)
    columns = _COLUMNS[side]
    # Keyword arguments for the definition model (or ``set_attribute``),
    # keyed by column attribute name, so a plain dict.
    return {
        columns.event_type.key: events.event_type,
        columns.timestamp_path.key: events.timestamp_path,
        columns.field_filters.key: events.field_filters,
        columns.selection.key: events.selection,
        columns.document.key: document,
    }


def shown_columns(
    start: StoredAnchor, end: StoredAnchor
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Both sides' column values for the anchors as definitions show them.

    A converted side computes the same durations as the event anchor it was
    converted from, so two stored pairs with the same shown columns compute
    the same durations, converted or not. Writes compare them to tell
    whether they changed what a definition measures.
    """
    return (
        anchor_columns(StoredAnchor(start.shown), "start"),
        anchor_columns(StoredAnchor(end.shown), "end"),
    )


def write_anchor(
    entity: CaseDurationDefinitionDB, stored: StoredAnchor, side: AnchorSide
) -> None:
    """Store one side's anchor in its columns (see ``anchor_columns``)."""
    for key, value in anchor_columns(stored, side).items():
        set_attribute(entity, key, value)


def _event_columns(anchor: CaseDurationEventAnchor) -> _EventColumns:
    # An anchor read from storage or a Git spec writes its filters back as
    # they were, legacy ones included; a new one writes its typed filters.
    return _EventColumns(
        event_type=anchor.event_type,
        timestamp_path=anchor.timestamp_path,
        field_filters=anchor.stored_field_filters,
        selection=anchor.selection,
    )


def _read_event_columns(
    entity: CaseDurationDefinitionDB, side: AnchorSide
) -> _EventColumns:
    columns = _COLUMNS[side]
    event_type: CaseEventType | None = get_attribute(entity, columns.event_type.key)
    timestamp_path: str | None = get_attribute(entity, columns.timestamp_path.key)
    field_filters: dict[str, Any] | None = get_attribute(
        entity, columns.field_filters.key
    )
    selection: CaseDurationAnchorSelection = get_attribute(
        entity, columns.selection.key
    )
    return _EventColumns(
        event_type=event_type,
        timestamp_path=timestamp_path or "created_at",
        field_filters=dict(field_filters or {}),
        selection=selection,
    )


def _event_anchor(columns: _EventColumns) -> CaseDurationEventAnchor | None:
    if columns.event_type is None:
        return None
    return CaseDurationEventAnchor.from_stored(
        columns.event_type,
        timestamp_path=columns.timestamp_path,
        field_filters=columns.field_filters,
        selection=columns.selection,
    )
