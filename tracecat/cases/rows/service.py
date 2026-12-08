from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tracecat.auth.types import Role
from tracecat.case_types.store import get_pinned_case_type
from tracecat.cases.event_schemas import (
    TableRowLinkedEvent,
    TableRowUnlinkedEvent,
)
from tracecat.cases.rows.hydration import CaseRowHydrator
from tracecat.cases.rows.schemas import (
    CaseLinkedTableRead,
    CaseTableRowBatchLinkResponse,
    CaseTableRowInsertCreate,
    CaseTableRowLinkCreate,
    CaseTableRowRead,
)
from tracecat.cases.schemas import (
    CaseReadMinimal,
)
from tracecat.cases.service import CaseEventsService, CasesService
from tracecat.db.models import Case, CaseTableRow, Table
from tracecat.exceptions import TracecatNotFoundError
from tracecat.pagination import (
    CursorPaginatedResponse,
    CursorPaginationParams,
    PageParams,
    paginate,
)
from tracecat.service import BaseWorkspaceService
from tracecat.tables.schemas import TableColumnRead
from tracecat.tables.service import TablesService

# Linked-row caps. The case page pages through every row linked to a case, so
# these caps bound how much link data one case can accumulate:
#   - MAX_LINKED_ROWS_PER_TABLE: rows of one table linked to one case.
#   - MAX_TABLES_PER_CASE: distinct tables linked to one case.
#   - MAX_LINKED_ROWS_PER_CASE: links on one case across all tables. It is the
#     product of the other two caps, so it only binds once every table is full.
MAX_LINKED_ROWS_PER_TABLE = 250
MAX_TABLES_PER_CASE = 10
MAX_LINKED_ROWS_PER_CASE = 2_500
# Links read and recorded at a time when a table is deleted.
_LINK_BATCH_SIZE = 1_000


