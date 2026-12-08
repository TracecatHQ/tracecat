"""SQL that finds an anchor's match among a case's events or change lines.

Each builder returns the ``SELECT`` for one anchor and one case, which
``CaseDurationService`` runs as a ``LATERAL`` subquery per case of a batch.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, assert_never

from sqlalchemy import (
    bindparam,
    column,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    tuple_,
)
from sqlalchemy import case as sql_case
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement

from tracecat.cases.change_fields import (
    CustomField,
    DropdownField,
    FixedField,
    TagField,
    TaskAttributeField,
    WildcardField,
    parse_change_field,
)
from tracecat.cases.durations.schemas import (
    CaseDurationActorFilter,
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationChangeVia,
    CaseDurationEventAnchor,
    ChangeValue,
)
from tracecat.cases.enums import CaseEventType
from tracecat.db.models import CaseEvent, CaseEventChange, ChangeSet


def anchor_event_types(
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


def _sql_field_key_condition(
    field_key: InstrumentedAttribute[str], field: str
) -> ColumnElement[bool]:
    """Match a change anchor's field to line keys, expanding wildcards.

    ``task:*:status`` matches ``task:<id>:status`` for every task, and
    ``attachment:*`` matches every ``attachment:<id>`` key.
    """
    match parse_change_field(field):
        case TaskAttributeField(attribute):
            escaped = attribute.replace("_", r"\_")
            return field_key.like(f"task:%:{escaped}", escape="\\")
        case WildcardField(item):
            return field_key.startswith(f"{item}:", autoescape=True)
        case FixedField() | CustomField() | TagField() | DropdownField():
            return field_key == field
        case None:
            raise ValueError(f"Unsupported change anchor field: {field}")
        case unexpected:
            assert_never(unexpected)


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


def event_match(
    workspace_id: uuid.UUID,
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
            CaseEvent.workspace_id == workspace_id,
            CaseEvent.case_id == case_id,
            _sql_event_type_condition(anchor),
            CaseEvent.created_at >= lower_bound,
            *_build_sql_filter_conditions(anchor),
        )
        .order_by(*_sql_anchor_order_by(anchor))
        .limit(1)
    )


def change_match(
    workspace_id: uuid.UUID,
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
        line.workspace_id == workspace_id,
        line.case_id == case_id,
        _sql_field_key_condition(line.field_key, anchor.field),
    ]
    if anchor.to_values is not None:
        conditions.append(_sql_value_in(line.new_value, anchor.to_values))
    if anchor.from_values is not None:
        previous = aliased(CaseEventChange, name="previous_line")
        earlier_lines = (
            select(previous.new_value)
            .where(
                previous.workspace_id == workspace_id,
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
        conditions.extend(_actor_conditions(workspace_id, anchor.actor, line))
    if anchor.ignore_creation:
        # Lines a case or task is created with belong to its created event.
        conditions.append(
            CaseEvent.type.notin_(
                (CaseEventType.CASE_CREATED, CaseEventType.TASK_CREATED)
            )
        )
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
        .where(
            *conditions,
            CaseEvent.workspace_id == workspace_id,
            # Bound by the event's time, which matches report, as event
            # anchors are.
            CaseEvent.created_at >= lower_bound,
        )
        .order_by(*order_by)
        .limit(1)
    )


def _actor_conditions(
    workspace_id: uuid.UUID,
    actor: CaseDurationActorFilter,
    line: type[CaseEventChange],
) -> list[ColumnElement[bool]]:
    """Conditions on the line and its change set for an actor filter."""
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
        named = [v.value for v in actor.via if v is not CaseDurationChangeVia.DIRECT]
        if named:
            via_conditions.append(ChangeSet.via.in_(named))
        if CaseDurationChangeVia.DIRECT in actor.via:
            via_conditions.append(ChangeSet.via.is_(None))
        change_set_conditions.append(or_(*via_conditions))
    if change_set_conditions:
        conditions.append(
            exists().where(
                ChangeSet.id == line.change_set_id,
                ChangeSet.workspace_id == workspace_id,
                *change_set_conditions,
            )
        )
    return conditions


def _sql_event_type_condition(anchor: CaseDurationEventAnchor) -> ColumnElement[bool]:
    event_types = anchor_event_types(anchor)
    if len(event_types) == 1:
        return CaseEvent.type == event_types[0]
    return CaseEvent.type.in_(event_types)


def _sql_anchor_order_by(
    anchor: CaseDurationEventAnchor,
) -> tuple[ColumnElement[Any], ColumnElement[Any]]:
    return (
        (CaseEvent.created_at.desc(), CaseEvent.surrogate_id.desc())
        if anchor.selection is CaseDurationAnchorSelection.LAST
        else (CaseEvent.created_at.asc(), CaseEvent.surrogate_id.asc())
    )


def _build_sql_filter_conditions(
    anchor: CaseDurationEventAnchor,
) -> list[ColumnElement[bool]]:
    filters = anchor.filters
    conditions: list[ColumnElement[bool]] = []
    if filters.new_values:
        conditions.append(
            _build_jsonb_list_filter(CaseEvent.data["new"], filters.new_values)
        )
    if filters.tag_refs:
        conditions.append(
            _build_jsonb_list_filter(CaseEvent.data["tag_ref"], filters.tag_refs)
        )
    if filters.field_ids:
        conditions.append(_build_jsonb_change_field_filter(filters.field_ids))
    if filters.dropdown_definition_id is not None:
        conditions.append(
            CaseEvent.data["definition_id"]
            == _jsonb_bindparam(filters.dropdown_definition_id)
        )
    if filters.dropdown_option_ids:
        conditions.append(
            _build_jsonb_list_filter(
                CaseEvent.data["new_option_id"], filters.dropdown_option_ids
            )
        )
    return conditions


def _build_jsonb_list_filter(
    value_expr: ColumnElement[Any], expected: list[Any]
) -> ColumnElement[bool]:
    if not expected:
        return false()

    scalar_expected = [_jsonb_bindparam(item) for item in expected if item is not None]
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
        .where(elem.c.value.in_([_jsonb_bindparam(item) for item in expected]))
        .correlate(CaseEvent)
        .exists()
    )
    return or_(scalar_matches, array_matches)


def _build_jsonb_change_field_filter(field_ids: list[str]) -> ColumnElement[bool]:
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
                [_jsonb_bindparam(field_id) for field_id in field_ids]
            )
        )
        .correlate(CaseEvent)
        .exists()
    )


def _jsonb_bindparam(value: Any) -> ColumnElement[Any]:
    return bindparam(None, value, type_=JSONB)
