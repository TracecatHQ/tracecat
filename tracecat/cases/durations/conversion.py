"""Turn event anchors on value changes into the equivalent change anchors.

Phase 2 of case durations matches value changes (status, priority, ...) on
change lines rather than case events. This module maps each value-change
event anchor onto the change anchor that matches the same changes, for
definitions written through the API, MCP and Git sync and for the one-off
move of stored definitions. A converted anchor is stored next to the event
anchor it came from, which stays as it was (see
``tracecat.cases.durations.storage``).

These stay event anchors:

- Occurrences that change no field (``OCCURRENCE_EVENT_TYPES``): case
  created, viewed or deleted, and comments and replies.
- Tags added or removed: they match by tag ref, which Git sync carries
  between workspaces and which a recreated tag keeps.
- Dropdown value changes: a converted anchor would name its dropdown and
  options by ref in Git, so one naming a since-deleted dropdown or option
  would fail every later pull. As event anchors they keep matching as before.
- Description and payload changes, and task created, deleted or updated:
  older events of these types have no change lines to match.
- Filters that name more than one custom field.
- Anchors on a field that an event type the change line backfill couldn't
  parse some events of writes lines for (``MoveState.skip_event_types``):
  those events have no change lines a converted anchor could match.
- Both anchors of a definition with a legacy anchor (see
  ``CaseDurationEventAnchor.is_legacy``): legacy anchors are matched by a
  Python scan of case events, which can't evaluate a change anchor, so the
  pair stays as it is.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import orjson
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.change_fields import (
    ChangeField,
    CustomField,
    FixedField,
    TaskAttributeField,
    WildcardField,
    format_change_field,
    has_creation_lines,
    parse_change_field,
)
from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
    ChangeValue,
    has_legacy_anchor,
)
from tracecat.cases.durations.storage import (
    StoredAnchor,
    StoredAnchorPair,
    anchor_columns,
    is_stored_as,
    read_stored_anchors,
    same_stored_anchor,
    write_anchor,
)
from tracecat.cases.durations.types import MOVE_NOT_DONE, MoveState
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock_shared
from tracecat.db.models import CaseDurationDefinition, PlatformSetting
from tracecat.exceptions import TracecatValidationError

MOVE_DONE_SETTING_KEY = "case_durations.change_anchor_move.v1"
"""Platform setting written when every stored definition has moved, after
change lines were backfilled for old case events. Its value is the JSON list
of event types the move skipped (see ``MoveState.skip_event_types``); the
first versions stored ``true``, which skips none."""

_SKIP_SET_VALUE_TYPE = "json"

MOVE_LOCK_KEY = derive_lock_key_from_parts("case-durations-change-anchor-move")
"""Advisory lock between the move and writes that see it as not done yet.

The move holds it exclusively while it converts and records that it is done.
A write that reads the move as not done holds it shared and reads again, so
it can't store an unconverted anchor after the move has committed."""


CHANGE_ANCHORS_UNAVAILABLE = (
    "Durations on a field change are available once the upgrade finishes "
    "moving existing durations, about a day after upgrading. Until then, use "
    "an event anchor."
)
"""Why a change anchor is rejected before the move is done."""


async def move_state(session: AsyncSession) -> MoveState:
    """Whether stored definitions moved to change anchors, and which event
    types the move skipped.

    Until the move is done, old case events may have no change lines, so
    writes keep event anchors as given and the move converts them later.
    Change anchors are rejected until then too: their durations would miss
    changes made before the backfill, and the move waits a day after the
    upgrade so app versions from before change anchors can still be rolled
    back to.
    """
    setting = await session.scalar(
        select(PlatformSetting).where(PlatformSetting.key == MOVE_DONE_SETTING_KEY)
    )
    if setting is None:
        return MOVE_NOT_DONE
    return MoveState(
        done=True,
        skip_event_types=_skip_set(setting.value, setting.value_type),
    )


async def move_state_for_write(session: AsyncSession) -> MoveState:
    """The move's state for a write in this transaction: once the move is
    done, writes convert value-change event anchors, except on the fields
    it skipped.

    Read once per batch of writes. Before the move is done, this waits for a
    running move to commit, and holds the lock shared until the transaction
    ends, so the move converts what this transaction writes. Once the move
    is done, no lock is taken: the setting is permanent.

    After the lock, a READ COMMITTED transaction reads the setting again. A
    REPEATABLE READ or SERIALIZABLE one (Git sync runs in one) still sees its
    snapshot from before the wait, which can predate the move's commit, so it
    reads the setting on a fresh session.
    """
    if (state := await move_state(session)).done:
        return state
    await pg_advisory_xact_lock_shared(session, MOVE_LOCK_KEY)
    connection = await session.connection()
    if await connection.get_isolation_level() == "READ COMMITTED":
        return await move_state(session)
    async with AsyncSession(connection.engine) as fresh:
        return await move_state(fresh)


