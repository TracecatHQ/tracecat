"""How duration definition anchors are stored in their table's columns.

Each side (start and end) of a ``case_duration_definition`` row has event
columns (``<side>_event_type``, ``_timestamp_path``, ``_field_filters`` and
``_selection``) and a change anchor column (``<side>_anchor``, a versioned
JSON document). Every side has an event type, so app versions from before
change anchors can read every row. A side holds:

- An event anchor: the event columns, and no document.
- A change anchor converted from an event anchor (by the one-off move or on
  write): the event anchor stays in the event columns, unchanged, and the
  document holds the change anchor and a copy of the event columns it was
  converted from (``converted_from``). Older app versions keep computing
  the event anchor, which matches the same changes.
- A change anchor built as one: the document, and placeholder event
  columns that no event matches (a ``case_created`` anchor on a timestamp
  path no event has), recorded in the document (``placeholder``). Older app
  versions read the placeholder as a legacy event anchor that never
  matches, so the duration shows no value there.

Reading, the document wins when the event columns are the ones it records
(``converted_from`` or ``placeholder``). Otherwise an older app version
wrote the event columns after a rollback, and they win. If that edit left
one side a legacy event anchor, both sides read as their event columns, as
a legacy anchor can't pair with a change anchor: a converted side as the
event anchor it was converted from, and a built side as its placeholder,
which matches nothing, as older app versions read it.

Everywhere but computing durations (the API, MCP, the UI and Git export), a
converted side is shown as the event anchor it was converted from
(``StoredAnchor.shown``): the converted document is how durations are
computed, not part of the definition a user wrote. A change anchor built as
one is shown as a change anchor.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import and_
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.orm.attributes import get_attribute, set_attribute
from sqlalchemy.sql.elements import ColumnElement

from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationDefinitionRead,
    CaseDurationEventAnchor,
    has_legacy_anchor,
)
from tracecat.cases.durations.types import ComputedDefinition
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseDurationDefinition as CaseDurationDefinitionDB
from tracecat.exceptions import TracecatValidationError

type AnchorSide = Literal["start", "end"]


CHANGE_ANCHOR_STORAGE_VERSION = 2
"""Version of the stored change anchor document. Event anchors, version 1,
are stored in their own columns."""

_CONVERTED_FROM_KEY = "converted_from"
_PLACEHOLDER_KEY = "placeholder"

PLACEHOLDER_EVENT_TYPE = CaseEventType.CASE_CREATED
"""The event type in the event columns of a change anchor built as one.
Any type older app versions accept would do."""
PLACEHOLDER_TIMESTAMP_PATH = "data.__change_anchor__"
"""The timestamp path in the event columns of a change anchor built as one.
No event has it, so older app versions never match the placeholder."""


@dataclass(frozen=True, slots=True)
class StoredAnchor:
    """One side's anchor as stored.

    ``converted_from`` is the event anchor a change anchor was converted
    from; it stays in the event columns.
    """

    anchor: CaseDurationAnchor
    converted_from: CaseDurationEventAnchor | None = None

    @property
    def is_built(self) -> bool:
        """Whether this is a change anchor built as one, not converted from
        an event anchor: its event columns hold the placeholder."""
        return (
            isinstance(self.anchor, CaseDurationChangeAnchor)
            and self.converted_from is None
        )

    @property
    def event(self) -> CaseDurationEventAnchor | None:
        """The event anchor this side stores or was converted from, if any.
        A change anchor built as one has none: its event columns hold a
        placeholder."""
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
class StoredAnchorPair:
    """A definition's start and end anchors as stored."""

    start: StoredAnchor
    end: StoredAnchor

    def unconverted(self) -> StoredAnchorPair:
        """The pair with a converted side as the event anchor it was
        converted from. A change anchor built as one stays."""
        start, end = (
            StoredAnchor(side.converted_from)
            if side.converted_from is not None
            else side
            for side in (self.start, self.end)
        )
        return StoredAnchorPair(start, end)

    def without_conversions_if_legacy(self) -> StoredAnchorPair:
        """The pair without conversions (see ``unconverted``) if either side
        is a legacy event anchor.

        Legacy anchors are matched by a Python scan of case events, which
        can't evaluate a change anchor, so a pair with one stays a pair of
        event anchors where it can.
        """
        if not has_legacy_anchor(self.start.anchor, self.end.anchor):
            return self
        return self.unconverted()

    def columns(self) -> dict[str, Any]:
        """Both sides' column values, by column name (see
        ``anchor_columns``), as keyword arguments for the definition model."""
        return {
            **anchor_columns(self.start, "start"),
            **anchor_columns(self.end, "end"),
        }


