"""Schema history for tables: one event per change to a table or its columns.

Events are written in the same transaction as the change, with the change
set (who made it, and how) of that transaction. They keep definitions and
old and new settings only, never row values, so a deleted column's values
and a deleted table's rows are gone for good.
"""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from pydantic_core import to_jsonable_python
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.change_sets.service import ChangeSetService, read_change_set
from tracecat.change_sets.values import cap_value
from tracecat.db.models import ChangeSet, TableColumn, TableSchemaEvent
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.tables.enums import SqlType, TableSchemaEventType
from tracecat.tables.schemas import TableColumnRead, TableSchemaEventRead


def column_definition(column: TableColumn, *, is_index: bool) -> dict[str, Any]:
    """A column's definition as schema events store it (a ``TableColumnRead``)."""
    return TableColumnRead(
        id=column.id,
        name=column.name,
        type=SqlType(column.type),
        nullable=column.nullable,
        default=cap_value(column.default),
        is_index=is_index,
        options=column.options,
    ).model_dump(mode="json")


def changed(
    old: dict[str, Any], new: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Keep only the settings whose value changed, as ``(old, new)``.

    Settings are keyed by name; the values are whatever JSON the setting
    holds, which is why these are plain dictionaries.
    """
    keys = [key for key in new if old.get(key) != new[key]]
    return (
        {key: cap_value(to_jsonable_python(old.get(key))) for key in keys},
        {key: cap_value(to_jsonable_python(new[key])) for key in keys},
    )


class TableSchemaEventsService(BaseWorkspaceService):
    """Record and list the schema history of a workspace's tables."""

    service_name = "table_schema_events"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.change_sets = ChangeSetService(session=self.session, role=self.role)

    async def record(
        self,
        table_id: uuid.UUID,
        event_type: TableSchemaEventType,
        data: dict[str, Any],
    ) -> None:
        """Write one event in the caller's transaction.

        Args:
            table_id: The table changed.
            event_type: What kind of change.
            data: JSON for ``event_type``, as ``TableSchemaEventType`` describes.
        """
        change_set_id = await self.change_sets.current_id()
        await self.session.execute(
            sa.insert(TableSchemaEvent).values(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                table_id=table_id,
                type=event_type,
                data=to_jsonable_python(data),
                change_set_id=change_set_id,
                # Not now(): events of one transaction keep the order they
                # were written in.
                created_at=sa.func.clock_timestamp(),
            )
        )

    async def list_events(
        self, table_id: uuid.UUID, page: PageParams
    ) -> CursorPaginatedResponse[TableSchemaEventRead]:
        """A table's schema events, newest first, with their actors.

        Works for deleted tables too: their events are kept.
        """
        statement = (
            sa.select(TableSchemaEvent, ChangeSet)
            .outerjoin(
                ChangeSet,
                (ChangeSet.id == TableSchemaEvent.change_set_id)
                & (ChangeSet.workspace_id == TableSchemaEvent.workspace_id),
            )
            .where(
                TableSchemaEvent.workspace_id == self.workspace_id,
                TableSchemaEvent.table_id == table_id,
            )
        )
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(TableSchemaEvent.created_at.desc(), TableSchemaEvent.id.desc()),
            row_factory=_event_row,
        )
        names = await self.change_sets.display_names(
            change_set for _, change_set in result.items if change_set is not None
        )
        return CursorPaginatedResponse(
            items=[
                TableSchemaEventRead(
                    id=event.id,
                    type=event.type,
                    data=event.data,
                    created_at=event.created_at,
                    actor=(
                        read_change_set(change_set, names)
                        if change_set is not None
                        else None
                    ),
                )
                for event, change_set in result.items
            ],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )


def _event_row(
    values: tuple[object, ...],
) -> tuple[TableSchemaEvent, ChangeSet | None]:
    match values:
        case (TableSchemaEvent() as event, ChangeSet() | None as change_set):
            return event, change_set
        case _:
            raise TypeError("Unexpected table schema event row")
