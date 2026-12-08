"""Turn event anchors on value changes into the equivalent change anchors.

Phase 2 of case durations matches value changes (status, priority, tags, ...)
on change lines rather than case events. Event anchors stay only for
occurrences that change no field, such as a case being created or viewed.
This module maps each value-change event anchor onto its change anchor, for
definitions written through the API and Git sync and for the one-off move of
stored definitions.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.cases.durations.schemas import (
    CaseDurationAnchor,
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
)
from tracecat.cases.enums import CaseEventType, CaseStatus
from tracecat.db.models import CaseTag

_FIXED_FIELD_BY_EVENT_TYPE: Mapping[CaseEventType, str] = {
    CaseEventType.STATUS_CHANGED: "status",
    CaseEventType.PRIORITY_CHANGED: "priority",
    CaseEventType.SEVERITY_CHANGED: "severity",
    CaseEventType.ASSIGNEE_CHANGED: "assignee",
    CaseEventType.CASE_UPDATED: "summary",
}
"""Event types that change one fixed field, filtered by its new value."""


def tag_refs_to_resolve(anchors: Iterable[CaseDurationAnchor]) -> set[str]:
    """The tag refs that converting ``anchors`` needs resolved to IDs."""
    return {
        ref
        for anchor in anchors
        if isinstance(anchor, CaseDurationEventAnchor)
        and anchor.event_type in (CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED)
        for ref in anchor.filters.tag_refs
    }


async def load_tag_ids_by_ref(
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


def to_change_anchor(
    anchor: CaseDurationEventAnchor, *, tag_ids_by_ref: Mapping[str, uuid.UUID]
) -> CaseDurationChangeAnchor | None:
    """The change anchor that matches the same changes as an event anchor.

    Converted anchors set ``ignore_creation``: an event anchor never matched
    the values a case was created with, because creating a case records a
    ``case_created`` event, not a change event per field.

    Args:
        anchor: The event anchor to convert.
        tag_ids_by_ref: The workspace's tag IDs, for tag anchors (lines are
            keyed by tag ID; anchors named tags by ref).

    Returns:
        The change anchor, or None when the anchor stays an event anchor: an
        occurrence (case created or viewed, comments, ...), a legacy anchor
        with filters or a timestamp path SQL can't match, or a filter that
        names more than one field or an unknown tag.
    """
    if anchor._has_unsupported_filters or anchor._timestamp_path != "created_at":
        return None
    filters = anchor.filters
    to_values: list[str] | None = filters.new_values or None
    match anchor.event_type:
        case event_type if event_type in _FIXED_FIELD_BY_EVENT_TYPE:
            field = _FIXED_FIELD_BY_EVENT_TYPE[event_type]
            return _converted(anchor, field, to_values=to_values)
        case CaseEventType.CASE_CLOSED:
            return _converted(anchor, "status", to_values=[CaseStatus.CLOSED.value])
        case CaseEventType.CASE_REOPENED:
            # Reopening is leaving closed; leaving resolved is a status change.
            return _converted(anchor, "status", from_values=[CaseStatus.CLOSED.value])
        case CaseEventType.TAG_ADDED | CaseEventType.TAG_REMOVED:
            if len(filters.tag_refs) != 1:
                return None
            if (tag_id := tag_ids_by_ref.get(filters.tag_refs[0])) is None:
                return None
            added = anchor.event_type is CaseEventType.TAG_ADDED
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
                to_values=filters.dropdown_option_ids or None,
            )
        case _:
            return None


async def convert_anchors(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    anchors: Iterable[CaseDurationAnchor],
) -> list[CaseDurationAnchor]:
    """Convert each value-change event anchor; keep every other anchor."""
    anchors = list(anchors)
    tag_ids_by_ref = await load_tag_ids_by_ref(
        session, workspace_id, tag_refs_to_resolve(anchors)
    )
    converted: list[CaseDurationAnchor] = []
    for anchor in anchors:
        if isinstance(anchor, CaseDurationEventAnchor) and (
            change := to_change_anchor(anchor, tag_ids_by_ref=tag_ids_by_ref)
        ):
            converted.append(change)
        else:
            converted.append(anchor)
    return converted


def _converted(
    anchor: CaseDurationEventAnchor,
    field: str,
    *,
    from_values: list[str] | None = None,
    to_values: list[str] | list[bool] | None = None,
) -> CaseDurationChangeAnchor | None:
    try:
        return CaseDurationChangeAnchor(
            field=field,
            from_values=list(from_values) if from_values else None,
            to_values=list(to_values) if to_values else None,
            ignore_creation=True,
            selection=anchor.selection,
        )
    except ValueError:
        # A field ref or ID a change anchor can't name, such as a custom
        # field ref with characters outside [A-Za-z0-9_].
        return None
