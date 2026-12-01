"""API models shared by saved views of workflow runs and agent sessions."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

MAX_VIEW_COLUMNS = 100
MAX_VIEW_COLUMN_LENGTH = 200
MAX_VIEW_PIN_POSITION = 10_000
"""Keeps pin positions, and the next one after them, inside a 32-bit column."""

type ViewKind = Literal["builtin", "custom"]
type ViewSort = Literal["asc", "desc"]


class ViewVisibility(StrEnum):
    """Who can see a saved view."""

    PERSONAL = "personal"
    WORKSPACE = "workspace"


def _strip_name(name: str) -> str:
    stripped = name.strip()
    if not stripped:
        raise ValueError("View name cannot be blank")
    return stripped


def _validate_columns(columns: list[str]) -> list[str]:
    if any(not column or len(column) > MAX_VIEW_COLUMN_LENGTH for column in columns):
        raise ValueError(f"Column IDs must be 1 to {MAX_VIEW_COLUMN_LENGTH} characters")
    return list(dict.fromkeys(columns))


type ViewName = Annotated[
    str, Field(min_length=1, max_length=255), AfterValidator(_strip_name)
]
type ViewColumns = Annotated[
    list[str],
    Field(max_length=MAX_VIEW_COLUMNS),
    AfterValidator(_validate_columns),
]
"""Column IDs owned by the UI; validated for size only."""


class ViewRead[QueryT: BaseModel, OrderT: str](BaseModel):
    """A saved or built-in view, as seen by the requesting user."""

    id: str = Field(description="A UUID for saved views, or a built-in view ID.")
    kind: ViewKind
    name: str
    visibility: ViewVisibility
    owner_id: UUID | None = Field(default=None)
    query: QueryT
    order_by: OrderT | None = Field(default=None)
    sort: ViewSort | None = Field(default=None)
    columns: list[str] | None = Field(default=None)
    can_edit: bool = Field(
        description="Whether the requesting user may rename, change, or delete it."
    )
    pinned: bool = Field(default=False)
    pin_position: int | None = Field(default=None)
    created_at: datetime | None = Field(default=None)
    updated_at: datetime | None = Field(default=None)


class ViewPinUpdate(BaseModel):
    """Where to put a pinned view in the sidebar."""

    model_config = ConfigDict(extra="forbid")

    position: int | None = Field(
        default=None,
        ge=0,
        le=MAX_VIEW_PIN_POSITION,
        description="Sidebar position. Omit to add the view at the end.",
    )


class RelativeTimeFilter(BaseModel):
    """A time window: a relative preset the UI resolves, or fixed bounds."""

    model_config = ConfigDict(extra="forbid")

    preset: str | None = Field(
        default=None,
        max_length=32,
        description="A relative window owned by the UI, such as `1d` or `1w`.",
    )
    start: datetime | None = Field(default=None)
    end: datetime | None = Field(default=None)
