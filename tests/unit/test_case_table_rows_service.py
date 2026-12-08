import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import pytest
import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import TEST_ORG_ID
from tests.database import TEST_DB_CONFIG
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.enums import CaseEventType, CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.rows import service as case_rows_service_module
from tracecat.cases.rows.schemas import (
    CaseTableRowInsertCreate,
    CaseTableRowLinkCreate,
)
from tracecat.cases.rows.service import (
    CaseTableRowsService,
)
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CasesService
from tracecat.db.models import CaseEvent, CaseTableRow, Table, Workspace
from tracecat.exceptions import TracecatNotFoundError
from tracecat.pagination import CursorPaginationParams
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate, TableRowInsert
from tracecat.tables.service import TablesService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def cases_service(session: AsyncSession, svc_role: Role) -> CasesService:
    return CasesService(session=session, role=svc_role)


@pytest.fixture
async def case_rows_service(
    session: AsyncSession, svc_role: Role
) -> CaseTableRowsService:
    return CaseTableRowsService(session=session, role=svc_role)


@pytest.fixture
async def tables_service(session: AsyncSession, svc_role: Role) -> TablesService:
    return TablesService(session=session, role=svc_role)


@dataclass(frozen=True, slots=True)
class CommittingWorkspace:
    """A workspace whose sessions really commit, on an engine of their own."""

    session_factory: async_sessionmaker[AsyncSession]
    role: Role


@pytest.fixture
async def committing_workspace() -> AsyncGenerator[CommittingWorkspace, None]:
    """Workspace on a dedicated engine where commits reach the database.

    The ``session`` fixture pins a test to a single connection inside an outer
    transaction that is never committed, so it cannot tell a flushed write from
    a committed one, and a second connection would see neither the writes nor be
    able to acquire the case lock. Tests that need durable commits, or a second
    connection, take this fixture instead.
    """
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        poolclass=NullPool,
        # Fail fast instead of hanging the suite if a lock is never released.
        connect_args={"server_settings": {"lock_timeout": "30s"}},
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    workspace_id = uuid.uuid4()
    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=TEST_ORG_ID,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )

    try:
        async with session_factory() as setup_session:
            setup_session.add(
                Workspace(
                    id=workspace_id,
                    name=f"case-rows-committed-{workspace_id.hex[:8]}",
                    organization_id=TEST_ORG_ID,
                )
            )
            await setup_session.commit()

        yield CommittingWorkspace(session_factory=session_factory, role=role)
    finally:
        async with session_factory() as cleanup_session:
            tables = (
                (
                    await cleanup_session.execute(
                        select(Table).where(Table.workspace_id == workspace_id)
                    )
                )
                .scalars()
                .all()
            )
            cleanup_tables_service = TablesService(session=cleanup_session, role=role)
            for table in tables:
                await cleanup_tables_service.delete_table(table)
            await cleanup_session.execute(
                sa.delete(Workspace).where(Workspace.id == workspace_id)
            )
            await cleanup_session.commit()
        await engine.dispose()


