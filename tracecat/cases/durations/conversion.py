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
- Both anchors of a definition with a legacy anchor (see
  ``CaseDurationEventAnchor.is_legacy``): legacy anchors are matched by a
  Python scan of case events, which can't evaluate a change anchor, so the
  pair stays as it is.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.change_fields import (
    ChangeField,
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
    as_event_anchor,
    is_stored_as,
    read_stored_anchors,
    write_anchor,
)
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock_shared
from tracecat.db.models import CaseDurationDefinition, PlatformSetting
from tracecat.exceptions import TracecatValidationError

MOVE_DONE_SETTING_KEY = "case_durations.change_anchor_move.v1"
"""Platform setting written when every stored definition has moved, after
change lines were backfilled for old case events."""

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
"""Why a change anchor built as one is rejected before the move is done."""


async def move_is_done(session: AsyncSession) -> bool:
    """Whether stored definitions moved to change anchors.

    Until then, old case events may have no change lines, so writes keep event
    anchors as given and the move converts them later. Change anchors built as
    such are rejected until then too: their sides have no event type, which
    app versions from before change anchors can't read, and the move waits a
    day after the upgrade so those can still be rolled back to.
    """
    return (
        await session.scalar(
            select(PlatformSetting.id).where(
                PlatformSetting.key == MOVE_DONE_SETTING_KEY
            )
        )
    ) is not None


async def writes_convert_anchors(session: AsyncSession) -> bool:
    """Whether a write in this transaction converts value-change event
    anchors: once the move is done.

    Read once per batch of writes. Before the move is done, this waits for a
    running move to commit, and holds the lock shared until the transaction
    ends, so the move converts what this transaction writes. Once the move
    is done, no lock is taken: the setting is permanent.

    After the lock, a READ COMMITTED transaction reads the setting again. A
    REPEATABLE READ or SERIALIZABLE one (Git sync runs in one) still sees its
    snapshot from before the wait, which can predate the move's commit, so it
    reads the setting on a fresh session.
    """
    if await move_is_done(session):
        return True
    await pg_advisory_xact_lock_shared(session, MOVE_LOCK_KEY)
    connection = await session.connection()
    if await connection.get_isolation_level() == "READ COMMITTED":
        return await move_is_done(session)
    async with AsyncSession(connection.engine) as fresh:
        return await move_is_done(fresh)


async def record_move_done(session: AsyncSession) -> None:
    """Record that the move is done; the caller commits."""
    await session.execute(
        insert(PlatformSetting)
        .values(key=MOVE_DONE_SETTING_KEY, value=b"true", value_type="bool")
        .on_conflict_do_nothing(index_elements=[PlatformSetting.key])
    )


@dataclass(frozen=True, slots=True)
class _Change:
    """How one event type maps onto a change anchor without filters."""

    field: ChangeField
    from_values: list[ChangeValue] | None = None
    to_values: list[ChangeValue] | None = None


_FILTERED_FIELD_BY_EVENT_TYPE: Mapping[CaseEventType, ChangeField] = {
    CaseEventType.STATUS_CHANGED: FixedField("status"),
    CaseEventType.PRIORITY_CHANGED: FixedField("priority"),
    CaseEventType.SEVERITY_CHANGED: FixedField("severity"),
}
"""Event types on one fixed field whose filter names its new values."""

