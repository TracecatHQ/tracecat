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
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
    ChangeValue,
    field_has_creation_lines,
    is_change_field,
)
from tracecat.cases.durations.storage import read_anchors, write_anchor
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.db.models import CaseDurationDefinition, CaseTag
from tracecat.exceptions import TracecatValidationError


@dataclass(frozen=True, slots=True)
class _Change:
    """How one event type maps onto a change anchor without filters."""

    field: str
    from_values: list[ChangeValue] | None = None
    to_values: list[ChangeValue] | None = None


_FILTERED_FIELD_BY_EVENT_TYPE: Mapping[CaseEventType, str] = {
    CaseEventType.STATUS_CHANGED: "status",
    CaseEventType.PRIORITY_CHANGED: "priority",
    CaseEventType.SEVERITY_CHANGED: "severity",
}
"""Event types on one fixed field whose filter names its new values."""

_CHANGE_BY_EVENT_TYPE: Mapping[CaseEventType, _Change] = {
    CaseEventType.CASE_CLOSED: _Change("status", to_values=[CaseStatus.CLOSED.value]),
    # Reopening is leaving closed; leaving resolved is a status change.
    CaseEventType.CASE_REOPENED: _Change(
        "status", from_values=[CaseStatus.CLOSED.value]
    ),
    CaseEventType.ASSIGNEE_CHANGED: _Change("assignee"),
    CaseEventType.CASE_UPDATED: _Change("summary"),
    CaseEventType.VERDICT_CHANGED: _Change("verdict"),
    CaseEventType.PARENT_CHANGED: _Change("parent"),
    CaseEventType.SUB_CASES_ADDED: _Change("sub_case:*", to_values=[True]),
    CaseEventType.SUB_CASES_REMOVED: _Change("sub_case:*", to_values=[False]),
    CaseEventType.TABLE_ROW_LINKED: _Change("row:*", to_values=[True]),
    CaseEventType.TABLE_ROW_UNLINKED: _Change("row:*", to_values=[False]),
    CaseEventType.ATTACHMENT_CREATED: _Change("attachment:*", from_values=[None]),
    CaseEventType.ATTACHMENT_DELETED: _Change("attachment:*", to_values=[None]),
    CaseEventType.TASK_STATUS_CHANGED: _Change("task:*:status"),
    CaseEventType.TASK_PRIORITY_CHANGED: _Change("task:*:priority"),
    CaseEventType.TASK_ASSIGNEE_CHANGED: _Change("task:*:assignee"),
    CaseEventType.TASK_WORKFLOW_CHANGED: _Change("task:*:workflow"),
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
            return _converted(anchor, f"tag:{tag_id}", to_values=[added])
        case CaseEventType.FIELDS_CHANGED:
            if len(filters.field_ids) != 1:
                return None
            return _converted(anchor, f"field:{filters.field_ids[0]}")
        case CaseEventType.DROPDOWN_VALUE_CHANGED:
            if filters.dropdown_definition_id is None:
                return None
            return _converted(
                anchor,
                f"dropdown:{filters.dropdown_definition_id}",
                to_values=list(filters.dropdown_option_ids) or None,
            )
        case _:
            return None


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
    if any(_is_legacy(anchor) for anchor in pair):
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
    if has_change and any(_is_legacy(anchor) for anchor in pair):
        raise TracecatValidationError(
            "A change anchor can't be paired with a legacy event anchor. "
            "Redefine both anchors."
        )


def _is_legacy(anchor: CaseDurationAnchor) -> bool:
    return isinstance(anchor, CaseDurationEventAnchor) and anchor.is_legacy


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
    field: str,
    *,
    from_values: list[ChangeValue] | None = None,
    to_values: list[ChangeValue] | None = None,
) -> CaseDurationChangeAnchor | None:
    # A custom field ref or dropdown ID a change anchor can't name stays an
    # event anchor.
    if not is_change_field(field):
        return None
    return CaseDurationChangeAnchor(
        field=field,
        from_values=from_values,
        to_values=to_values,
        ignore_creation=field_has_creation_lines(field),
        selection=anchor.selection,
    )