async def record_move_done(
    session: AsyncSession, *, skip_event_types: frozenset[CaseEventType]
) -> None:
    """Record that the move is done, and the event types it skipped, so
    writes skip them too; the caller commits."""
    value = orjson.dumps(sorted(event_type.value for event_type in skip_event_types))
    await session.execute(
        insert(PlatformSetting)
        .values(key=MOVE_DONE_SETTING_KEY, value=value, value_type=_SKIP_SET_VALUE_TYPE)
        .on_conflict_do_nothing(index_elements=[PlatformSetting.key])
    )


def _skip_set(value: bytes, value_type: str) -> frozenset[CaseEventType]:
    """The event types a move-done setting records as skipped."""
    if value_type != _SKIP_SET_VALUE_TYPE:
        # Recorded as ``true`` before the setting held the skipped types.
        return frozenset()
    known = {event_type.value for event_type in CaseEventType}
    return frozenset(
        CaseEventType(name) for name in orjson.loads(value) if name in known
    )


@dataclass(frozen=True, slots=True)
class _Change:
    """How one event type maps onto a change anchor."""

    field: ChangeField
    from_values: list[ChangeValue] | None = None
    to_values: list[ChangeValue] | None = None
    to_values_from_filters: bool = False
    """Whether the anchor's filter names the new values (``to_values``)."""


_CHANGE_BY_EVENT_TYPE: Mapping[CaseEventType, _Change] = {
    CaseEventType.STATUS_CHANGED: _Change(
        FixedField("status"), to_values_from_filters=True
    ),
    CaseEventType.PRIORITY_CHANGED: _Change(
        FixedField("priority"), to_values_from_filters=True
    ),
    CaseEventType.SEVERITY_CHANGED: _Change(
        FixedField("severity"), to_values_from_filters=True
    ),
    CaseEventType.CASE_CLOSED: _Change(
        FixedField("status"), to_values=[CaseStatus.CLOSED.value]
    ),
    # Reopening is leaving closed; leaving resolved is a status change. The
    # new value must not be closed: two overlapping closes each write a
    # line to closed, and the second line's previous value is the first's
    # closed, which was never a reopen.
    CaseEventType.CASE_REOPENED: _Change(
        FixedField("status"),
        from_values=[CaseStatus.CLOSED.value],
        to_values=[
            status.value for status in CaseStatus if status is not CaseStatus.CLOSED
        ],
    ),
    CaseEventType.ASSIGNEE_CHANGED: _Change(FixedField("assignee")),
    CaseEventType.CASE_UPDATED: _Change(FixedField("summary")),
    CaseEventType.VERDICT_CHANGED: _Change(FixedField("verdict")),
    CaseEventType.PARENT_CHANGED: _Change(FixedField("parent")),
    CaseEventType.SUB_CASES_ADDED: _Change(WildcardField("sub_case"), to_values=[True]),
    CaseEventType.SUB_CASES_REMOVED: _Change(
        WildcardField("sub_case"), to_values=[False]
    ),
    CaseEventType.TABLE_ROW_LINKED: _Change(WildcardField("row"), to_values=[True]),
    CaseEventType.TABLE_ROW_UNLINKED: _Change(WildcardField("row"), to_values=[False]),
    CaseEventType.ATTACHMENT_CREATED: _Change(
        WildcardField("attachment"), from_values=[None]
    ),
    CaseEventType.ATTACHMENT_DELETED: _Change(
        WildcardField("attachment"), to_values=[None]
    ),
    CaseEventType.TASK_STATUS_CHANGED: _Change(TaskAttributeField("status")),
    CaseEventType.TASK_PRIORITY_CHANGED: _Change(TaskAttributeField("priority")),
    CaseEventType.TASK_ASSIGNEE_CHANGED: _Change(TaskAttributeField("assignee")),
    CaseEventType.TASK_WORKFLOW_CHANGED: _Change(TaskAttributeField("workflow")),
}
"""Event types that change one field (or one kind of item). Custom field
changes (``fields_changed``) map by their filter instead (see ``_rule``)."""


def _rule(anchor: CaseDurationEventAnchor) -> _Change | None:
    """How an event anchor converts, or None when it stays an event anchor."""
    if anchor.is_legacy:
        return None
    if (change := _CHANGE_BY_EVENT_TYPE.get(anchor.event_type)) is not None:
        return change
    field_ids = anchor.filters.field_ids
    if anchor.event_type is not CaseEventType.FIELDS_CHANGED or len(field_ids) != 1:
        return None
    if (field := parse_change_field(f"field:{field_ids[0]}")) is None:
        return None
    return _Change(field)