async def _create_case(cases_service: CasesService):
    return await cases_service.create_case(
        CaseCreate(
            summary="Case rows test",
            description="Case rows pagination and linking test",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )


async def _create_table_with_row(
    tables_service: TablesService,
    *,
    name: str,
    value: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    table = await tables_service.create_table(
        TableCreate(
            name=name,
            columns=[
                TableColumnCreate(
                    name="value",
                    type=SqlType.TEXT,
                    nullable=True,
                    default=None,
                )
            ],
        )
    )
    row = await tables_service.insert_row(
        table,
        TableRowInsert(data={"value": value}),
    )
    row_id = row.get("id")
    assert isinstance(row_id, uuid.UUID)
    return table.id, row_id


async def _create_table_with_rows(
    tables_service: TablesService,
    *,
    name: str,
    values: Sequence[str],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    table = await tables_service.create_table(
        TableCreate(
            name=name,
            columns=[
                TableColumnCreate(
                    name="value",
                    type=SqlType.TEXT,
                    nullable=True,
                    default=None,
                )
            ],
        )
    )
    row_ids: list[uuid.UUID] = []
    for value in values:
        row = await tables_service.insert_row(
            table,
            TableRowInsert(data={"value": value}),
        )
        row_id = row.get("id")
        assert isinstance(row_id, uuid.UUID)
        row_ids.append(row_id)
    return table.id, row_ids


async def _count_physical_rows(
    tables_service: TablesService,
    table_id: uuid.UUID,
) -> int:
    """Count rows actually stored in the table, ignoring case links."""
    table = await tables_service.get_table(table_id)
    page = await tables_service.list_rows(
        table,
        params=CursorPaginationParams(limit=100),
    )
    return len(page.items)


@pytest.mark.anyio
@pytest.mark.parametrize("batch", [False, True])
async def test_link_enforces_per_table_row_limit(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
    batch: bool,
) -> None:
    monkeypatch.setattr(case_rows_service_module, "MAX_LINKED_ROWS_PER_TABLE", 2)
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_table_cap_{uuid.uuid4().hex[:8]}",
        values=["one", "two", "three"],
    )
    other_table_id, other_row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_table_cap_other_{uuid.uuid4().hex[:8]}",
        values=["other"],
    )

    if batch:
        with pytest.raises(ValueError, match="at most 2 rows from one table"):
            await case_rows_service.link_rows(
                case=case, table_id=table_id, row_ids=row_ids
            )
        count = await session.scalar(
            select(func.count())
            .select_from(CaseTableRow)
            .where(CaseTableRow.case_id == case.id)
        )
        assert count == 0
        result = await case_rows_service.link_rows(
            case=case, table_id=table_id, row_ids=row_ids[:2]
        )
        assert result.linked_count == 2
        # The cap is per table, so another table still has room.
        other_result = await case_rows_service.link_rows(
            case=case, table_id=other_table_id, row_ids=other_row_ids
        )
        assert other_result.linked_count == 1
    else:
        for row_id in row_ids[:2]:
            await case_rows_service.link_row(
                case=case,
                params=CaseTableRowLinkCreate(table_id=table_id, row_id=row_id),
            )
        with pytest.raises(ValueError, match="at most 2 rows from one table"):
            await case_rows_service.link_row(
                case=case,
                params=CaseTableRowLinkCreate(table_id=table_id, row_id=row_ids[2]),
            )
        # The cap is per table, so another table still has room.
        link = await case_rows_service.link_row(
            case=case,
            params=CaseTableRowLinkCreate(
                table_id=other_table_id, row_id=other_row_ids[0]
            ),
        )
        assert link.table_id == other_table_id
        assert link.row_id == other_row_ids[0]


@pytest.mark.anyio
async def test_insert_row_to_case_rejects_when_table_is_full(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    """A full table must reject the link and leave no row behind."""
    monkeypatch.setattr(case_rows_service_module, "MAX_LINKED_ROWS_PER_TABLE", 1)
    case = await _create_case(cases_service)
    table_id, row_id = await _create_table_with_row(
        tables_service,
        name=f"case_rows_insert_cap_{uuid.uuid4().hex[:8]}",
        value="one",
    )
    await case_rows_service.link_row(
        case=case,
        params=CaseTableRowLinkCreate(table_id=table_id, row_id=row_id),
    )

    with pytest.raises(ValueError, match="at most 1 rows from one table"):
        await case_rows_service.insert_row_to_case(
            case=case,
            params=CaseTableRowInsertCreate(
                table_id=table_id,
                row=TableRowInsert(data={"value": "two"}),
            ),
        )

    # The request lifecycle rolls the session back when the handler raises,
    # which discards the flushed but uncommitted row.
    await session.rollback()

    assert await _count_physical_rows(tables_service, table_id) == 1


@pytest.mark.anyio
async def test_insert_row_to_case_rolls_back_the_row_when_linking_fails(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    """A post-insert link failure must not leave an unlinked row behind."""
    case = await _create_case(cases_service)
    table_id, _ = await _create_table_with_row(
        tables_service,
        name=f"case_rows_insert_rollback_{uuid.uuid4().hex[:8]}",
        value="one",
    )

    async def failing_link_row(**kwargs: Any) -> CaseTableRow:
        raise ValueError("boom")

    monkeypatch.setattr(case_rows_service, "link_row", failing_link_row)

    with pytest.raises(ValueError, match="boom"):
        await case_rows_service.insert_row_to_case(
            case=case,
            params=CaseTableRowInsertCreate(
                table_id=table_id,
                row=TableRowInsert(data={"value": "two"}),
            ),
        )

    # The request lifecycle rolls the session back when the handler raises,
    # which discards the flushed but uncommitted row.
    await session.rollback()

    assert await _count_physical_rows(tables_service, table_id) == 1


@pytest.mark.anyio
async def test_link_row_returns_existing_link_when_limit_reached_after_initial_miss(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    test_link_limit = 2
    monkeypatch.setattr(
        case_rows_service_module, "MAX_LINKED_ROWS_PER_CASE", test_link_limit
    )

    case = await _create_case(cases_service)
    table_id, row_id = await _create_table_with_row(
        tables_service,
        name=f"case_rows_race_duplicate_{uuid.uuid4().hex[:8]}",
        value="seed",
    )

    existing_link = CaseTableRow(
        workspace_id=case_rows_service.workspace_id,
        case_id=case.id,
        table_id=table_id,
        row_id=row_id,
    )
    filler_links = [
        CaseTableRow(
            workspace_id=case_rows_service.workspace_id,
            case_id=case.id,
            table_id=table_id,
            row_id=uuid.uuid4(),
        )
        for _ in range(test_link_limit - 1)
    ]
    session.add_all([existing_link, *filler_links])
    await session.commit()
    await session.refresh(existing_link)

    original_get_existing_link = case_rows_service._get_existing_link
    calls = 0

    async def miss_initial_lookup(
        *, case_id: uuid.UUID, table_id: uuid.UUID, row_id: uuid.UUID
    ) -> CaseTableRow | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        return await original_get_existing_link(
            case_id=case_id,
            table_id=table_id,
            row_id=row_id,
        )

    monkeypatch.setattr(case_rows_service, "_get_existing_link", miss_initial_lookup)

    link = await case_rows_service.link_row(
        case=case,
        params=CaseTableRowLinkCreate(table_id=table_id, row_id=row_id),
    )

    assert link.id == existing_link.id
    assert calls == 2


@pytest.mark.anyio
async def test_list_linked_tables_returns_counts_ordered_by_name(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case = await _create_case(cases_service)
    zzz_table_id, zzz_row_ids = await _create_table_with_rows(
        tables_service,
        name=f"zzz_case_rows_{uuid.uuid4().hex[:8]}",
        values=["z1", "z2", "z3"],
    )
    aaa_table_id, aaa_row_ids = await _create_table_with_rows(
        tables_service,
        name=f"aaa_case_rows_{uuid.uuid4().hex[:8]}",
        values=["a1", "a2"],
    )
    await case_rows_service.link_rows(
        case=case,
        table_id=zzz_table_id,
        row_ids=zzz_row_ids,
    )
    await case_rows_service.link_rows(
        case=case,
        table_id=aaa_table_id,
        row_ids=aaa_row_ids,
    )

    linked_tables = await case_rows_service.list_linked_tables(case_id=case.id)

    assert [(linked.table_id, linked.row_count) for linked in linked_tables] == [
        (aaa_table_id, 2),
        (zzz_table_id, 3),
    ]

    fresh_case = await _create_case(cases_service)
    assert await case_rows_service.list_linked_tables(case_id=fresh_case.id) == []


@pytest.mark.anyio
async def test_list_linked_tables_returns_columns_in_order(
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case = await _create_case(cases_service)
    column_names = ["alpha", "beta", "gamma"]
    table = await tables_service.create_table(
        TableCreate(
            name=f"aaa_case_rows_columns_{uuid.uuid4().hex[:8]}",
            columns=[
                TableColumnCreate(
                    name=name,
                    type=SqlType.TEXT,
                    nullable=True,
                    default=None,
                )
                for name in column_names
            ],
        )
    )
    row = await tables_service.insert_row(table, TableRowInsert(data={"alpha": "a"}))
    row_id = row.get("id")
    assert isinstance(row_id, uuid.UUID)
    await case_rows_service.link_row(
        case=case,
        params=CaseTableRowLinkCreate(table_id=table.id, row_id=row_id),
    )

    # Deleting a table cascades its links away, so a link whose table is not
    # visible in this workspace is the only way a caller sees a missing table.
    orphan_workspace = Workspace(
        name=f"case-rows-orphan-{uuid.uuid4().hex[:8]}",
        organization_id=TEST_ORG_ID,
    )
    session.add(orphan_workspace)
    await session.flush()
    orphan_table = Table(
        workspace_id=orphan_workspace.id,
        name=f"zzz_case_rows_orphan_{uuid.uuid4().hex[:8]}",
    )
    session.add(orphan_table)
    await session.flush()
    session.add(
        CaseTableRow(
            workspace_id=case_rows_service.workspace_id,
            case_id=case.id,
            table_id=orphan_table.id,
            row_id=uuid.uuid4(),
        )
    )
    await session.commit()

    linked_tables = await case_rows_service.list_linked_tables(case_id=case.id)

    assert [
        (linked.table_id, [column.name for column in linked.columns])
        for linked in linked_tables
    ] == [
        (table.id, column_names),
        (orphan_table.id, []),
    ]
    assert [column.type for column in linked_tables[0].columns] == [SqlType.TEXT] * 3
    assert linked_tables[1].table_name is None


@pytest.mark.anyio
async def test_link_rows_links_all_and_dedupes(
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_dedupe_{uuid.uuid4().hex[:8]}",
        values=["one", "two", "three"],
    )

    result = await case_rows_service.link_rows(
        case=case,
        table_id=table_id,
        row_ids=[row_ids[0], row_ids[1], row_ids[1], row_ids[2]],
    )

    assert result.linked_count == 3
    assert result.already_linked_count == 0
    count = await session.scalar(
        select(func.count())
        .select_from(CaseTableRow)
        .where(CaseTableRow.case_id == case.id)
    )
    assert count == 3


@pytest.mark.anyio
async def test_link_rows_raises_not_found_for_missing_table_or_row(
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_missing_row_{uuid.uuid4().hex[:8]}",
        values=["one"],
    )

    with pytest.raises(TracecatNotFoundError, match="Table not found"):
        await case_rows_service.link_rows(
            case=case,
            table_id=uuid.uuid4(),
            row_ids=[uuid.uuid4()],
        )

    with pytest.raises(TracecatNotFoundError, match="1 of 2 rows not found"):
        await case_rows_service.link_rows(
            case=case,
            table_id=table_id,
            row_ids=[row_ids[0], uuid.uuid4()],
        )

    count = await session.scalar(
        select(func.count())
        .select_from(CaseTableRow)
        .where(CaseTableRow.case_id == case.id)
    )
    assert count == 0


@pytest.mark.anyio
async def test_link_rows_enforces_row_limit(
    monkeypatch: pytest.MonkeyPatch,
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    monkeypatch.setattr(case_rows_service_module, "MAX_LINKED_ROWS_PER_CASE", 2)
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_row_limit_{uuid.uuid4().hex[:8]}",
        values=["one", "two", "three"],
    )

    with pytest.raises(ValueError, match="at most 2 linked rows"):
        await case_rows_service.link_rows(
            case=case,
            table_id=table_id,
            row_ids=row_ids,
        )

    count = await session.scalar(
        select(func.count())
        .select_from(CaseTableRow)
        .where(CaseTableRow.case_id == case.id)
    )
    assert count == 0

    result = await case_rows_service.link_rows(
        case=case,
        table_id=table_id,
        row_ids=row_ids[:2],
    )
    assert result.linked_count == 2


@pytest.mark.anyio
async def test_link_rows_table_limit_blocks_new_table_but_allows_existing(
    monkeypatch: pytest.MonkeyPatch,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    monkeypatch.setattr(case_rows_service_module, "MAX_TABLES_PER_CASE", 2)
    case = await _create_case(cases_service)
    table_a_id, table_a_row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_limit_a_{uuid.uuid4().hex[:8]}",
        values=["one", "extra"],
    )
    table_b_id, table_b_row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_limit_b_{uuid.uuid4().hex[:8]}",
        values=["two"],
    )
    table_c_id, table_c_row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_limit_c_{uuid.uuid4().hex[:8]}",
        values=["three"],
    )
    await case_rows_service.link_rows(
        case=case,
        table_id=table_a_id,
        row_ids=[table_a_row_ids[0]],
    )
    await case_rows_service.link_rows(
        case=case,
        table_id=table_b_id,
        row_ids=table_b_row_ids,
    )

    with pytest.raises(ValueError, match="at most 2 tables"):
        await case_rows_service.link_rows(
            case=case,
            table_id=table_c_id,
            row_ids=table_c_row_ids,
        )

    result = await case_rows_service.link_rows(
        case=case,
        table_id=table_a_id,
        row_ids=[table_a_row_ids[1]],
    )
    assert result.linked_count == 1


@pytest.mark.anyio
async def test_link_rows_emits_one_event_per_new_link(
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_events_{uuid.uuid4().hex[:8]}",
        values=["one", "two", "three"],
    )

    result = await case_rows_service.link_rows(
        case=case,
        table_id=table_id,
        row_ids=row_ids,
    )
    event_count = await session.scalar(
        select(func.count())
        .select_from(CaseEvent)
        .where(
            CaseEvent.case_id == case.id,
            CaseEvent.type == CaseEventType.TABLE_ROW_LINKED,
        )
    )
    assert result.linked_count == 3
    assert event_count == 3

    duplicate_result = await case_rows_service.link_rows(
        case=case,
        table_id=table_id,
        row_ids=row_ids,
    )
    event_count = await session.scalar(
        select(func.count())
        .select_from(CaseEvent)
        .where(
            CaseEvent.case_id == case.id,
            CaseEvent.type == CaseEventType.TABLE_ROW_LINKED,
        )
    )
    assert duplicate_result.linked_count == 0
    assert event_count == 3


@pytest.mark.anyio
async def test_unlink_rows_deletes_matching_and_skips_missing(
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_batch_unlink_{uuid.uuid4().hex[:8]}",
        values=["one", "two"],
    )
    await case_rows_service.link_rows(
        case=case,
        table_id=table_id,
        row_ids=row_ids,
    )

    unlinked_count = await case_rows_service.unlink_rows(
        case=case,
        table_id=table_id,
        row_ids=[row_ids[0], uuid.uuid4()],
    )

    remaining = (
        (
            await session.execute(
                select(CaseTableRow.row_id).where(CaseTableRow.case_id == case.id)
            )
        )
        .scalars()
        .all()
    )
    event_count = await session.scalar(
        select(func.count())
        .select_from(CaseEvent)
        .where(
            CaseEvent.case_id == case.id,
            CaseEvent.type == CaseEventType.TABLE_ROW_UNLINKED,
        )
    )
    assert unlinked_count == 1
    assert remaining == [row_ids[1]]
    assert event_count == 1


@pytest.mark.anyio
async def test_insert_row_to_case_upsert_update_is_committed(
    monkeypatch: pytest.MonkeyPatch,
    committing_workspace: CommittingWorkspace,
) -> None:
    """An upsert onto an already-linked row must commit its column update.

    ``link_row`` returns an existing link without committing, so unless
    ``insert_row_to_case`` commits, the flushed ``ON CONFLICT DO UPDATE`` is
    discarded when the request's session closes. Verified from a second
    connection, which only sees committed writes.
    """
    session_factory = committing_workspace.session_factory
    role = committing_workspace.role

    async with session_factory() as setup_session:
        tables_service = TablesService(session=setup_session, role=role)
        table = await tables_service.create_table(
            TableCreate(
                name=f"case_rows_upsert_commit_{uuid.uuid4().hex[:8]}",
                columns=[
                    TableColumnCreate(
                        name="key", type=SqlType.TEXT, nullable=True, default=None
                    ),
                    TableColumnCreate(
                        name="value", type=SqlType.TEXT, nullable=True, default=None
                    ),
                ],
            )
        )
        table_id = table.id
        # ``upsert`` resolves conflicts against the table's single unique index.
        await tables_service.create_unique_index(table, "key")
        row = await tables_service.insert_row(
            table,
            TableRowInsert(data={"key": "alpha", "value": "one"}),
        )
        row_id = row.get("id")
        assert isinstance(row_id, uuid.UUID)

        case = await _create_case(CasesService(session=setup_session, role=role))
        case_id = case.id
        await CaseTableRowsService(session=setup_session, role=role).link_row(
            case=case,
            params=CaseTableRowLinkCreate(table_id=table_id, row_id=row_id),
        )

    # The table is now at its cap, so a link to any *new* row would be rejected.
    monkeypatch.setattr(case_rows_service_module, "MAX_LINKED_ROWS_PER_TABLE", 1)

    async with session_factory() as request_session:
        service = CaseTableRowsService(session=request_session, role=role)
        request_case = await service.get_case_or_raise(case_id)
        link = await service.insert_row_to_case(
            case=request_case,
            params=CaseTableRowInsertCreate(
                table_id=table_id,
                row=TableRowInsert(data={"key": "alpha", "value": "two"}, upsert=True),
            ),
        )
        assert link.row_id == row_id

    async with session_factory() as verify_session:
        verify_tables = TablesService(session=verify_session, role=role)
        verify_table = await verify_tables.get_table(table_id)
        upserted = await verify_tables.get_row(verify_table, row_id)

        total_links = await verify_session.scalar(
            select(func.count())
            .select_from(CaseTableRow)
            .where(CaseTableRow.case_id == case_id)
        )

    assert upserted["value"] == "two"
    assert total_links == 1


async def _link_rows_with_values(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
    *,
    linked_values: Sequence[str],
    unlinked_values: Sequence[str] = (),
) -> tuple[uuid.UUID, uuid.UUID]:
    """Create a case and a table, and link only the ``linked_values`` rows."""
    case = await _create_case(cases_service)
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_sort_{uuid.uuid4().hex[:8]}",
        values=[*linked_values, *unlinked_values],
    )
    await case_rows_service.link_rows(
        case=case,
        table_id=table_id,
        row_ids=row_ids[: len(linked_values)],
    )
    return case.id, table_id


def _row_values(items: Sequence[Any]) -> list[str]:
    return [item.row_data["value"] for item in items]


@pytest.mark.anyio
@pytest.mark.parametrize("sort", ["asc", "desc"])
async def test_list_rows_sorts_by_row_column_across_pages(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
    sort: Literal["asc", "desc"],
) -> None:
    linked_values = ["delta", "alpha", "echo", "charlie", "bravo"]
    case_id, table_id = await _link_rows_with_values(
        cases_service,
        case_rows_service,
        tables_service,
        linked_values=linked_values,
        unlinked_values=["aardvark", "zebra"],
    )

    values: list[str] = []
    cursor: str | None = None
    page_count = 0
    while True:
        page = await case_rows_service.list_rows(
            case_id=case_id,
            limit=2,
            cursor=cursor,
            table_id=table_id,
            order_by="value",
            sort=sort,
        )
        page_count += 1
        assert page.total_estimate == len(linked_values)
        assert all(item.table_id == table_id for item in page.items)
        assert all(item.is_row_available for item in page.items)
        values.extend(_row_values(page.items))
        if page.next_cursor is None:
            break
        cursor = page.next_cursor

    assert page_count == 3
    assert values == sorted(linked_values, reverse=sort == "desc")


@pytest.mark.anyio
async def test_list_rows_searches_one_row_column(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    case_id, table_id = await _link_rows_with_values(
        cases_service,
        case_rows_service,
        tables_service,
        linked_values=["alpha one", "bravo", "alpha two", "alpha three"],
        unlinked_values=["alpha unlinked"],
    )

    async def list_page(cursor: str | None):
        return await case_rows_service.list_rows(
            case_id=case_id,
            limit=2,
            cursor=cursor,
            table_id=table_id,
            order_by="value",
            sort="asc",
            search_term="ALPHA",
            search_column="value",
        )

    first = await list_page(None)
    assert _row_values(first.items) == ["alpha one", "alpha three"]
    assert first.next_cursor is not None

    second = await list_page(first.next_cursor)
    assert _row_values(second.items) == ["alpha two"]
    assert second.next_cursor is None
    assert second.prev_cursor is not None

    back = await list_page(second.prev_cursor)
    assert _row_values(back.items) == ["alpha one", "alpha three"]

    no_match = await case_rows_service.list_rows(
        case_id=case_id,
        limit=2,
        table_id=table_id,
        search_term="unlinked",
        search_column="value",
    )
    assert no_match.items == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "row_data_params",
    [
        {"order_by": "value"},
        {"sort": "asc"},
        {"search_term": "alpha"},
        {"search_column": "value"},
    ],
)
async def test_list_rows_row_data_params_require_table_id(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    row_data_params: dict[str, Any],
) -> None:
    case = await _create_case(cases_service)

    with pytest.raises(ValueError, match="require table_id"):
        await case_rows_service.list_rows(
            case_id=case.id,
            limit=2,
            **row_data_params,
        )


@pytest.mark.anyio
async def test_list_rows_without_row_data_params_keeps_link_order(
    session: AsyncSession,
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    linked_values = ["delta", "alpha", "echo", "charlie", "bravo"]
    case_id, table_id = await _link_rows_with_values(
        cases_service,
        case_rows_service,
        tables_service,
        linked_values=linked_values,
    )
    expected_link_ids = (
        (
            await session.execute(
                select(CaseTableRow.id)
                .where(CaseTableRow.case_id == case_id)
                .order_by(CaseTableRow.created_at.desc(), CaseTableRow.id.desc())
            )
        )
        .scalars()
        .all()
    )

    first = await case_rows_service.list_rows(
        case_id=case_id, limit=3, table_id=table_id
    )
    assert first.next_cursor is not None
    second = await case_rows_service.list_rows(
        case_id=case_id, limit=3, cursor=first.next_cursor, table_id=table_id
    )

    items = [*first.items, *second.items]
    assert [item.id for item in items] == list(expected_link_ids)
    assert sorted(_row_values(items)) == sorted(linked_values)
    assert first.total_estimate == len(linked_values)


@pytest.mark.anyio
async def test_list_linked_cases_returns_only_cases_linking_the_row(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_linked_cases_{uuid.uuid4().hex[:8]}",
        values=["shared", "other"],
    )
    shared_row_id, other_row_id = row_ids
    first = await _create_case(cases_service)
    second = await _create_case(cases_service)
    unrelated = await _create_case(cases_service)
    for case in (first, second):
        await case_rows_service.link_row(
            case=case,
            params=CaseTableRowLinkCreate(table_id=table_id, row_id=shared_row_id),
        )
    await case_rows_service.link_row(
        case=unrelated,
        params=CaseTableRowLinkCreate(table_id=table_id, row_id=other_row_id),
    )

    page = await case_rows_service.list_linked_cases(
        table_id=table_id,
        row_id=shared_row_id,
        params=CursorPaginationParams(limit=10),
    )
    assert {item.id for item in page.items} == {first.id, second.id}
    assert page.has_more is False

    excluded = await case_rows_service.list_linked_cases(
        table_id=table_id,
        row_id=shared_row_id,
        params=CursorPaginationParams(limit=10),
        exclude_case_id=first.id,
    )
    assert [item.id for item in excluded.items] == [second.id]


@pytest.mark.anyio
async def test_list_rows_counts_other_cases_linking_each_row(
    cases_service: CasesService,
    case_rows_service: CaseTableRowsService,
    tables_service: TablesService,
) -> None:
    table_id, row_ids = await _create_table_with_rows(
        tables_service,
        name=f"case_rows_related_counts_{uuid.uuid4().hex[:8]}",
        values=["shared", "solo"],
    )
    shared_row_id, solo_row_id = row_ids
    case = await _create_case(cases_service)
    others = [await _create_case(cases_service) for _ in range(2)]
    await case_rows_service.link_rows(case=case, table_id=table_id, row_ids=row_ids)
    for other in others:
        await case_rows_service.link_row(
            case=other,
            params=CaseTableRowLinkCreate(table_id=table_id, row_id=shared_row_id),
        )

    expected = {shared_row_id: 2, solo_row_id: 0}
    by_link_order = await case_rows_service.list_rows(
        case_id=case.id, limit=10, include_row_data=False
    )
    assert {
        item.row_id: item.related_case_count for item in by_link_order.items
    } == expected

    by_row_data = await case_rows_service.list_rows(
        case_id=case.id, limit=10, table_id=table_id, order_by="value", sort="asc"
    )
    assert {
        item.row_id: item.related_case_count for item in by_row_data.items
    } == expected


@pytest.mark.anyio
async def test_list_linked_cases_raises_for_missing_table(
    case_rows_service: CaseTableRowsService,
) -> None:
    with pytest.raises(TracecatNotFoundError):
        await case_rows_service.list_linked_cases(
            table_id=uuid.uuid4(),
            row_id=uuid.uuid4(),
            params=CursorPaginationParams(limit=10),
        )
