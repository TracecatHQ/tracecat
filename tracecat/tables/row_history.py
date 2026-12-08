"""Read a table row's history: its ``table_row_change`` lines.

Lists them newest first, and rebuilds the row as it was at a past moment.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.change_sets.overrides import select_overrides
from tracecat.change_sets.service import ChangeSetService, as_of, with_change_set
from tracecat.change_sets.values import (
    stub_if_unserializable,
    stub_unserializable_cells,
)
from tracecat.db.models import ChangeSet, TableRowChange, TableSchemaEvent
from tracecat.exceptions import TracecatConflictError, TracecatNotFoundError
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.tables.enums import RowChangeOperation, TableSchemaEventType
from tracecat.tables.schemas import (
    TableRowChangeRead,
    TableRowHistoryRead,
    TableRowStateRead,
)


class TableRowHistoryService(BaseWorkspaceService):
    """List the recorded changes of one workspace table row."""

    service_name = "table_row_history"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.change_sets = ChangeSetService(session=self.session, role=self.role)

    @require_scope("table:read")
    async def list_row_history(
        self, table_id: uuid.UUID, row_id: uuid.UUID, page: PageParams
    ) -> TableRowHistoryRead:
        """A page of a row's changes, newest first, each with its actor.

        Reads by ID only, so it also returns the history of a deleted row, and
        of a deleted table's rows, while retention keeps them.

        Args:
            table_id: The table the row is (or was) in.
            row_id: The row.
            page: Page size and cursor.
        """
        statement = (
            select(TableRowChange, ChangeSet)
            .outerjoin(
                ChangeSet,
                (ChangeSet.id == TableRowChange.change_set_id)
                & (ChangeSet.workspace_id == TableRowChange.workspace_id),
            )
            .where(
                TableRowChange.workspace_id == self.workspace_id,
                TableRowChange.table_id == table_id,
                TableRowChange.row_id == row_id,
            )
        )
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(TableRowChange.created_at.desc(), TableRowChange.id.desc()),
            row_factory=with_change_set(TableRowChange),
        )
        overriders = await self._overriders(
            table_id, row_id, [line.id for line, _ in result.items]
        )
        actors = await self.change_sets.named_actors(
            [change_set for _, change_set in result.items if change_set is not None]
        )
        # An overrider may be on another page.
        actors |= await self.change_sets.named_actors_by_id(
            change_set_id
            for change_set_id in overriders.values()
            if change_set_id not in actors
        )
        users = await self.change_sets.users_named(actors.values())
        return TableRowHistoryRead(
            items=[
                TableRowChangeRead(
                    id=line.id,
                    operation=line.operation,
                    old=stub_unserializable_cells(line.old),
                    new=stub_unserializable_cells(line.new),
                    created_at=line.created_at,
                    actor=actors[change_set.id] if change_set is not None else None,
                    overridden_by=(
                        actors.get(overrider_id)
                        if (overrider_id := overriders.get(line.id)) is not None
                        else None
                    ),
                    is_override=line.is_override,
                )
                for line, change_set in result.items
            ],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
            users=users,
        )

    @require_scope("table:read")
    async def row_state_at(
        self, table_id: uuid.UUID, row_id: uuid.UUID, at: datetime | None = None
    ) -> TableRowStateRead:
        """The row as it was at ``at``, from its history.

        Starts from the row's latest insert line up to ``at``, then applies
        each later line in order: an update's new values, or a delete, which
        means the row was gone and holds its last values. ``updated_at`` is
        the time of the last line applied. Reads by ID, so it works for
        deleted rows and rows of deleted tables while retention keeps their
        history.

        Args:
            table_id: The table the row is (or was) in.
            row_id: The row.
            at: The moment; the database's clock now by default, which line
                times come from. A time without a zone is taken as UTC.

        Raises:
            TracecatNotFoundError: The row has no history, or was inserted
                after ``at``.
            TracecatConflictError: The row can't be rebuilt at ``at``: its
                insert isn't in its history (the row predates history,
                history was off for the table, or retention dropped it), or
                its table's columns or history setting changed (or the table
                was deleted) between the insert and ``at``.
        """
        at = await as_of(self.session, at)
        row_lines = select(TableRowChange).where(
            TableRowChange.workspace_id == self.workspace_id,
            TableRowChange.table_id == table_id,
            TableRowChange.row_id == row_id,
        )
        inserted = await self.session.scalar(
            row_lines.where(
                TableRowChange.operation == RowChangeOperation.INSERT,
                TableRowChange.created_at <= at,
            )
            .order_by(TableRowChange.created_at.desc(), TableRowChange.id.desc())
            .limit(1)
        )
        if inserted is None:
            raise await self._missing_insert(row_lines, row_id, at)

        later = await self.session.scalars(
            row_lines.where(
                # Each line is stamped with its statement's start, and a statement
                # writes a row once, so no later line ties with the insert.
                TableRowChange.created_at > inserted.created_at,
                TableRowChange.created_at <= at,
            ).order_by(TableRowChange.created_at, TableRowChange.id)
        )
        row = dict(inserted.new or {})
        last = inserted
        applied = [inserted.id]
        for line in later:
            applied.append(line.id)
            if line.operation == RowChangeOperation.DELETE:
                # The delete holds the whole row as it was, in its columns
                # at the time, so schema changes before it don't matter.
                return TableRowStateRead(
                    table_id=table_id,
                    row_id=row_id,
                    as_of=at,
                    deleted=True,
                    row=_servable(line.old if line.old is not None else row),
                    inserted_at=inserted.created_at,
                    deleted_at=line.created_at,
                    applied_change_ids=applied,
                )
            row.update(line.new or {})
            last = line
        if (
            changed_at := await self._schema_changed(table_id, inserted, at)
        ) is not None:
            raise TracecatConflictError(
                f"Row {row_id} can't be rebuilt at {at.isoformat()}: its "
                f"table's columns or history setting changed at "
                f"{changed_at.isoformat()}, after the row was inserted, so "
                "row history may be missing changes to it."
            )
        # Update lines hold only the columns a write changed, never updated_at.
        row["updated_at"] = last.created_at.isoformat()
        return TableRowStateRead(
            table_id=table_id,
            row_id=row_id,
            as_of=at,
            deleted=False,
            row=_servable(row),
            inserted_at=inserted.created_at,
            applied_change_ids=applied,
        )

    async def _missing_insert(
        self, row_lines: Select[tuple[TableRowChange]], row_id: uuid.UUID, at: datetime
    ) -> TracecatNotFoundError | TracecatConflictError:
        """Why a row has no insert line up to ``at``: inserted later, or not recorded."""
        first = await self.session.scalar(
            row_lines.order_by(TableRowChange.created_at, TableRowChange.id).limit(1)
        )
        if first is None:
            return TracecatNotFoundError(f"Row {row_id} has no recorded history")
        if first.operation == RowChangeOperation.INSERT and first.created_at > at:
            return TracecatNotFoundError(
                f"Row {row_id} did not exist at {at.isoformat()}: it was "
                f"inserted at {first.created_at.isoformat()}."
            )
        return TracecatConflictError(
            f"Row {row_id} can't be rebuilt at {at.isoformat()}: its history "
            f"starts at {first.created_at.isoformat()} without its insert. "
            "The row predates history, history was off for the table, or "
            "retention removed it."
        )

    async def _schema_changed(
        self, table_id: uuid.UUID, inserted: TableRowChange, at: datetime
    ) -> datetime | None:
        """When the table's columns first changed after the row's insert, up to ``at``.

        A column added, dropped, renamed or retyped, or the table deleted:
        each changes what the row holds without a row history line. Turning
        the table's history setting on or off counts too: writes while it was
        off left no lines. Null if none did.
        """
        new_settings = TableSchemaEvent.data["new"]
        return await self.session.scalar(
            select(func.min(TableSchemaEvent.created_at)).where(
                TableSchemaEvent.workspace_id == self.workspace_id,
                TableSchemaEvent.table_id == table_id,
                TableSchemaEvent.created_at > inserted.created_at,
                TableSchemaEvent.created_at <= at,
                or_(
                    TableSchemaEvent.type.in_(
                        [
                            TableSchemaEventType.COLUMN_CREATED,
                            TableSchemaEventType.COLUMN_DELETED,
                            TableSchemaEventType.TABLE_DELETED,
                        ]
                    ),
                    (TableSchemaEvent.type == TableSchemaEventType.COLUMN_UPDATED)
                    & (new_settings.has_key("name") | new_settings.has_key("type")),
                    (TableSchemaEvent.type == TableSchemaEventType.TABLE_UPDATED)
                    & new_settings.has_key("audit_enabled"),
                ),
            )
        )

    async def _overriders(
        self,
        table_id: uuid.UUID,
        row_id: uuid.UUID,
        line_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, uuid.UUID]:
        """The change set of the first person to override each line, by line ID."""
        if not line_ids:
            return {}
        overridden = aliased(TableRowChange)
        rows = await self.session.execute(
            select_overrides(
                self.workspace_id,
                TableRowChange,
                overridden,
                overridden.id,
                TableRowChange.change_set_id,
            )
            .where(
                TableRowChange.table_id == table_id,
                TableRowChange.row_id == row_id,
                overridden.id.in_(line_ids),
            )
            .order_by(TableRowChange.created_at, TableRowChange.id)
        )
        overriders: dict[uuid.UUID, uuid.UUID] = {}
        for overridden_id, change_set_id in rows.tuples():
            if change_set_id is not None:
                overriders.setdefault(overridden_id, change_set_id)
        return overriders


def _servable(row: dict[str, Any]) -> dict[str, Any]:
    """The row with each cell too deeply nested to serialize stubbed."""
    return {column: stub_if_unserializable(value) for column, value in row.items()}
