"""Turn event anchors on value changes into the equivalent change anchors.

Phase 2 of case durations matches value changes (status, priority, tags, ...)
on change lines rather than case events. This module maps each value-change
event anchor onto the change anchor that matches the same changes, for
definitions written through the API, MCP and Git sync and for the one-off
move of stored definitions.

These stay event anchors:

- Occurrences that change no field: case created, viewed or deleted, and
  comments and replies.
- Description and payload changes, and task created, deleted or updated:
  older events of these types have no change lines to match.
- Filters that name more than one tag or custom field, or an unknown tag.
- Both anchors of a definition with a legacy anchor (see
  ``CaseDurationEventAnchor.is_legacy``): legacy anchors are matched by a
  Python scan of case events, which can't evaluate a change anchor, so the
  pair stays as it is.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.change_fields import (
    ChangeField,
    FixedField,
    TagField,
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
    is_legacy_anchor,
)
from tracecat.cases.durations.storage import read_anchors, write_anchor
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.db.models import CaseDurationDefinition, CaseTag, PlatformSetting
from tracecat.exceptions import TracecatValidationError

MOVE_DONE_SETTING_KEY = "case_durations.change_anchor_move.v1"
"""Platform setting written when every stored definition has moved, after
change lines were backfilled for old case events."""


async def move_is_done(session: AsyncSession) -> bool:
    """Whether stored definitions moved to change anchors.

    Until then, old case events may have no change lines, so writes keep event
    anchors as given and the move converts them later.
    """
    return (
        await session.scalar(
            select(PlatformSetting.id).where(
                PlatformSetting.key == MOVE_DONE_SETTING_KEY
            )
        )
    ) is not None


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
    anchor: CaseDurationEventAnchor, *, tag_ids_by_ref: Mapping[str, uuid.UUID]
) -> CaseDurationChangeAnchor | None:
    """The change anchor that matches the same changes as an event anchor.

    Converted anchors on fields that case creation writes lines for set
    ``ignore_creation``: an event anchor never matched the values a case was
    created with, because creating a case records a ``case_created`` event,
    not a change event per field.

    Args:
        anchor: The event anchor to convert.
        tag_ids_by_ref: The workspace's tag IDs, for tag anchors (lines are
            keyed by tag ID; anchors named tags by ref).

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
    match event_type:
        case CaseEventType.TAG_ADDED | CaseEventType.TAG_REMOVED:
            if len(filters.tag_refs) != 1:
                return None
            if (tag_id := tag_ids_by_ref.get(filters.tag_refs[0])) is None:
                return None
            added = event_type is CaseEventType.TAG_ADDED
            return _converted(anchor, TagField(tag_id), to_values=[added])
        case CaseEventType.FIELDS_CHANGED:
            if len(filters.field_ids) != 1:
                return None
            field = parse_change_field(f"field:{filters.field_ids[0]}")
            return _converted(anchor, field) if field else None
        case CaseEventType.DROPDOWN_VALUE_CHANGED:
            if filters.dropdown_definition_id is None:
                return None
            field = parse_change_field(f"dropdown:{filters.dropdown_definition_id}")
            if field is None:
                return None
            return _converted(
                anchor, field, to_values=list(filters.dropdown_option_ids) or None
            )
        case _:
            return None


async def anchors_to_store(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """The anchors a write through the API, MCP or Git sync stores: converted
    once the move is done, as given before it.

    Raises:
        TracecatValidationError: If a change anchor would be paired with a
            legacy event anchor.
    """
    if await move_is_done(session):
        start, end = await convert_definition_anchors(session, workspace_id, start, end)
    ensure_anchors_compatible(start, end)
    return start, end


async def convert_definition_anchors(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    start: CaseDurationAnchor,
    end: CaseDurationAnchor,
) -> tuple[CaseDurationAnchor, CaseDurationAnchor]:
    """Convert a definition's value-change event anchors, as a pair.

    If either anchor is legacy, neither converts, so the pair stays one the
    legacy scan can compute.
    """
    pair = (start, end)
    if any(is_legacy_anchor(anchor) for anchor in pair):
        return pair
    tag_ids_by_ref = await _load_tag_ids_by_ref(
        session,
        workspace_id,
        {
            ref
            for anchor in pair
            if isinstance(anchor, CaseDurationEventAnchor)
            and anchor.event_type
            in (CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED)
            for ref in anchor.filters.tag_refs
        },
    )
    converted = [
        (
            to_change_anchor(anchor, tag_ids_by_ref=tag_ids_by_ref) or anchor
            if isinstance(anchor, CaseDurationEventAnchor)
            else anchor
        )
        for anchor in pair
    ]
    return converted[0], converted[1]


async def convert_stored_definition(
    session: AsyncSession, entity: CaseDurationDefinition
) -> bool:
    """Store a definition's value-change event anchors as change anchors.

    Used for definitions written without the service (Git sync imports) and
    for the one-off move of stored definitions.

    Returns:
        Whether either anchor changed.
    """
    stored = read_anchors(entity)
    start, end = await convert_definition_anchors(session, entity.workspace_id, *stored)
    changed = False
    if start is not stored[0]:
        write_anchor(entity, start, "start")
        changed = True
    if end is not stored[1]:
        write_anchor(entity, end, "end")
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
    pair = (start, end)
    has_change = any(isinstance(anchor, CaseDurationChangeAnchor) for anchor in pair)
    if has_change and any(is_legacy_anchor(anchor) for anchor in pair):
        raise TracecatValidationError(
            "A change anchor can't be paired with a legacy event anchor. "
            "Redefine both anchors."
        )


async def _load_tag_ids_by_ref(
    session: AsyncSession, workspace_id: uuid.UUID, refs: set[str]
) -> dict[str, uuid.UUID]:
    """Map the workspace's tag refs to tag IDs. Unknown refs are left out."""
    if not refs:
        return {}
    rows = await session.execute(
        select(CaseTag.ref, CaseTag.id).where(
            CaseTag.workspace_id == workspace_id, CaseTag.ref.in_(refs)
        )
    )
    return dict(rows.tuples().all())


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
