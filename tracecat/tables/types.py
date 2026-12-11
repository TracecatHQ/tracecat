"""Internal domain types for workspace lookup tables."""

from __future__ import annotations

from typing import Any, TypedDict


class TableSettings(TypedDict, total=False):
    """Mutable settings recorded in table update schema events."""

    name: str
    audit_enabled: bool


class ColumnSettings(TypedDict):
    """A column's settings by name, for diffing an update into schema events."""

    name: str
    type: str
    nullable: bool
    default: Any
    options: list[str] | None
