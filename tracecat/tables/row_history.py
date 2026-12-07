"""Read a table row's history: its ``table_row_change`` lines, newest first."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.change_sets.service import (
    ChangeSetService,
    is_automated,
    with_change_set,
)
from tracecat.change_sets.values import stub_unserializable_cells
from tracecat.db.models import ChangeSet, TableRowChange
from tracecat.pagination import PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.tables.schemas import TableRowChangeRead, TableRowHistoryRead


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
            table_id, row_id, [line for line, _ in result.items]
        )
        actors = await self.change_sets.named_actors(
            [
                *(change_set for _, change_set in result.items if change_set),
                *overriders.values(),
            ]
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
                        actors[overrider.id]
                        if (overrider := overriders.get(line.id)) is not None
                        else None
                    ),
                )
                for line, change_set in result.items
            ],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
            users=users,
        )

    async def _overriders(
        self,
        table_id: uuid.UUID,
        row_id: uuid.UUID,
        lines: Sequence[TableRowChange],
    ) -> dict[uuid.UUID, ChangeSet]:
        """The first person to override each automated line, by line ID."""
        overridden_ids = [line.id for line in lines]
        if not overridden_ids:
            return {}
        overridden = aliased(TableRowChange)
        overridden_change_set = aliased(ChangeSet)
        rows = await self.session.execute(
            select(TableRowChange.supersedes_change_id, ChangeSet)
            .join(
                ChangeSet,
                (ChangeSet.id == TableRowChange.change_set_id)
                & (ChangeSet.workspace_id == TableRowChange.workspace_id),
            )
            .join(
                overridden,
                (overridden.id == TableRowChange.supersedes_change_id)
                & (overridden.table_id == TableRowChange.table_id),
            )
            .join(
                overridden_change_set,
                (overridden_change_set.id == overridden.change_set_id)
                & (overridden_change_set.workspace_id == overridden.workspace_id),
            )
            .where(
                TableRowChange.workspace_id == self.workspace_id,
                TableRowChange.table_id == table_id,
                TableRowChange.row_id == row_id,
                TableRowChange.supersedes_change_id.in_(overridden_ids),
                is_automated(overridden_change_set),
            )
            .order_by(TableRowChange.created_at, TableRowChange.id)
        )
        overriders: dict[uuid.UUID, ChangeSet] = {}
        for overridden_id, change_set in rows.tuples():
            if overridden_id is not None:
                overriders.setdefault(overridden_id, change_set)
        return overriders
