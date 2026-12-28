"""End-to-end persistence tests for case text-field versions."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tests.database import TEST_DB_CONFIG
from tests.support.sql_capture import capture_statements
from tracecat.auth.types import Role
from tracecat.cases.enums import (
    CasePriority,
    CaseSeverity,
    CaseStatus,
    CaseVersionField,
)
from tracecat.cases.schemas import CaseCreate, CaseUpdate
from tracecat.cases.service import CasesService
from tracecat.cases.versions.service import CaseVersionsService
from tracecat.db.models import Case, CaseEvent, CaseVersion, User, Workspace
from tracecat.db.rls import set_rls_context
from tracecat.db.tenant_rls import enable_workspace_table_rls
from tracecat.exceptions import TracecatNotFoundError
from tracecat.pagination import PageParams

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.integration,
    pytest.mark.usefixtures("db"),
]


@pytest.fixture(autouse=True)
def isolate_case_side_effects() -> Iterator[None]:
    """Keep the integration focused on database state and case activity."""
    with (
        patch.object(
            CasesService,
            "has_entitlement",
            new=AsyncMock(return_value=True),
        ),
    ):
        yield


async def test_case_version_lifecycle(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Create, update, no-op, attribute, and delete versions as one workflow."""
    assert svc_role.user_id is not None
    session.add(
        User(
            id=svc_role.user_id,
            email=f"case-version-{svc_role.user_id}@example.com",
            hashed_password="hashed",
        )
    )
    await session.flush()

    service = CasesService(session=session, role=svc_role)
    case = await service.create_case(
        CaseCreate(
            summary="Initial summary",
            description="<p>Initial description</p>",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    await service.update_case(
        case,
        CaseUpdate(
            summary="Updated summary",
            description="<p>Updated description</p>",
        ),
    )
    await service.update_case(
        case,
        CaseUpdate(
            summary="Updated summary",
            description="<p>Updated description</p>",
        ),
    )
    await service.update_case(case, CaseUpdate(summary="Updated summary "))

    versions = (
        (
            await session.execute(
                select(CaseVersion)
                .where(CaseVersion.case_id == case.id)
                .order_by(CaseVersion.field, CaseVersion.version)
            )
        )
        .scalars()
        .all()
    )
    assert [
        (version.field, version.version, version.content) for version in versions
    ] == [
        (CaseVersionField.SUMMARY, 1, "Initial summary"),
        (CaseVersionField.SUMMARY, 2, "Updated summary"),
        (CaseVersionField.SUMMARY, 3, "Updated summary "),
        (CaseVersionField.DESCRIPTION, 1, "<p>Initial description</p>"),
        (CaseVersionField.DESCRIPTION, 2, "<p>Updated description</p>"),
    ]
    assert {version.user_id for version in versions} == {svc_role.user_id}

    await service.delete_case(case)
    assert (
        not (
            await session.execute(
                select(CaseVersion.id).where(CaseVersion.case_id == case.id)
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.parametrize(
    "use_batch_update",
    [False, True],
    ids=["update_case", "batch_update_cases"],
)
async def test_concurrent_case_version_allocation(
    svc_role: Role,
    use_batch_update: bool,
) -> None:
    """Concurrent case write paths allocate unique, consecutive versions."""
    role = svc_role.model_copy(update={"workspace_id": uuid.uuid4()}, deep=True)
    assert role.workspace_id is not None
    assert role.organization_id is not None
    engine = create_async_engine(TEST_DB_CONFIG.test_url)
    session_factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    case_id = uuid.uuid4()

    try:
        async with session_factory() as seed_session:
            seed_session.add_all(
                [
                    Workspace(
                        id=role.workspace_id,
                        name="case-version-concurrency-workspace",
                        organization_id=role.organization_id,
                    ),
                    Case(
                        id=case_id,
                        workspace_id=role.workspace_id,
                        case_number=1,
                        summary="Initial summary",
                        description="Initial description",
                        status=CaseStatus.NEW,
                        priority=CasePriority.MEDIUM,
                        severity=CaseSeverity.LOW,
                    ),
                    CaseVersion(
                        workspace_id=role.workspace_id,
                        case_id=case_id,
                        field=CaseVersionField.SUMMARY,
                        version=1,
                        content="Initial summary",
                    ),
                ]
            )
            await seed_session.commit()

        async def update(content: str) -> None:
            async with session_factory() as concurrent_session:
                service = CasesService(
                    session=concurrent_session,
                    role=role.model_copy(deep=True),
                )
                params = CaseUpdate(summary=content)
                if use_batch_update:
                    response = await service.batch_update_cases([case_id], params)
                    assert response.succeeded == 1
                else:
                    case = await concurrent_session.scalar(
                        select(Case).where(Case.id == case_id)
                    )
                    assert case is not None
                    await service.update_case(case, params)

        await asyncio.gather(update("Second"), update("Third"))

        async with session_factory() as verification_session:
            versions = (
                await verification_session.execute(
                    select(CaseVersion.version, CaseVersion.content)
                    .where(CaseVersion.case_id == case_id)
                    .order_by(CaseVersion.version)
                )
            ).tuples()
            version_rows = versions.all()
            assert [version for version, _ in version_rows] == [1, 2, 3]
            assert version_rows[0] == (1, "Initial summary")
            assert {content for _, content in version_rows[1:]} == {
                "Second",
                "Third",
            }
    finally:
        await engine.dispose()


async def test_case_version_history_pagination_filter_and_compare(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """History stays stable across tied timestamps and exposes predecessor content."""
    assert svc_role.user_id is not None
    actor_email = f"case-history-{svc_role.user_id}@example.com"
    session.add(
        User(
            id=svc_role.user_id,
            email=actor_email,
            hashed_password="hashed",
        )
    )
    await session.flush()

    service = CasesService(session=session, role=svc_role)
    case = await service.create_case(
        CaseCreate(
            summary="Summary v1",
            description="Description v1",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    await service.update_case(case, CaseUpdate(summary="Summary v2"))
    await service.update_case(case, CaseUpdate(description="Description v2"))

    tied_timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    await session.execute(
        update(CaseVersion)
        .where(CaseVersion.case_id == case.id)
        .values(created_at=tied_timestamp)
    )
    await session.commit()

    expected_ids = list(
        (
            await session.execute(
                select(CaseVersion.id)
                .where(CaseVersion.case_id == case.id)
                .order_by(
                    CaseVersion.created_at.desc(),
                    CaseVersion.surrogate_id.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    history_ids: list[uuid.UUID] = []
    history = []
    cursor: str | None = None
    while True:
        page = await service.versions.list_versions(
            case_id=case.id,
            page=PageParams(limit=1, cursor=cursor),
        )
        history.extend(page.items)
        history_ids.extend(item.id for item in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert history_ids == expected_ids
    assert len(history_ids) == len(set(history_ids)) == 4
    assert {item.field for item in history if item.is_latest} == {
        CaseVersionField.SUMMARY,
        CaseVersionField.DESCRIPTION,
    }
    assert {item.actor.email for item in history if item.actor is not None} == {
        actor_email
    }
    assert all("content" not in item.model_dump() for item in history)

    summary_history = await service.versions.list_versions(
        case_id=case.id,
        page=PageParams(limit=10),
        field=CaseVersionField.SUMMARY,
    )
    assert [item.version for item in summary_history.items] == [2, 1]
    assert [item.is_latest for item in summary_history.items] == [True, False]

    summary_versions = (
        (
            await session.execute(
                select(CaseVersion)
                .where(
                    CaseVersion.case_id == case.id,
                    CaseVersion.field == CaseVersionField.SUMMARY,
                )
                .order_by(CaseVersion.version)
            )
        )
        .scalars()
        .all()
    )
    baseline = await service.versions.compare_with_predecessor(
        case_id=case.id,
        version_id=summary_versions[0].id,
    )
    assert baseline is not None
    assert baseline.selected.content == "Summary v1"
    assert baseline.predecessor is None

    comparison = await service.versions.compare_with_predecessor(
        case_id=case.id,
        version_id=summary_versions[1].id,
    )
    assert comparison is not None
    assert comparison.selected.content == "Summary v2"
    assert comparison.predecessor is not None
    assert comparison.predecessor.content == "Summary v1"

    other_case = await service.create_case(
        CaseCreate(
            summary="Other summary",
            description="Other description",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    assert (
        await service.versions.compare_with_predecessor(
            case_id=other_case.id,
            version_id=summary_versions[1].id,
        )
        is None
    )


async def test_restore_case_version_is_scoped_append_only_and_atomic(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Restore updates one field, appends history, and rolls back with activity."""
    assert svc_role.user_id is not None
    session.add(
        User(
            id=svc_role.user_id,
            email=f"case-restore-{svc_role.user_id}@example.com",
            hashed_password="hashed",
        )
    )
    await session.flush()

    service = CasesService(session=session, role=svc_role)
    case = await service.create_case(
        CaseCreate(
            summary="Summary v1",
            description="Description v1",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    await service.update_case(
        case,
        CaseUpdate(summary="Summary v2", description="Description v2"),
    )
    summary_v1 = await session.scalar(
        select(CaseVersion).where(
            CaseVersion.case_id == case.id,
            CaseVersion.field == CaseVersionField.SUMMARY,
            CaseVersion.version == 1,
        )
    )
    assert summary_v1 is not None
    event_count_before = await session.scalar(
        select(func.count()).select_from(CaseEvent).where(CaseEvent.case_id == case.id)
    )
    assert event_count_before is not None

    with patch.object(service, "get_case", new=AsyncMock()) as mock_get_case:
        restored = await service.restore_version(
            case_id=case.id,
            version_id=summary_v1.id,
        )
    mock_get_case.assert_not_awaited()
    assert restored.restored is True
    assert restored.field == CaseVersionField.SUMMARY

    await session.refresh(case)
    assert case.summary == "Summary v1"
    assert case.description == "Description v2"
    summary_history = (
        (
            await session.execute(
                select(CaseVersion)
                .where(
                    CaseVersion.case_id == case.id,
                    CaseVersion.field == CaseVersionField.SUMMARY,
                )
                .order_by(CaseVersion.version)
            )
        )
        .scalars()
        .all()
    )
    assert [(item.version, item.content) for item in summary_history] == [
        (1, "Summary v1"),
        (2, "Summary v2"),
        (3, "Summary v1"),
    ]
    assert summary_history[-1].user_id == svc_role.user_id
    assert summary_history[0].content == "Summary v1"
    restored_case_id = case.id
    summary_v2_id = summary_history[1].id
    assert (
        await session.scalar(
            select(func.count())
            .select_from(CaseEvent)
            .where(CaseEvent.case_id == case.id)
        )
        == event_count_before + 1
    )
    await service.restore_version(
        case_id=restored_case_id,
        version_id=summary_v1.id,
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(CaseVersion)
            .where(
                CaseVersion.case_id == restored_case_id,
                CaseVersion.field == CaseVersionField.SUMMARY,
            )
        )
        == 4
    )
    assert (
        await session.scalar(
            select(func.count())
            .select_from(CaseEvent)
            .where(CaseEvent.case_id == restored_case_id)
        )
        == event_count_before + 2
    )

    other_case = await service.create_case(
        CaseCreate(
            summary="Other summary",
            description="Other description",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    other_version_id = await session.scalar(
        select(CaseVersion.id).where(
            CaseVersion.case_id == other_case.id,
            CaseVersion.field == CaseVersionField.SUMMARY,
        )
    )
    assert other_version_id is not None
    with pytest.raises(TracecatNotFoundError):
        await service.restore_version(
            case_id=restored_case_id,
            version_id=other_version_id,
        )

    foreign_workspace_id = uuid.uuid4()
    foreign_case_id = uuid.uuid4()
    foreign_version_id = uuid.uuid4()
    assert svc_role.organization_id is not None
    session.add_all(
        [
            Workspace(
                id=foreign_workspace_id,
                name="foreign-case-version-workspace",
                organization_id=svc_role.organization_id,
            ),
            Case(
                id=foreign_case_id,
                workspace_id=foreign_workspace_id,
                case_number=1,
                summary="Foreign summary",
                description="Foreign description",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            ),
            CaseVersion(
                id=foreign_version_id,
                workspace_id=foreign_workspace_id,
                case_id=foreign_case_id,
                field=CaseVersionField.SUMMARY,
                version=1,
                content="Foreign summary",
            ),
        ]
    )
    await session.commit()
    with pytest.raises(TracecatNotFoundError):
        await service.restore_version(
            case_id=restored_case_id,
            version_id=foreign_version_id,
        )

    failing_service = CasesService(session=session, role=svc_role)
    with (
        patch.object(
            failing_service.events,
            "create_event",
            new=AsyncMock(side_effect=RuntimeError("activity write failed")),
        ),
        pytest.raises(RuntimeError, match="activity write failed"),
    ):
        await failing_service.restore_version(
            case_id=restored_case_id,
            version_id=summary_v2_id,
        )

    await session.refresh(case)
    assert case.summary == "Summary v1"
    assert (
        await session.scalar(
            select(func.count())
            .select_from(CaseVersion)
            .where(
                CaseVersion.case_id == restored_case_id,
                CaseVersion.field == CaseVersionField.SUMMARY,
            )
        )
        == 4
    )
    test_workspace = await session.scalar(
        select(Workspace).where(Workspace.id == svc_role.workspace_id)
    )
    assert test_workspace is not None
    await session.refresh(test_workspace)


def _iter_plan_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield a JSON EXPLAIN node and all of its descendant plan nodes."""
    yield node
    for child in node.get("Plans", ()):
        yield from _iter_plan_nodes(child)


async def test_compare_with_predecessor_first_version_gap_and_scoping(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Compare skips the predecessor query on v1, keeps exact version - 1
    semantics across gaps, and preserves workspace/case scoping."""
    assert svc_role.workspace_id is not None
    assert svc_role.organization_id is not None

    case_id = uuid.uuid4()
    other_case_id = uuid.uuid4()
    foreign_ws_id = uuid.uuid4()
    foreign_case_id = uuid.uuid4()
    v1_id = uuid.uuid4()
    v3_id = uuid.uuid4()
    v4_id = uuid.uuid4()
    foreign_v1_id = uuid.uuid4()

    session.add_all(
        [
            Case(
                id=case_id,
                workspace_id=svc_role.workspace_id,
                case_number=8001,
                summary="Versioned case",
                description="Desc",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            ),
            Case(
                id=other_case_id,
                workspace_id=svc_role.workspace_id,
                case_number=8002,
                summary="Other case",
                description="Desc",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            ),
            Workspace(
                id=foreign_ws_id,
                organization_id=svc_role.organization_id,
                name=f"foreign-version-ws-{foreign_ws_id.hex[:8]}",
            ),
            Case(
                id=foreign_case_id,
                workspace_id=foreign_ws_id,
                case_number=8003,
                summary="Foreign case",
                description="Desc",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            ),
            # Deliberate gap: versions 1, 3, 4 (no version 2).
            CaseVersion(
                id=v1_id,
                workspace_id=svc_role.workspace_id,
                case_id=case_id,
                field=CaseVersionField.SUMMARY,
                version=1,
                content="Summary v1",
            ),
            CaseVersion(
                id=v3_id,
                workspace_id=svc_role.workspace_id,
                case_id=case_id,
                field=CaseVersionField.SUMMARY,
                version=3,
                content="Summary v3",
            ),
            CaseVersion(
                id=v4_id,
                workspace_id=svc_role.workspace_id,
                case_id=case_id,
                field=CaseVersionField.SUMMARY,
                version=4,
                content="Summary v4",
            ),
            CaseVersion(
                id=foreign_v1_id,
                workspace_id=foreign_ws_id,
                case_id=foreign_case_id,
                field=CaseVersionField.SUMMARY,
                version=1,
                content="Foreign v1",
            ),
        ]
    )
    await session.flush()

    versions = CaseVersionsService(session=session, role=svc_role)

    # First version: no predecessor and no second query.
    with capture_statements() as stmts:
        first = await versions.compare_with_predecessor(
            case_id=case_id, version_id=v1_id
        )
    assert first is not None
    assert first.selected.version == 1
    assert first.selected.content == "Summary v1"
    assert first.predecessor is None
    assert len([s for s in stmts if s.lstrip().upper().startswith("SELECT")]) == 1

    # Gap at version 2: comparing version 3 looks strictly for version 2 -> None.
    gapped = await versions.compare_with_predecessor(case_id=case_id, version_id=v3_id)
    assert gapped is not None
    assert gapped.selected.version == 3
    assert gapped.predecessor is None

    # Consecutive version 4 finds version 3.
    consecutive = await versions.compare_with_predecessor(
        case_id=case_id, version_id=v4_id
    )
    assert consecutive is not None
    assert consecutive.selected.version == 4
    assert consecutive.predecessor is not None
    assert consecutive.predecessor.version == 3
    assert consecutive.predecessor.content == "Summary v3"

    # Wrong case, foreign workspace, and missing version all return None (404).
    assert (
        await versions.compare_with_predecessor(case_id=other_case_id, version_id=v4_id)
        is None
    )
    assert (
        await versions.compare_with_predecessor(
            case_id=foreign_case_id, version_id=foreign_v1_id
        )
        is None
    )
    assert (
        await versions.compare_with_predecessor(
            case_id=case_id, version_id=uuid.uuid4()
        )
        is None
    )


async def test_compare_with_predecessor_keeps_version_index_cond_under_rls(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Under enforced RLS as a non-owner role, compare_with_predecessor keeps
    version in Index Cond on uq_case_version_workspace_case_field_version."""
    assert svc_role.workspace_id is not None
    assert svc_role.organization_id is not None

    hot_case_id = uuid.uuid4()
    other_ws_id = uuid.uuid4()
    other_ws_case_id = uuid.uuid4()
    other_ws_version_id = uuid.uuid4()
    base_time = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    session.add_all(
        [
            Workspace(
                id=other_ws_id,
                organization_id=svc_role.organization_id,
                name=f"other-rls-ver-ws-{other_ws_id.hex[:8]}",
            ),
            Case(
                id=hot_case_id,
                workspace_id=svc_role.workspace_id,
                case_number=8101,
                summary="Hot versioned case",
                description="Many versions",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            ),
            Case(
                id=other_ws_case_id,
                workspace_id=other_ws_id,
                case_number=8102,
                summary="Other workspace case",
                description="Hidden by RLS",
                status=CaseStatus.NEW,
                priority=CasePriority.MEDIUM,
                severity=CaseSeverity.LOW,
            ),
            CaseVersion(
                id=other_ws_version_id,
                workspace_id=other_ws_id,
                case_id=other_ws_case_id,
                field=CaseVersionField.SUMMARY,
                version=1,
                content="Foreign summary",
            ),
        ]
    )
    await session.flush()

    # Seed 500 SUMMARY + 500 DESCRIPTION versions on hot_case and 4,000 rows
    # across 20 other cases so the planner chooses the unique index reliably.
    await session.execute(
        text(
            """
            INSERT INTO case_version (
                id, workspace_id, case_id, field, version, content, created_at, updated_at
            )
            SELECT
                gen_random_uuid(),
                :ws_id,
                :case_id,
                f.field::caseversionfield,
                g,
                f.field || ' v' || g,
                CAST(:base_time AS timestamptz) + (g * interval '1 minute'),
                CAST(:base_time AS timestamptz) + (g * interval '1 minute')
            FROM (VALUES ('SUMMARY'), ('DESCRIPTION')) AS f(field)
            CROSS JOIN generate_series(1, 500) AS g
            """
        ),
        {
            "ws_id": svc_role.workspace_id,
            "case_id": hot_case_id,
            "base_time": base_time,
        },
    )
    await session.execute(
        text(
            """
            WITH other_cases AS (
                INSERT INTO "case" (
                    id, workspace_id, case_number, summary, description,
                    status, priority, severity, created_at, updated_at
                )
                SELECT
                    gen_random_uuid(),
                    :ws_id,
                    8200 + g,
                    'Case ' || g,
                    'Desc',
                    'NEW',
                    'MEDIUM',
                    'LOW',
                    :base_time,
                    :base_time
                FROM generate_series(1, 20) AS g
                RETURNING id
            )
            INSERT INTO case_version (
                id, workspace_id, case_id, field, version, content, created_at, updated_at
            )
            SELECT
                gen_random_uuid(),
                :ws_id,
                oc.id,
                'SUMMARY'::caseversionfield,
                v,
                'v' || v,
                :base_time,
                :base_time
            FROM other_cases oc
            CROSS JOIN generate_series(1, 200) AS v
            """
        ),
        {"ws_id": svc_role.workspace_id, "base_time": base_time},
    )

    selected_v450_id = (
        await session.execute(
            select(CaseVersion.id).where(
                CaseVersion.workspace_id == svc_role.workspace_id,
                CaseVersion.case_id == hot_case_id,
                CaseVersion.field == CaseVersionField.SUMMARY,
                CaseVersion.version == 450,
            )
        )
    ).scalar_one()

    for ddl in enable_workspace_table_rls("case_version").split(";"):
        if ddl.strip():
            await session.execute(text(ddl))
    await session.execute(text("ANALYZE case_version"))

    rls_role = f"rls_ver_{uuid.uuid4().hex[:10]}"
    await session.execute(text(f'CREATE ROLE "{rls_role}" NOSUPERUSER NOBYPASSRLS'))
    await session.execute(text(f'GRANT USAGE ON SCHEMA public TO "{rls_role}"'))
    await session.execute(text(f'GRANT SELECT ON case_version TO "{rls_role}"'))

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    captured: list[tuple[str, Any]] = []

    def _capture(_conn: Any, _cursor: Any, stmt: str, params: Any, *_rest: Any) -> None:
        if "case_version" in stmt:
            captured.append((stmt, params))

    await session.execute(text(f'SET LOCAL ROLE "{rls_role}"'))
    try:
        await set_rls_context(
            session,
            org_id=svc_role.organization_id,
            workspace_id=svc_role.workspace_id,
            user_id=svc_role.user_id,
            bypass=False,
        )
        versions = CaseVersionsService(session=session, role=svc_role)

        # Confirm RLS hides rows from another workspace.
        assert (
            await versions.compare_with_predecessor(
                case_id=other_ws_case_id, version_id=other_ws_version_id
            )
            is None
        )

        event.listen(sync_conn, "before_cursor_execute", _capture)
        try:
            comparison = await versions.compare_with_predecessor(
                case_id=hot_case_id,
                version_id=selected_v450_id,
            )
        finally:
            event.remove(sync_conn, "before_cursor_execute", _capture)

        assert comparison is not None
        assert comparison.selected.version == 450
        assert comparison.predecessor is not None
        assert comparison.predecessor.version == 449
        assert comparison.predecessor.field == CaseVersionField.SUMMARY
        assert comparison.predecessor.content == "SUMMARY v449"
        assert captured

        raw_conn = await (await session.connection()).get_raw_connection()
        driver_conn = raw_conn.driver_connection
        assert driver_conn is not None

        plans: list[dict[str, Any]] = []
        for sql, params in captured:
            rows = await driver_conn.fetch(f"EXPLAIN (FORMAT JSON) {sql}", *params)
            raw_plan = rows[0][0]
            parsed_plan = (
                json.loads(raw_plan) if isinstance(raw_plan, str) else raw_plan
            )
            plans.append(parsed_plan[0]["Plan"])

        predecessor_index_scans = [
            node
            for plan_root in plans
            for node in _iter_plan_nodes(plan_root)
            if node.get("Index Name") == "uq_case_version_workspace_case_field_version"
            and "version" in str(node.get("Index Cond", ""))
        ]
        assert predecessor_index_scans, (
            "compare_with_predecessor lost version from Index Cond on "
            "uq_case_version_workspace_case_field_version under RLS:\n"
            f"{json.dumps(plans, indent=2)}"
        )
    finally:
        await session.execute(text("RESET ROLE"))