def _writes_lines_for(event_type: CaseEventType, field: ChangeField) -> bool:
    """Whether events of a type write the change lines a converted anchor on
    ``field`` matches, by the conversion table above: ``status`` lines come
    from status changes, closes and reopens, for example."""
    if (change := _CHANGE_BY_EVENT_TYPE.get(event_type)) is not None:
        return change.field == field
    return event_type is CaseEventType.FIELDS_CHANGED and isinstance(field, CustomField)


def to_change_anchor(
    anchor: CaseDurationEventAnchor,
    *,
    skip_event_types: frozenset[CaseEventType],
) -> CaseDurationChangeAnchor | None:
    """The change anchor that matches the same changes as an event anchor.

    Converted anchors on fields that case creation writes lines for set
    ``ignore_creation``: an event anchor never matched the values a case was
    created with, because creating a case records a ``case_created`` event,
    not a change event per field.

    Args:
        anchor: The event anchor.
        skip_event_types: Event types with events the change line backfill
            couldn't parse. An anchor on a field one of them writes lines
            for stays an event anchor.

    Returns:
        The change anchor, or None when the anchor stays an event anchor
        (see the module docstring).
    """
    rule = _rule(anchor)
    if rule is None or any(
        _writes_lines_for(event_type, rule.field) for event_type in skip_event_types
    ):
        return None
    to_values = rule.to_values
    if rule.to_values_from_filters:
        to_values = list(anchor.filters.new_values) or None
    return CaseDurationChangeAnchor(
        field=format_change_field(rule.field),
        from_values=rule.from_values,
        to_values=to_values,
        ignore_creation=has_creation_lines(rule.field),
        selection=anchor.selection,
    )


def anchors_to_store(
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
    *,
    move: MoveState,
    existing: StoredAnchorPair | None = None,
) -> StoredAnchorPair:
    """The anchors a write through the API, MCP or Git sync stores.

    Args:
        start: The start anchor as written.
        end: The end anchor as written.
        move: The move's state, from ``move_state_for_write``. Once the
            move is done, value-change event anchors convert, except on the
            fields it skipped; until then, change anchors are rejected.
        existing: The definition's stored anchors, when it exists. A side
            written as it shows, such as a definition read and written back,
            stays as it is stored, converted or not. A change anchor written
            that converts from a stored side's event anchor keeps it too.
            A kept converted side next to a legacy anchor written on the
            other side goes back to the event anchor it was converted from.

    Raises:
        TracecatValidationError: If a change anchor is written before the
            move is done, or would be paired with a legacy event anchor.
    """
    if move.done:
        pair = convert_definition_anchors(
            start, end, skip_event_types=move.skip_event_types
        )
    elif any(isinstance(anchor, CaseDurationChangeAnchor) for anchor in (start, end)):
        raise TracecatValidationError(CHANGE_ANCHORS_UNAVAILABLE)
    else:
        pair = StoredAnchorPair(StoredAnchor(start), StoredAnchor(end))
    if existing is not None:
        skip = move.skip_event_types
        pair = _drop_conversions_if_legacy(
            StoredAnchorPair(
                _kept_side(pair.start, start, existing.start, skip),
                _kept_side(pair.end, end, existing.end, skip),
            )
        )
    _ensure_anchors_compatible(pair.start.anchor, pair.end.anchor)
    return pair


def apply_anchor_write(
    entity: CaseDurationDefinition,
    existing: StoredAnchorPair,
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
    *,
    move: MoveState,
) -> bool:
    """Store a write's anchors on an existing definition, as
    ``anchors_to_store`` stores them. A side stored as it was keeps its
    columns untouched.

    Args:
        entity: The definition.
        existing: Its stored anchors, read once by the caller.
        start: The start anchor as written.
        end: The end anchor as written.
        move: The move's state, from ``move_state_for_write``.

    Returns:
        Whether the anchors as shown changed, so the definition measures
        something else. Converting a side, or keeping its conversion,
        computes the same durations.

    Raises:
        TracecatValidationError: As ``anchors_to_store`` raises.
    """
    stored = anchors_to_store(start, end, move=move, existing=existing)
    shown_changed = False
    for side, after, before in (
        ("start", stored.start, existing.start),
        ("end", stored.end, existing.end),
    ):
        # Sides compare by the columns they store, as the shown anchors do
        # (``same_stored_anchor``).
        if anchor_columns(after, side) != anchor_columns(before, side):
            write_anchor(entity, after, side)
        if not same_stored_anchor(after.shown, before.shown):
            shown_changed = True
    return shown_changed


