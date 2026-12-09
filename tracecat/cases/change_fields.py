"""The fields a case duration change anchor can name, and their line keys.

A change anchor's ``field`` matches ``case_event_change.field_key``. Some
fields name one key, such as ``status`` or ``tag:<id>``; wildcards name every
key of a kind, such as ``task:*:status`` for each task's status. The keys
themselves are written by ``tracecat.cases.change_lines``.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Literal, assert_never

from tracecat.cases.constants import (
    CREATED_LINE_FIXED_FIELDS,
    FIXED_CHANGE_FIELDS,
    TASK_CHANGE_ATTRIBUTES,
    TASK_CREATED_LINE_ATTRIBUTES,
)

type WildcardItem = Literal["attachment", "row", "sub_case"]

_CUSTOM_FIELD_REF = re.compile(r"[A-Za-z0-9_]+")


@dataclass(frozen=True, slots=True)
class FixedField:
    """A case field with one key, named after it: ``status``, ``priority``, ..."""

    name: str


@dataclass(frozen=True, slots=True)
class CustomField:
    """A custom field, ``field:<ref>``."""

    ref: str


@dataclass(frozen=True, slots=True)
class TagField:
    """Whether a tag is on the case, ``tag:<tag_id>``."""

    tag_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class DropdownField:
    """A dropdown's option ID, ``dropdown:<definition_id>``."""

    definition_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class TaskAttributeField:
    """One attribute of any task, ``task:*:<attribute>``."""

    attribute: str


@dataclass(frozen=True, slots=True)
class WildcardField:
    """Any attachment, linked row or sub-case: ``attachment:*`` and so on."""

    item: WildcardItem


type ChangeField = (
    FixedField
    | CustomField
    | TagField
    | DropdownField
    | TaskAttributeField
    | WildcardField
)

WILDCARD_ITEMS: tuple[WildcardItem, ...] = ("attachment", "row", "sub_case")
"""The kinds of item a wildcard field names, as ``<item>:*``."""


def parse_change_field(field: str) -> ChangeField | None:
    """The field a change anchor's ``field`` string names, or None if none."""
    if field in FIXED_CHANGE_FIELDS:
        return FixedField(field)
    kind, _, rest = field.partition(":")
    match kind:
        case "field" if _CUSTOM_FIELD_REF.fullmatch(rest):
            return CustomField(rest)
        case "tag":
            return TagField(tag_id) if (tag_id := _uuid(rest)) else None
        case "dropdown":
            return (
                DropdownField(definition_id) if (definition_id := _uuid(rest)) else None
            )
        case "task" if rest.startswith("*:"):
            attribute = rest.removeprefix("*:")
            return (
                TaskAttributeField(attribute)
                if attribute in TASK_CHANGE_ATTRIBUTES
                else None
            )
        case _:
            for item in WILDCARD_ITEMS:
                if kind == item and rest == "*":
                    return WildcardField(item)
            return None


def format_change_field(field: ChangeField) -> str:
    """A change anchor's ``field`` string."""
    match field:
        case FixedField(name):
            return name
        case CustomField(ref):
            return f"field:{ref}"
        case TagField(tag_id):
            return f"tag:{tag_id}"
        case DropdownField(definition_id):
            return f"dropdown:{definition_id}"
        case TaskAttributeField(attribute):
            return f"task:*:{attribute}"
        case WildcardField(item):
            return f"{item}:*"
        case _:
            assert_never(field)


def has_creation_lines(field: ChangeField) -> bool:
    """Whether creating a case, or a task, can write a change line for
    ``field``: the values the case or task was created with."""
    match field:
        case FixedField(name):
            return name in CREATED_LINE_FIXED_FIELDS
        case CustomField():
            return True
        case TaskAttributeField(attribute):
            return attribute in TASK_CREATED_LINE_ATTRIBUTES
        case TagField() | DropdownField() | WildcardField():
            return False
        case _:
            assert_never(field)


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None
