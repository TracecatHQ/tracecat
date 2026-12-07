"""Read a table row's history: its ``table_row_change`` lines, newest first."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.schemas import UserRead
from tracecat.auth.types import Role
from tracecat.authz.controls import require_scope
from tracecat.change_sets.enums import ChangeActorType
from tracecat.change_sets.schemas import ChangeSetRead
from tracecat.change_sets.service import ChangeSetService, read_change_set
from tracecat.db.models import ChangeSet, TableRowChange, User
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
            row_factory=_line_with_change_set,
        )
        names = await self.change_sets.display_names(
            change_set for _, change_set in result.items if change_set is not None
        )
        items = [
            TableRowChangeRead(
                id=line.id,
                operation=line.operation,
                old=line.old,
                new=line.new,
                created_at=line.created_at,
                actor=(
                    read_change_set(change_set, names)
                    if change_set is not None
                    else None
                ),
            )
            for line, change_set in result.items
        ]
        return TableRowHistoryRead(
            items=items,
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
            users=await self._users(item.actor for item in items),
        )

    async def _users(self, actors: Iterable[ChangeSetRead | None]) -> list[UserRead]:
        """The people the actors name: users who acted, and people agents acted for."""
        user_ids: set[uuid.UUID] = set()
        for actor in actors:
            if actor is None:
                continue
            if actor.actor_type == ChangeActorType.USER and actor.actor_id:
                user_ids.add(actor.actor_id)
            if actor.on_behalf_of_user_id is not None:
                user_ids.add(actor.on_behalf_of_user_id)
        if not user_ids:
            return []
        # Same query as the case feed's (tracecat.cases.events).
        users = await self.session.scalars(
            select(User).where(User.__table__.c.id.in_(user_ids))
        )
        return [UserRead.model_validate(user, from_attributes=True) for user in users]


def _line_with_change_set(
    values: tuple[object, ...],
) -> tuple[TableRowChange, ChangeSet | None]:
    line, change_set = values
    assert isinstance(line, TableRowChange)
    assert change_set is None or isinstance(change_set, ChangeSet)
    return line, change_set
