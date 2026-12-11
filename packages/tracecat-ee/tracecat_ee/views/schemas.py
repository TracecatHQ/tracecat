"""Request models shared by saved views of workflow runs and agent sessions."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tracecat.views.schemas import ViewColumns, ViewName, ViewSort, ViewVisibility


class ViewCreate[QueryT: BaseModel, OrderT: str](BaseModel):
    """Save the current filters as a named view."""

    model_config = ConfigDict(extra="forbid")

    name: ViewName
    visibility: ViewVisibility = Field(default=ViewVisibility.PERSONAL)
    query: QueryT
    order_by: OrderT | None = Field(default=None)
    sort: ViewSort | None = Field(default=None)
    columns: ViewColumns | None = Field(default=None)

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        """A direction only applies to the view's own saved order."""
        if self.sort is not None and self.order_by is None:
            raise ValueError("sort requires order_by")
        return self


class ViewUpdate[QueryT: BaseModel, OrderT: str](BaseModel):
    """Change a saved view. Omitted fields stay as they are.

    ``order_by``, ``sort``, and ``columns`` accept ``null`` to clear them.
    """

    model_config = ConfigDict(extra="forbid")

    name: ViewName | None = Field(default=None)
    visibility: ViewVisibility | None = Field(default=None)
    query: QueryT | None = Field(default=None)
    order_by: OrderT | None = Field(default=None)
    sort: ViewSort | None = Field(default=None)
    columns: ViewColumns | None = Field(default=None)

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> Self:
        """``name``, ``visibility``, and ``query`` can change but not be cleared."""
        sent = self.model_fields_set
        for field in ("name", "visibility", "query"):
            # Field names are a fixed tuple, checked against the model above.
            if field in sent and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self