class UnreadableDurationDefinitionError(TracecatValidationError):
    """A stored duration definition's anchors can't be read, such as a
    change anchor document of another version."""

    def __init__(self, definition_id: uuid.UUID, name: str, reason: str) -> None:
        super().__init__(
            f"Case duration {name!r} has stored anchors this version can't "
            f"read: {reason}"
        )
        self.definition_id = definition_id


@dataclass(frozen=True, slots=True)
class StoredDefinition:
    """A stored duration definition, read once, for the API and for
    computing durations."""

    id: uuid.UUID
    name: str
    description: str | None
    anchors: StoredAnchorPair

    @property
    def shown(self) -> CaseDurationDefinitionRead:
        """The definition as the API shows it: a converted side as the event
        anchor it was converted from."""
        return CaseDurationDefinitionRead(
            id=self.id,
            name=self.name,
            description=self.description,
            start_anchor=self.anchors.start.shown,
            end_anchor=self.anchors.end.shown,
        )

    @property
    def computed(self) -> ComputedDefinition:
        """The definition as durations are computed from it: a converted
        side as its change anchor."""
        return ComputedDefinition(
            id=self.id,
            name=self.name,
            description=self.description,
            start_anchor=self.anchors.start.anchor,
            end_anchor=self.anchors.end.anchor,
        )


def read_definition(entity: CaseDurationDefinitionDB) -> StoredDefinition:
    """Read a stored definition.

    Raises:
        UnreadableDurationDefinitionError: If a side can't be read, such as a
            change anchor document of another version.
    """
    return StoredDefinition(
        id=entity.id,
        name=entity.name,
        description=entity.description,
        anchors=read_stored_anchors(entity),
    )


def read_stored_anchors(entity: CaseDurationDefinitionDB) -> StoredAnchorPair:
    """A stored definition's start and end anchors, with what each change
    anchor was converted from.

    Raises:
        UnreadableDurationDefinitionError: If a side can't be read.
    """
    try:
        start, end = _read_side(entity, "start"), _read_side(entity, "end")
        if has_legacy_anchor(start.anchor, end.anchor):
            # An older app version can leave one side legacy after a
            # rollback, or a Git pull by one can store a legacy anchor next
            # to a built side. Both sides read as their event columns, as
            # older versions read them: a converted side as the event anchor
            # it was converted from, a built side as its placeholder.
            start, end = (
                StoredAnchor(_event_anchor(_read_event_columns(entity, side)))
                for side in ("start", "end")
            )
    except ValueError as exc:
        raise UnreadableDurationDefinitionError(
            entity.id, entity.name, str(exc)
        ) from exc
    return StoredAnchorPair(start, end)


@dataclass(frozen=True, slots=True)
class _SideColumns:
    """One side's columns on the definition model."""

    event_type: InstrumentedAttribute[CaseEventType]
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

    event_type: CaseEventType
    timestamp_path: str
    field_filters: dict[str, Any]
    selection: CaseDurationAnchorSelection

    def document(self) -> dict[str, Any]:
        """The columns as JSON, as a change anchor document records them."""
        return {
            "event_type": self.event_type.value,
            "timestamp_path": self.timestamp_path,
            "field_filters": self.field_filters,
            "selection": self.selection.value,
        }


def _placeholder_columns(selection: CaseDurationAnchorSelection) -> _EventColumns:
    """The event columns stored next to a change anchor built as one."""
    return _EventColumns(
        event_type=PLACEHOLDER_EVENT_TYPE,
        timestamp_path=PLACEHOLDER_TIMESTAMP_PATH,
        field_filters={},
        selection=selection,
    )