class CaseTableRowsService(BaseWorkspaceService):
    service_name = "case_table_rows"

    def __init__(self, session: AsyncSession, role: Role | None = None):
        super().__init__(session, role)
        self.tables = TablesService(session=self.session, role=self.role)

    async def _get_existing_link(
        self, *, case_id: uuid.UUID, table_id: uuid.UUID, row_id: uuid.UUID
    ) -> CaseTableRow | None:
        stmt = select(CaseTableRow).where(
            CaseTableRow.workspace_id == self.workspace_id,
            CaseTableRow.case_id == case_id,
            CaseTableRow.table_id == table_id,
            CaseTableRow.row_id == row_id,
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def _existing_link_or_raise(
        self,
        *,
        case_id: uuid.UUID,
        table_id: uuid.UUID,
        row_id: uuid.UUID,
        message: str,
    ) -> CaseTableRow:
        """Re-check for a concurrent insert of this link before rejecting it.

        A link that already exists adds nothing to the counts the caps guard, so
        a request that lost the race to create it is still satisfiable.
        """
        existing = await self._get_existing_link(
            case_id=case_id, table_id=table_id, row_id=row_id
        )
        if existing is not None:
            return existing
        raise ValueError(message)

    async def _lock_case(self, case_id: uuid.UUID) -> None:
        """Serialize concurrent link requests for the same case.

        The limit checks below read aggregate state, so without a lock two
        in-flight link requests can both observe pre-insert counts and exceed
        the case limits. The lock is released when this transaction commits or
        rolls back.
        """
        await self.session.execute(
            select(Case.id)
            .where(
                Case.workspace_id == self.workspace_id,
                Case.id == case_id,
            )
            .with_for_update()
        )

    async def _count_links(self, case_id: uuid.UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(CaseTableRow)
            .where(
                CaseTableRow.workspace_id == self.workspace_id,
                CaseTableRow.case_id == case_id,
            )
        )
        return int((await self.session.scalar(stmt)) or 0)

    async def _count_distinct_tables(self, case_id: uuid.UUID) -> int:
        stmt = select(func.count(sa.distinct(CaseTableRow.table_id))).where(
            CaseTableRow.workspace_id == self.workspace_id,
            CaseTableRow.case_id == case_id,
        )
        return int((await self.session.scalar(stmt)) or 0)

    async def _count_table_links(self, case_id: uuid.UUID, table_id: uuid.UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(CaseTableRow)
            .where(
                CaseTableRow.workspace_id == self.workspace_id,
                CaseTableRow.case_id == case_id,
                CaseTableRow.table_id == table_id,
            )
        )
        return int((await self.session.scalar(stmt)) or 0)

    async def _page_links_by_row_id(
        self,
        link_filters: Sequence[sa.ColumnElement[bool]],
        row_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, tuple[uuid.UUID, datetime, datetime]]:
        """Map each row ID to its link's ``(id, created_at, updated_at)``."""
        if not row_ids:
            return {}
        stmt = select(
            CaseTableRow.row_id,
            CaseTableRow.id,
            CaseTableRow.created_at,
            CaseTableRow.updated_at,
        ).where(*link_filters, CaseTableRow.row_id.in_(row_ids))
        result = await self.session.execute(stmt)
        return {
            row_id: (link_id, created_at, updated_at)
            for row_id, link_id, created_at, updated_at in result.tuples().all()
        }

    async def _link_cap_violation(
        self, case_id: uuid.UUID, table_id: uuid.UUID
    ) -> str | None:
        """First cap a new link from this table would break, or None.

        Call under the case lock: the checks read aggregate state, so the counts
        must not move between them and the insert they guard.
        """
        table_links = await self._count_table_links(case_id, table_id)
        if table_links >= MAX_LINKED_ROWS_PER_TABLE:
            return f"A case can link at most {MAX_LINKED_ROWS_PER_TABLE} rows from one table"

        total_links = await self._count_links(case_id)
        if total_links >= MAX_LINKED_ROWS_PER_CASE:
            return f"A case can have at most {MAX_LINKED_ROWS_PER_CASE} linked rows"

        if table_links == 0:
            distinct_tables = await self._count_distinct_tables(case_id)
            if distinct_tables >= MAX_TABLES_PER_CASE:
                return f"A case can link rows from at most {MAX_TABLES_PER_CASE} tables"

        return None

    async def list_rows(
        self,
        *,
        case_id: uuid.UUID,
        limit: int,
        cursor: str | None = None,
        reverse: bool = False,
        include_row_data: bool = True,
        table_id: uuid.UUID | None = None,
        order_by: str | None = None,
        sort: Literal["asc", "desc"] | None = None,
        search_term: str | None = None,
        search_column: str | None = None,
    ) -> CursorPaginatedResponse[CaseTableRowRead]:
        """List linked rows, with an exact total when filtered by table.

        ``order_by``, ``sort``, ``search_term`` and ``search_column`` sort and
        filter on row data with the same semantics as ``TablesService.list_rows``.
        They apply to one table's rows, so they require ``table_id``.

        Raises:
            TracecatNotFoundError: If the table does not exist
            ValueError: If a row data parameter is given without ``table_id``,
                or is invalid for the table
        """
        row_data_params = (order_by, sort, search_term, search_column)
        if any(param is not None for param in row_data_params):
            if table_id is None:
                raise ValueError(
                    "order_by, sort, search_term and search_column require table_id"
                )
            return await self._list_rows_by_row_data(
                case_id=case_id,
                table_id=table_id,
                limit=limit,
                cursor=cursor,
                include_row_data=include_row_data,
                order_by=order_by,
                sort=sort,
                search_term=search_term,
                search_column=search_column,
            )

        filters = [
            CaseTableRow.workspace_id == self.workspace_id,
            CaseTableRow.case_id == case_id,
        ]
        if table_id is not None:
            filters.append(CaseTableRow.table_id == table_id)

        stmt = (
            select(CaseTableRow)
            .where(*filters)
            .options(selectinload(CaseTableRow.case))
        )

        # ``reverse`` remains accepted at the service boundary for compatibility;
        # the opaque cursor now owns scan direction.
        page = await paginate(
            self.session,
            stmt,
            page=PageParams(limit=limit, cursor=cursor),
            order_by=(
                CaseTableRow.created_at.desc(),
                CaseTableRow.id.desc(),
            ),
        )
        hydrated = await self._with_related_case_counts(
            await self._hydrate_links(
                page.items,
                include_row_data=include_row_data,
            )
        )

        total_estimate = None
        if table_id is not None:
            count_stmt = select(func.count()).select_from(CaseTableRow).where(*filters)
            total_estimate = int((await self.session.scalar(count_stmt)) or 0)

        return CursorPaginatedResponse(
            items=hydrated,
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            total_estimate=total_estimate,
        )

    async def _list_rows_by_row_data(
        self,
        *,
        case_id: uuid.UUID,
        table_id: uuid.UUID,
        limit: int,
        cursor: str | None,
        include_row_data: bool,
        order_by: str | None,
        sort: Literal["asc", "desc"] | None,
        search_term: str | None,
        search_column: str | None,
    ) -> CursorPaginatedResponse[CaseTableRowRead]:
        """List one table's linked rows, sorted and searched on row data.

        The table's rows are paginated, restricted to the rows linked to the
        case, so sorting and searching cover every linked row rather than one
        page. Links whose row no longer exists are not returned.
        """
        table = await self.tables.get_table(table_id)
        link_filters = [
            CaseTableRow.workspace_id == self.workspace_id,
            CaseTableRow.case_id == case_id,
            CaseTableRow.table_id == table_id,
        ]
        page = await self.tables.list_rows(
            table,
            CursorPaginationParams(limit=limit, cursor=cursor),
            search_term=search_term,
            order_by=order_by,
            sort=sort,
            search_column=search_column,
            row_ids=select(CaseTableRow.row_id).where(*link_filters),
        )

        links_by_row_id = await self._page_links_by_row_id(
            link_filters, [row["id"] for row in page.items]
        )

        items: list[CaseTableRowRead] = []
        for row in page.items:
            # A link removed since the page was read is skipped.
            if (link := links_by_row_id.get(row["id"])) is None:
                continue
            link_id, created_at, updated_at = link
            items.append(
                CaseTableRowRead(
                    id=link_id,
                    case_id=case_id,
                    table_id=table_id,
                    table_name=table.name,
                    row_id=row["id"],
                    row_data=row if include_row_data else None,
                    is_row_available=True,
                    created_at=created_at,
                    updated_at=updated_at,
                )
            )

        return CursorPaginatedResponse(
            items=await self._with_related_case_counts(items),
            next_cursor=page.next_cursor,
            prev_cursor=page.prev_cursor,
            has_more=page.has_more,
            has_previous=page.has_previous,
            total_estimate=await self._count_table_links(case_id, table_id),
        )

    async def list_linked_tables(
        self, *, case_id: uuid.UUID
    ) -> list[CaseLinkedTableRead]:
        """List linked tables with link counts and columns, ordered by table name.

        Columns travel with the summary so a caller rendering linked rows does
        not need a second, table-scoped read per table.
        """
        stmt = (
            select(
                CaseTableRow.table_id,
                Table.name,
                func.count().label("row_count"),
            )
            .join(
                Table,
                onclause=sa.and_(
                    Table.id == CaseTableRow.table_id,
                    Table.workspace_id == CaseTableRow.workspace_id,
                ),
                isouter=True,
            )
            .where(
                CaseTableRow.workspace_id == self.workspace_id,
                CaseTableRow.case_id == case_id,
            )
            .group_by(CaseTableRow.table_id, Table.name)
            .order_by(Table.name.asc().nulls_last(), CaseTableRow.table_id.asc())
        )
        rows = (await self.session.execute(stmt)).tuples().all()
        tables_by_id = await self._get_tables_by_id(
            [table_id for table_id, _, _ in rows]
        )

        linked_tables: list[CaseLinkedTableRead] = []
        for table_id, table_name, row_count in rows:
            table = tables_by_id.get(table_id)
            columns = (
                []
                if table is None
                else [
                    TableColumnRead.model_validate(column, from_attributes=True)
                    for column in table.columns
                ]
            )
            linked_tables.append(
                CaseLinkedTableRead(
                    table_id=table_id,
                    table_name=table_name,
                    row_count=row_count,
                    columns=columns,
                )
            )
        linked_ids = {table_id for table_id, _, _ in rows}
        linked_tables.extend(
            CaseLinkedTableRead(
                table_id=table.id,
                table_name=table.name,
                row_count=0,
                columns=[
                    TableColumnRead.model_validate(column, from_attributes=True)
                    for column in table.columns
                ],
            )
            for table in await self._case_type_tables(case_id)
            if table.id not in linked_ids
        )
        linked_tables.sort(
            key=lambda linked: (linked.table_name is None, linked.table_name or "")
        )
        return linked_tables

    async def _case_type_tables(self, case_id: uuid.UUID) -> Sequence[Table]:
        """Tables the case's type always shows, even with no linked rows.

        Empty for a default-type case. A type's table that has since been
        deleted is left out.
        """
        version_id = await self.session.scalar(
            select(Case.case_type_version_id).where(
                Case.workspace_id == self.workspace_id, Case.id == case_id
            )
        )
        if version_id is None:
            return []
        pinned = await get_pinned_case_type(self.session, self.workspace_id, version_id)
        if not pinned.definition.tables:
            return []
        return (
            await self.session.scalars(
                select(Table)
                .where(
                    Table.workspace_id == self.workspace_id,
                    Table.name.in_(pinned.definition.tables),
                )
                .options(selectinload(Table.columns))
            )
        ).all()

    async def link_row(
        self, *, case: Case, params: CaseTableRowLinkCreate
    ) -> CaseTableRow:
        table = await self.tables.get_table(params.table_id)
        await self.tables.get_row(table, params.row_id)

        existing = await self._get_existing_link(
            case_id=case.id,
            table_id=params.table_id,
            row_id=params.row_id,
        )
        if existing is not None:
            return existing

        await self._lock_case(case.id)

        if (message := await self._link_cap_violation(case.id, table.id)) is not None:
            return await self._existing_link_or_raise(
                case_id=case.id,
                table_id=table.id,
                row_id=params.row_id,
                message=message,
            )

        stmt = (
            insert(CaseTableRow)
            .values(
                workspace_id=self.workspace_id,
                case_id=case.id,
                table_id=table.id,
                row_id=params.row_id,
            )
            .on_conflict_do_nothing(constraint="uq_case_table_row_link")
            .returning(CaseTableRow.surrogate_id)
        )
        link_surrogate_id = await self.session.scalar(stmt)

        if link_surrogate_id is None:
            existing = await self._get_existing_link(
                case_id=case.id,
                table_id=table.id,
                row_id=params.row_id,
            )
            if existing is not None:
                return existing
            raise TracecatNotFoundError("Case row link was not created")

        link = await self.session.get(CaseTableRow, link_surrogate_id)
        if link is None:
            raise TracecatNotFoundError("Case row link was not created")

        await CaseEventsService(self.session, self.role).create_event(
            case,
            TableRowLinkedEvent(
                table_id=table.id, table_name=table.name, row_id=params.row_id
            ),
        )
        await self.session.commit()
        await self.session.refresh(link)
        return link

    async def link_rows(
        self,
        *,
        case: Case,
        table_id: uuid.UUID,
        row_ids: Sequence[uuid.UUID],
    ) -> CaseTableRowBatchLinkResponse:
        """Link a batch of existing table rows to a case."""
        requested = list(dict.fromkeys(row_ids))
        if not requested:
            return CaseTableRowBatchLinkResponse(
                linked_count=0,
                already_linked_count=0,
            )

        table = await self.tables.get_table(table_id)
        found = await self.tables.get_rows(table, requested)
        missing = [row_id for row_id in requested if row_id not in found]
        if missing:
            raise TracecatNotFoundError(
                f"{len(missing)} of {len(requested)} rows not found in table {table.name}"
            )

        await self._lock_case(case.id)

        existing_stmt = select(CaseTableRow.row_id).where(
            CaseTableRow.workspace_id == self.workspace_id,
            CaseTableRow.case_id == case.id,
            CaseTableRow.table_id == table.id,
            CaseTableRow.row_id.in_(requested),
        )
        already_linked = set(
            (await self.session.execute(existing_stmt)).scalars().all()
        )
        to_link = [row_id for row_id in requested if row_id not in already_linked]
        if not to_link:
            return CaseTableRowBatchLinkResponse(
                linked_count=0,
                already_linked_count=len(requested),
            )

        table_links = await self._count_table_links(case.id, table.id)
        if table_links + len(to_link) > MAX_LINKED_ROWS_PER_TABLE:
            raise ValueError(
                f"A case can link at most {MAX_LINKED_ROWS_PER_TABLE} rows from one table"
            )

        if await self._count_links(case.id) + len(to_link) > MAX_LINKED_ROWS_PER_CASE:
            raise ValueError(
                f"A case can have at most {MAX_LINKED_ROWS_PER_CASE} linked rows"
            )

        if (
            table_links == 0
            and await self._count_distinct_tables(case.id) >= MAX_TABLES_PER_CASE
        ):
            raise ValueError(
                f"A case can link rows from at most {MAX_TABLES_PER_CASE} tables"
            )

        stmt = (
            insert(CaseTableRow)
            .values(
                [
                    {
                        "id": uuid.uuid4(),
                        "workspace_id": self.workspace_id,
                        "case_id": case.id,
                        "table_id": table.id,
                        "row_id": row_id,
                    }
                    for row_id in to_link
                ]
            )
            .on_conflict_do_nothing(constraint="uq_case_table_row_link")
            .returning(CaseTableRow.row_id)
        )
        inserted = list((await self.session.execute(stmt)).scalars().all())

        events = CaseEventsService(self.session, self.role)
        for row_id in inserted:
            await events.create_event(
                case,
                TableRowLinkedEvent(
                    table_id=table.id,
                    table_name=table.name,
                    row_id=row_id,
                ),
            )

        await self.session.commit()
        return CaseTableRowBatchLinkResponse(
            linked_count=len(inserted),
            already_linked_count=len(requested) - len(inserted),
        )

    async def unlink_row(
        self, *, case: Case, table_id: uuid.UUID, row_id: uuid.UUID
    ) -> bool:
        stmt = select(CaseTableRow).where(
            CaseTableRow.workspace_id == self.workspace_id,
            CaseTableRow.case_id == case.id,
            CaseTableRow.table_id == table_id,
            CaseTableRow.row_id == row_id,
        )
        link = (await self.session.execute(stmt)).scalars().first()
        if link is None:
            return False

        table_name = None
        table_stmt = select(Table).where(
            Table.workspace_id == self.workspace_id,
            Table.id == table_id,
        )
        table = (await self.session.execute(table_stmt)).scalars().first()
        if table is not None:
            table_name = table.name

        await self.session.delete(link)

        await CaseEventsService(self.session, self.role).create_event(
            case,
            TableRowUnlinkedEvent(
                table_id=table_id, table_name=table_name, row_id=row_id
            ),
        )
        await self.session.commit()
        return True

    async def record_table_deleted(self, table: Table) -> None:
        """Record a row unlinked event on each case linked to a table's rows.

        Call in the same transaction, right before deleting the table: the
        delete cascades the links away, so the cases would otherwise lose the
        rows with no trace. Does not commit.

        Locks the table itself, then its metadata row, the order a row link
        uses, so this can't deadlock with one. Holding them means no link is
        added before the delete, and the name is read after any rename that
        committed while this waited. Links are read and recorded in batches.
        """
        await self.tables.lock_for_delete(table)
        locked = await self.session.scalar(
            select(Table)
            .where(Table.workspace_id == self.workspace_id, Table.id == table.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None:
            return
        events = CaseEventsService(self.session, self.role)
        after: tuple[uuid.UUID, uuid.UUID] | None = None
        while True:
            statement = (
                select(CaseTableRow.case_id, CaseTableRow.row_id)
                .where(
                    CaseTableRow.workspace_id == self.workspace_id,
                    CaseTableRow.table_id == locked.id,
                )
                .order_by(CaseTableRow.case_id, CaseTableRow.row_id)
                .limit(_LINK_BATCH_SIZE)
                # Waits for a concurrent unlink, then skips the link it
                # removed, so each link's removal is recorded once.
                .with_for_update()
            )
            if after is not None:
                statement = statement.where(
                    sa.tuple_(CaseTableRow.case_id, CaseTableRow.row_id) > after
                )
            links = list((await self.session.execute(statement)).tuples())
            if not links:
                return
            await events.record_removed_values(
                [
                    (
                        case_id,
                        TableRowUnlinkedEvent(
                            table_id=locked.id, table_name=locked.name, row_id=row_id
                        ),
                    )
                    for case_id, row_id in links
                ]
            )
            after = links[-1]

    async def unlink_rows(
        self,
        *,
        case: Case,
        table_id: uuid.UUID,
        row_ids: Sequence[uuid.UUID],
    ) -> int:
        """Unlink matching table rows from a case and skip missing links."""
        requested = list(dict.fromkeys(row_ids))
        if not requested:
            return 0

        stmt = (
            sa.delete(CaseTableRow)
            .where(
                CaseTableRow.workspace_id == self.workspace_id,
                CaseTableRow.case_id == case.id,
                CaseTableRow.table_id == table_id,
                CaseTableRow.row_id.in_(requested),
            )
            .returning(CaseTableRow.row_id)
            .execution_options(synchronize_session=False)
        )
        deleted = list((await self.session.execute(stmt)).scalars().all())
        if not deleted:
            return 0

        tables_by_id = await self._get_tables_by_id([table_id])
        table = tables_by_id.get(table_id)
        table_name = table.name if table is not None else None
        events = CaseEventsService(self.session, self.role)
        for row_id in deleted:
            await events.create_event(
                case,
                TableRowUnlinkedEvent(
                    table_id=table_id,
                    table_name=table_name,
                    row_id=row_id,
                ),
            )

        await self.session.commit()
        return len(deleted)

    async def insert_row_to_case(
        self,
        *,
        case: Case,
        params: CaseTableRowInsertCreate,
    ) -> CaseTableRow:
        table = await self.tables.get_table(params.table_id)

        # Take the case lock first so the whole operation runs under it, but
        # leave the caps to ``link_row``, after the insert. That order is
        # deliberate: with ``upsert`` the row can resolve to one that is already
        # linked to this case, which adds no link and so must stay an allowed
        # no-op even when the caps are full. ``commit=False`` keeps the insert
        # and the link in one transaction, so a link the caps reject rolls the
        # flushed row back and no orphan row can be left behind.
        await self._lock_case(case.id)

        row = await self.tables.insert_row(table, params.row, commit=False)
        row_id = row.get("id")
        if not isinstance(row_id, uuid.UUID):
            raise ValueError("Inserted row ID is invalid")

        link = await self.link_row(
            case=case,
            params=CaseTableRowLinkCreate(table_id=params.table_id, row_id=row_id),
        )
        # ``link_row`` returns an existing link without committing, so commit
        # here to persist an upsert's row update on that path (a second commit
        # after ``link_row``'s own is a no-op).
        await self.session.commit()
        return link

    async def hydrate_case_rows(
        self, *, case_ids: list[uuid.UUID], include_row_data: bool
    ) -> dict[uuid.UUID, list[CaseTableRowRead]]:
        return await CaseRowHydrator(
            self.session, self.role, tables=self.tables
        ).hydrate_case_rows(case_ids=case_ids, include_row_data=include_row_data)

    async def _with_related_case_counts(
        self, rows: list[CaseTableRowRead]
    ) -> list[CaseTableRowRead]:
        """Set each row's count of other cases linked to the same source row.

        One grouped query per page. Workspace-scoped like ``list_linked_cases``,
        so the count matches the cases that endpoint returns for the row.
        """
        if not rows:
            return rows
        pairs = {(row.table_id, row.row_id) for row in rows}
        stmt = (
            select(
                CaseTableRow.table_id,
                CaseTableRow.row_id,
                func.count(func.distinct(CaseTableRow.case_id)),
            )
            .where(
                CaseTableRow.workspace_id == self.workspace_id,
                CaseTableRow.row_id.in_({row_id for _, row_id in pairs}),
                CaseTableRow.table_id.in_({table_id for table_id, _ in pairs}),
            )
            .group_by(CaseTableRow.table_id, CaseTableRow.row_id)
        )
        counts = {
            (table_id, row_id): int(count)
            for table_id, row_id, count in (await self.session.execute(stmt)).tuples()
        }
        return [
            row.model_copy(
                update={
                    # The case the row is listed under links it too.
                    "related_case_count": max(
                        counts.get((row.table_id, row.row_id), 1) - 1, 0
                    )
                }
            )
            for row in rows
        ]

    async def _hydrate_links(
        self, links: Sequence[CaseTableRow], *, include_row_data: bool
    ) -> list[CaseTableRowRead]:
        return await CaseRowHydrator(
            self.session, self.role, tables=self.tables
        )._hydrate_links(links, include_row_data=include_row_data)

    async def _get_tables_by_id(
        self, table_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, Table]:
        return await CaseRowHydrator(
            self.session, self.role, tables=self.tables
        )._get_tables_by_id(table_ids)

    async def list_linked_cases(
        self,
        *,
        table_id: uuid.UUID,
        row_id: uuid.UUID,
        params: CursorPaginationParams,
        exclude_case_id: uuid.UUID | None = None,
        order_by: Literal[
            "created_at",
            "updated_at",
            "priority",
            "severity",
            "verdict",
            "status",
            "tasks",
            "assignee",
            "tags",
        ]
        | None = None,
        sort: Literal["asc", "desc"] | None = None,
    ) -> CursorPaginatedResponse[CaseReadMinimal]:
        """List the cases linked to one table row.

        Links outlive their row, so a deleted row still lists the cases that
        linked it. Only the table has to exist.
        """
        table_exists = await self.session.scalar(
            select(Table.id).where(
                Table.workspace_id == self.workspace_id,
                Table.id == table_id,
            )
        )
        if table_exists is None:
            raise TracecatNotFoundError(f"Table {table_id} not found")
        return await CasesService(self.session, self.role).search_cases(
            params=params,
            linked_row=(table_id, row_id),
            exclude_case_id=exclude_case_id,
            order_by=order_by,
            sort=sort,
        )

    async def get_case_or_raise(self, case_id: uuid.UUID) -> Case:
        stmt = select(Case).where(
            Case.workspace_id == self.workspace_id,
            Case.id == case_id,
        )
        case = (await self.session.execute(stmt)).scalars().first()
        if case is None:
            raise TracecatNotFoundError(f"Case {case_id} not found")
        return case
