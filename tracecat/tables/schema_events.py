"""Schema history for tables: one event per change to a table or its columns.

Events are written in the same transaction as the change, with the change
set (who made it, and how) of that transaction. They keep definitions and
old and new settings only, never row values. Dropping a column deletes its
current values, and deleting a table deletes its rows; values already in
row history (``table_row_change``) stay there until retention removes them.
"""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from pydantic_core import to_jsonable_python
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.change_sets.service import ChangeSetService, with_change_set
from tracecat.change_sets.values import cap_value
from tracecat.db.models import ChangeSet, TableColumn, TableSchemaEvent
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.tables.enums import SqlType, TableSchemaEventType
from tracecat.tables.schemas import (
    TableColumnRead,
    TableSchemaChange,
    TableSchemaEventData,
    TableSchemaEventRead,
    TableSchemaEventsRead,
)


def column_definition(column: TableColumn, *, is_index: bool) -> TableColumnRead:
    """A column's definition as schema events store it, with a large default capped."""
    return TableColumnRead(
        id=column.id,
        name=column.name,
        type=SqlType(column.type),
        nullable=column.nullable,
        default=cap_value(column.default),
        is_index=is_index,
        options=column.options,
    )


def changed(
    old: dict[str, Any],
    new: dict[str, Any],
    *,
    column: TableColumn | None = None,
) -> TableSchemaChange | None:
    """The settings whose value changed, or None if none did.

    Settings are keyed by name; the values are whatever JSON the setting
    holds, which is why these are plain dictionaries.

    Args:
        old: Each setting before the change.
        new: Each setting after it.
        column: The column changed, for a column update.
    """
    keys = [key for key in new if old.get(key) != new[key]]
    if not keys:
        return None
    return TableSchemaChange(
        column_id=column.id if column is not None else None,
        column_name=column.name if column is not None else None,
        old={key: cap_value(to_jsonable_python(old.get(key))) for key in keys},
        new={key: cap_value(to_jsonable_python(new[key])) for key in keys},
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
        data: TableSchemaEventData,
    ) -> None:
        """Write one event in the caller's transaction.

        Args:
            table_id: The table changed.
            event_type: What kind of change.
            data: What changed, of the shape ``event_type`` takes.
        """
        change_set_id = await self.change_sets.current_id()
        await self.session.execute(
            sa.insert(TableSchemaEvent).values(
                id=uuid.uuid4(),
                workspace_id=self.workspace_id,
                table_id=table_id,
                type=event_type,
                data=data.model_dump(mode="json"),
                change_set_id=change_set_id,
                # Not now(): events of one transaction keep the order they
                # were written in.
                created_at=sa.func.clock_timestamp(),
            )
        )

    @require_scope("table:read")
    async def list_events(
        self, table_id: uuid.UUID, page: PageParams
    ) -> TableSchemaEventsRead:
        """A page of a table's schema events, newest first, each with its actor.

        Reads by ID only, so it also returns a deleted table's events.

        Args:
            table_id: The table, live or deleted.
            page: Page size and cursor.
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
            row_factory=with_change_set(TableSchemaEvent),
        )
        actors = await self.change_sets.named_actors(
            [change_set for _, change_set in result.items if change_set is not None]
        )
        users = await self.change_sets.users_named(actors.values())
        return TableSchemaEventsRead(
            items=[
                TableSchemaEventRead.model_validate(
                    {
                        "id": event.id,
                        "type": event.type,
                        "data": event.data,
                        "created_at": event.created_at,
                        "actor": (
                            actors[change_set.id] if change_set is not None else None
                        ),
                    }
                )
                for event, change_set in result.items
            ],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
            users=users,
        )