def change_anchor_to_storage(
    anchor: CaseDurationChangeAnchor,
    converted_from: CaseDurationEventAnchor | None = None,
) -> dict[str, Any]:
    """The JSON document a change anchor is stored as.

    The document records the event columns stored next to it: the event
    anchor it was converted from (``converted_from``), or else the
    placeholder (``placeholder``).

    A plain dict because it is written to a JSONB column; the anchor model
    validates it on the way back in.
    """
    document: dict[str, Any] = {
        "version": CHANGE_ANCHOR_STORAGE_VERSION,
        **anchor.model_dump(mode="json"),
    }
    if converted_from is not None:
        document[_CONVERTED_FROM_KEY] = _event_columns(converted_from).document()
    else:
        document[_PLACEHOLDER_KEY] = _placeholder_columns(anchor.selection).document()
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
        if key not in ("version", _CONVERTED_FROM_KEY, _PLACEHOLDER_KEY)
    }
    return CaseDurationChangeAnchor.model_validate(fields)


def _read_side(entity: CaseDurationDefinitionDB, side: AnchorSide) -> StoredAnchor:
    columns = _read_event_columns(entity, side)
    event = _event_anchor(columns)
    document: dict[str, Any] | None = get_attribute(entity, _COLUMNS[side].document.key)
    if document is None:
        return StoredAnchor(event)
    change = change_anchor_from_storage(document)
    stored_columns = columns.document()
    if document.get(_CONVERTED_FROM_KEY) == stored_columns:
        return StoredAnchor(change, converted_from=event)
    if document.get(_PLACEHOLDER_KEY) == stored_columns:
        return StoredAnchor(change)
    # Event columns other than the ones the document records were written
    # by an app version without change anchors after a rollback: its edit
    # wins.
    return StoredAnchor(event)


def stores_built_change_anchor(side: AnchorSide) -> ColumnElement[bool]:
    """SQL that is true where a side stores a change anchor built as one: a
    document with no conversion source. A document is always a JSON object
    (the table's check constraints)."""
    document = _COLUMNS[side].document
    return and_(document.is_not(None), ~document.has_key(_CONVERTED_FROM_KEY))


def same_stored_anchor(a: CaseDurationAnchor, b: CaseDurationAnchor) -> bool:
    """Whether two anchors are stored the same way.

    Event anchors compare by their stored columns, so a Git spec that names
    another timestamp path or raw filters isn't the same anchor.
    """
    if isinstance(a, CaseDurationEventAnchor) and isinstance(
        b, CaseDurationEventAnchor
    ):
        return _event_columns(a) == _event_columns(b)
    return a == b


def is_stored_as(anchor: CaseDurationAnchor, stored: StoredAnchor) -> bool:
    """Whether a written anchor is the one a side shows, with the same
    stored columns, so writing it leaves the side as it is stored.

    A built change anchor's placeholder counts too: app versions from before
    change anchors show the side as it, and export it to Git that way.
    """
    if same_stored_anchor(anchor, stored.shown):
        return True
    return (
        is_placeholder(anchor)
        and stored.is_built
        and anchor.selection == stored.anchor.selection
    )


def is_placeholder(anchor: CaseDurationAnchor) -> bool:
    """Whether an anchor is the placeholder stored next to a change anchor
    built as one, as app versions from before change anchors read it."""
    return isinstance(anchor, CaseDurationEventAnchor) and _event_columns(
        anchor
    ) == _placeholder_columns(anchor.selection)


def anchor_columns(stored: StoredAnchor, side: AnchorSide) -> dict[str, Any]:
    """Column values for one side's stored anchor, by column name.

    An event anchor is stored in the event columns with no document. A
    change anchor is stored as a document; the event anchor it was converted
    from, if any, stays in the event columns, and otherwise they hold the
    placeholder.
    """
    anchor = stored.anchor
    document = (
        change_anchor_to_storage(anchor, stored.converted_from)
        if isinstance(anchor, CaseDurationChangeAnchor)
        else None
    )
    # ``event`` is None exactly when the side ``is_built``; checking it
    # narrows the type, which the property can't.
    event = stored.event
    events = (
        _placeholder_columns(anchor.selection)
        if event is None
        else _event_columns(event)
    )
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
    event_type: CaseEventType = get_attribute(entity, columns.event_type.key)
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


def _event_anchor(columns: _EventColumns) -> CaseDurationEventAnchor:
    return CaseDurationEventAnchor.from_stored(
        columns.event_type,
        timestamp_path=columns.timestamp_path,
        field_filters=columns.field_filters,
        selection=columns.selection,
    )