_CHANGE_BY_EVENT_TYPE: Mapping[CaseEventType, _Change] = {
    CaseEventType.CASE_CLOSED: _Change(
        FixedField("status"), to_values=[CaseStatus.CLOSED.value]
    ),
    # Reopening is leaving closed; leaving resolved is a status change.
    CaseEventType.CASE_REOPENED: _Change(
        FixedField("status"), from_values=[CaseStatus.CLOSED.value]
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
"""Event types that change one field (or one kind of item), with no filters."""


def to_change_anchor(
    anchor: CaseDurationEventAnchor,
) -> CaseDurationChangeAnchor | None:
    """The change anchor that matches the same changes as an event anchor.

    Converted anchors on fields that case creation writes lines for set
    ``ignore_creation``: an event anchor never matched the values a case was
    created with, because creating a case records a ``case_created`` event,
    not a change event per field.

    Returns:
        The change anchor, or None when the anchor stays an event anchor
        (see the module docstring).
    """
    if anchor.is_legacy:
        return None
    filters = anchor.filters
    event_type = anchor.event_type
    if field := _FILTERED_FIELD_BY_EVENT_TYPE.get(event_type):
        return _converted(anchor, field, to_values=list(filters.new_values) or None)
    if change := _CHANGE_BY_EVENT_TYPE.get(event_type):
        return _converted(
            anchor,
            change.field,
            from_values=change.from_values,
            to_values=change.to_values,
        )
    if event_type is not CaseEventType.FIELDS_CHANGED or len(filters.field_ids) != 1:
        return None
    field = parse_change_field(f"field:{filters.field_ids[0]}")
    return _converted(anchor, field) if field else None


def anchors_to_store(
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
    *,
    move_done: bool,
    existing: tuple[StoredAnchor, StoredAnchor] | None = None,
) -> tuple[StoredAnchor, StoredAnchor]:
    """The anchors a write through the API, MCP or Git sync stores.

    Args:
        start: The start anchor as written.
        end: The end anchor as written.
        move_done: Whether the move is done, from ``writes_convert_anchors``.
            Once it is, value-change event anchors convert; until then,
            change anchors built as such are rejected.
        existing: The definition's stored anchors, when it exists. A side
            written as it shows, such as a definition read and written back,
            stays as it is stored, converted or not. A change anchor written
            that converts from a stored side's event anchor keeps it too.

    Raises:
        TracecatValidationError: If a change anchor would be paired with a
            legacy event anchor, or a change anchor built as one is written
            before the move is done.
    """
    pair = (
        convert_definition_anchors(start, end)
        if move_done
        else (StoredAnchor(start), StoredAnchor(end))
    )
    if existing is not None:
        pair = (
            _kept_side(pair[0], start, existing[0]),
            _kept_side(pair[1], end, existing[1]),
        )
        if has_legacy_anchor(pair[0].anchor, pair[1].anchor):
            # A kept converted side can't pair with a legacy anchor written
            # next to it: it goes back to the event anchor it came from.
            pair = (as_event_anchor(pair[0]), as_event_anchor(pair[1]))
    ensure_anchors_compatible(pair[0].anchor, pair[1].anchor)
    if not move_done and (pair[0].event is None or pair[1].event is None):
        raise TracecatValidationError(CHANGE_ANCHORS_UNAVAILABLE)
    return pair


def convert_definition_anchors(
    start: CaseDurationAnchor, end: CaseDurationAnchor
) -> tuple[StoredAnchor, StoredAnchor]:
    """Convert a definition's value-change event anchors, as a pair.

    If either anchor is legacy, neither converts, so the pair stays one the
    legacy scan can compute. An anchor that isn't converted is returned as
    the same object.
    """
    if has_legacy_anchor(start, end):
        return StoredAnchor(start), StoredAnchor(end)
    return _converted_side(start), _converted_side(end)


def convert_stored_definition(
    entity: CaseDurationDefinition,
    *,
    skip_event_types: Collection[CaseEventType] = (),
) -> bool:
    """Store a definition's value-change event anchors as change anchors,
    next to the event anchors, which stay as they are.

    Used by the one-off move of stored definitions.

    Args:
        skip_event_types: Event types whose anchors stay event anchors: the
            backfill couldn't parse some of their events, so those have no
            change lines a converted anchor could match. A definition with
            a side on one of them isn't converted at all.

    Returns:
        Whether either anchor changed.

    Raises:
        ValueError: If the stored definition can't be read.
    """
    stored = read_stored_anchors(entity)
    converted = convert_definition_anchors(stored[0].anchor, stored[1].anchor)
    if any(
        after.converted_from is not None
        and after.converted_from.event_type in skip_event_types
        for after in converted
    ):
        return False
    changed = False
    for side, after in (("start", converted[0]), ("end", converted[1])):
        # Only a stored event anchor that converted now needs writing; a side
        # already a change anchor, or that stays an event anchor, is left.
        if after.converted_from is not None:
            write_anchor(entity, after, side)
            changed = True
    return changed


def ensure_anchors_compatible(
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


def _converted_side(anchor: CaseDurationAnchor) -> StoredAnchor:
    if isinstance(anchor, CaseDurationEventAnchor):
        if (change := to_change_anchor(anchor)) is not None:
            return StoredAnchor(change, converted_from=anchor)
    return StoredAnchor(anchor)


def _kept_side(
    converted: StoredAnchor, written: CaseDurationAnchor, existing: StoredAnchor
) -> StoredAnchor:
    """The side to store for a write to an existing definition."""
    if is_stored_as(written, existing):
        return existing
    return _keep_conversion_source(converted, existing.event)


def _keep_conversion_source(
    stored: StoredAnchor, event: CaseDurationEventAnchor | None
) -> StoredAnchor:
    """Keep the stored event anchor a written change anchor converts from."""
    if (
        stored.converted_from is None
        and isinstance(stored.anchor, CaseDurationChangeAnchor)
        and event is not None
        and to_change_anchor(event) == stored.anchor
    ):
        return StoredAnchor(stored.anchor, converted_from=event)
    return stored


def _converted(
    anchor: CaseDurationEventAnchor,
    field: ChangeField,
    *,
    from_values: list[ChangeValue] | None = None,
    to_values: list[ChangeValue] | None = None,
) -> CaseDurationChangeAnchor:
    return CaseDurationChangeAnchor(
        field=format_change_field(field),
        from_values=from_values,
        to_values=to_values,
        ignore_creation=has_creation_lines(field),
        selection=anchor.selection,
    )