def convert_definition_anchors(
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
    *,
    skip_event_types: frozenset[CaseEventType],
) -> StoredAnchorPair:
    """Convert a definition's value-change event anchors, as a pair.

    If either anchor is legacy, neither converts, so the pair stays one the
    legacy scan of case events can compute. An anchor that isn't converted
    is returned as the same object.

    Args:
        skip_event_types: See ``to_change_anchor``.
    """
    if has_legacy_anchor(start, end):
        return StoredAnchorPair(StoredAnchor(start), StoredAnchor(end))
    return StoredAnchorPair(
        _converted_side(start, skip_event_types),
        _converted_side(end, skip_event_types),
    )


def convert_stored_definition(
    entity: CaseDurationDefinition,
    *,
    skip_event_types: frozenset[CaseEventType],
) -> bool:
    """Store a definition's value-change event anchors as change anchors,
    next to the event anchors, which stay as they are.

    Used by the one-off move of stored definitions.

    Args:
        skip_event_types: Event types the backfill couldn't parse some events
            of, so those have no change lines a converted anchor could
            match. A side on a field one of them writes lines for stays an
            event anchor (see ``to_change_anchor``).

    Returns:
        Whether either anchor changed.

    Raises:
        UnreadableDurationDefinitionError: If the stored definition can't be
            read.
    """
    stored = read_stored_anchors(entity)
    converted = convert_definition_anchors(
        stored.start.anchor, stored.end.anchor, skip_event_types=skip_event_types
    )
    changed = False
    for side, after in (("start", converted.start), ("end", converted.end)):
        # Only a stored event anchor that converted now needs writing; a side
        # already a change anchor, or that stays an event anchor, is left.
        if after.converted_from is not None:
            write_anchor(entity, after, side)
            changed = True
    return changed


def _ensure_anchors_compatible(
    start: CaseDurationAnchor, end: CaseDurationAnchor
) -> None:
    """Reject a change anchor paired with a legacy event anchor.

    Legacy anchors are matched by a Python scan of case events, which can't
    evaluate a change anchor.

    Raises:
        TracecatValidationError: If one anchor is a change anchor and the
            other a legacy event anchor.
    """
    has_change = isinstance(start, CaseDurationChangeAnchor) or isinstance(
        end, CaseDurationChangeAnchor
    )
    if has_change and has_legacy_anchor(start, end):
        raise TracecatValidationError(
            "A change anchor can't be paired with a legacy event anchor. "
            "Redefine both anchors."
        )


def _converted_side(
    anchor: CaseDurationAnchor, skip_event_types: frozenset[CaseEventType]
) -> StoredAnchor:
    if isinstance(anchor, CaseDurationEventAnchor):
        change = to_change_anchor(anchor, skip_event_types=skip_event_types)
        if change is not None:
            return StoredAnchor(change, converted_from=anchor)
    return StoredAnchor(anchor)


def _drop_conversions_if_legacy(pair: StoredAnchorPair) -> StoredAnchorPair:
    """The pair with each converted side as the event anchor it was
    converted from, if either side is a legacy event anchor.

    Legacy anchors are matched by a Python scan of case events, which can't
    evaluate a change anchor, so a converted side kept from the stored
    definition can't stay next to a legacy anchor written on the other side.
    A change anchor built as one stays, and ``_ensure_anchors_compatible``
    rejects it.
    """
    if not has_legacy_anchor(pair.start.anchor, pair.end.anchor):
        return pair
    start, end = (
        StoredAnchor(side.converted_from) if side.converted_from is not None else side
        for side in (pair.start, pair.end)
    )
    return StoredAnchorPair(start, end)


def _kept_side(
    converted: StoredAnchor,
    written: CaseDurationAnchor,
    existing: StoredAnchor,
    skip_event_types: frozenset[CaseEventType],
) -> StoredAnchor:
    """The side to store for a write to an existing definition."""
    if is_stored_as(written, existing):
        return existing
    return _keep_conversion_source(converted, existing.event, skip_event_types)


def _keep_conversion_source(
    stored: StoredAnchor,
    event: CaseDurationEventAnchor | None,
    skip_event_types: frozenset[CaseEventType],
) -> StoredAnchor:
    """Keep the stored event anchor a written change anchor converts from."""
    if (
        stored.is_built
        and event is not None
        and to_change_anchor(event, skip_event_types=skip_event_types) == stored.anchor
    ):
        return StoredAnchor(stored.anchor, converted_from=event)
    return stored
