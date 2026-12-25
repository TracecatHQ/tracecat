"""Integration tests for view-backed case search under row-level security.

Covers:
1. Cursor stability when match counts cross ``VIEW_MATERIALIZE_LIMIT`` between
   pages (both growing and shrinking, forward and backward, relevance and date
   order, full-text, literal, and omitted-mode substring search).
2. ``EXPLAIN (FORMAT JSON)`` assertions as a non-owner ``NOBYPASSRLS`` role
   with RLS enforced on the exact statements built by ``CaseSearchService``:
   full-text, typo/fuzzy, literal, legacy substring, direct-join branch, and
   counts all push search predicates into GIN / trigram ``Index Cond``.
3. Session RLS context propagation for every path reaching case search (API
   routes, internal/worker/agent routes, MCP ``CasesService.with_session``)
   across ``off``, ``shadow``, and ``enforce`` RLS modes (including table-owner
   login in mode ``off``), plus search after ``commit()``, ``rollback()``, and
   savepoint rollback inside the same session.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args
from unittest.mock import patch

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tests.integration.test_case_lexical_search import provision_case_search
from tests.unit.test_case_aggregation import add_case
from tracecat import config
from tracecat.auth.dependencies import ExecutorWorkspaceRole, WorkspaceActorRouteRole
from tracecat.auth.types import Role
from tracecat.cases import search_bounds
from tracecat.cases.enums import CasePriority, CaseStatus
from tracecat.cases.hierarchy import CaseHierarchyService
from tracecat.cases.router import cases_router
from tracecat.cases.search_schemas import CaseQuery, CaseSearchRequest
from tracecat.cases.search_service import (
    CaseSearchService,
    _use_text_index_only_for_view_match_ids,
)
from tracecat.cases.service import CaseFieldsService, CasesService
from tracecat.contexts import ctx_role
from tracecat.db import engine as db_engine
from tracecat.db.models import Base, Case
from tracecat.db.tenant_rls import enable_workspace_table_rls
from tracecat.executor.action_gateway.app import create_app
from tracecat.pagination import PaginationError, PaginationErrorCode
from tracecat.query.lexical_types import SearchMode

pytest_plugins = ["tests.unit.test_case_aggregation"]
pytestmark = [pytest.mark.anyio, pytest.mark.integration]


async def _add_text_case(
    service: CasesService,
    *,
    summary: str,
    description: str = "",
    status: CaseStatus = CaseStatus.NEW,
    created_at: datetime | None = None,
) -> Case:
    case = await add_case(service, status=status, created_at=created_at)
    case.summary = summary
    case.description = description
    await service.session.flush()
    return case


def _collect_index_conds(node: dict[str, Any]) -> list[tuple[str, str]]:
    """Walk an EXPLAIN (FORMAT JSON) plan tree and collect (index, Index Cond)."""
    found: list[tuple[str, str]] = []
    if "Index Cond" in node:
        index_name = str(node.get("Index Name", node.get("Node Type", "")))
        found.append((index_name, str(node["Index Cond"])))
    for child in node.get("Plans", ()):
        found.extend(_collect_index_conds(child))
    return found


@pytest.mark.parametrize(
    ("search_mode", "order_by", "search_term"),
    [
        (SearchMode.FULL_TEXT, "relevance", "beacon"),
        (SearchMode.FULL_TEXT, "created_at", "beacon"),
        (SearchMode.LITERAL, "created_at", "beacon-token"),
        (None, "created_at", "beacon-token"),
    ],
)
async def test_cursor_paging_survives_crossing_materialize_limit_upward_and_downward(
    aggregate_service: CasesService,
    monkeypatch: pytest.MonkeyPatch,
    search_mode: SearchMode | None,
    order_by: Literal["relevance", "created_at"],
    search_term: str,
) -> None:
    """Crossing VIEW_MATERIALIZE_LIMIT between pages never fails, skips, or repeats."""
    await provision_case_search(aggregate_service.session)
    # Lower the threshold so a small test set crosses from materialized (<= 3)
    # to direct join (> 3) and back.
    monkeypatch.setattr(search_bounds, "VIEW_MATERIALIZE_LIMIT", 3)

    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    initial_cases: list[Case] = []
    for idx in range(3):
        c = await _add_text_case(
            aggregate_service,
            summary=f"beacon-token alert {idx}" if idx == 0 else f"alert {idx}",
            description=f"contains beacon-token event {idx}",
            created_at=base + timedelta(minutes=10 - idx),
        )
        # Pin descending IDs so newly inserted later cases deterministically
        # sort after page 1's cursor when scores tie.
        c.id = uuid.UUID(int=1000 - idx)
        await aggregate_service.session.flush()
        initial_cases.append(c)

    base_request = CaseSearchRequest(
        search_term=search_term,
        search_mode=search_mode,
        order_by=order_by,
        sort="desc",
        limit=2,
        include_count=False,
    )

    # Page 1 runs with 3 matches (<= limit 3 -> materialized branch).
    page1 = await aggregate_service.query_cases(base_request)
    assert len(page1.items) == 2
    assert page1.next_cursor is not None

    # Insert 2 older / lower-ranked matches so total matches = 5 (> limit 3 -> direct join).
    added_cases: list[Case] = []
    for idx in range(3, 5):
        c = await _add_text_case(
            aggregate_service,
            summary=f"later alert {idx}",
            description=f"contains beacon-token event {idx}",
            created_at=base - timedelta(minutes=idx),
        )
        c.id = uuid.UUID(int=1000 - idx)
        await aggregate_service.session.flush()
        added_cases.append(c)

    # Compute the canonical full ordering with all 5 cases present.
    full = await aggregate_service.query_cases(
        base_request.model_copy(update={"limit": 20})
    )
    expected_ids = [item.id for item in full.items]
    assert len(expected_ids) == 5

    # Page 2 uses page 1's cursor (issued on materialized branch) while executing
    # on the direct-join branch.
    seen_ids = [item.id for item in page1.items]
    cursor = page1.next_cursor
    pages = [page1]
    while cursor is not None:
        nxt = await aggregate_service.query_cases(
            base_request.model_copy(update={"cursor": cursor})
        )
        pages.append(nxt)
        seen_ids.extend(item.id for item in nxt.items)
        cursor = nxt.next_cursor

    assert seen_ids == expected_ids
    assert len(seen_ids) == len(set(seen_ids)) == 5

    # Now cross BACK downward (> 3 -> <= 3) while paging backward using a cursor
    # issued on the direct-join branch!
    last_page = pages[-1]
    assert last_page.prev_cursor is not None
    # Delete the 2 added cases so remaining matches = 3 (<= limit 3 -> materialized).
    for added in added_cases:
        await aggregate_service.session.delete(added)
    await aggregate_service.session.flush()

    back = await aggregate_service.query_cases(
        base_request.model_copy(update={"cursor": last_page.prev_cursor})
    )
    surviving_before_last = [
        cid for cid in expected_ids[:-1] if cid not in {c.id for c in added_cases}
    ]
    assert [item.id for item in back.items] == surviving_before_last[-2:]

    # Genuine query changes still fail cursor validation.
    with pytest.raises(PaginationError) as exc_info:
        await aggregate_service.query_cases(
            base_request.model_copy(
                update={
                    "cursor": page1.next_cursor,
                    "status": [CaseStatus.CLOSED],
                }
            )
        )
    assert exc_info.value.code == PaginationErrorCode.CURSOR_MISMATCH


@pytest.fixture
def rls_explain_database() -> Iterator[
    tuple[Engine, str, uuid.UUID, uuid.UUID, uuid.UUID]
]:
    """Create a disposable database with real RLS policies and a non-owner role."""
    db_name = f"test_case_view_explain_{uuid.uuid4().hex}"
    role_name = f"app_rls_{uuid.uuid4().hex[:12]}"
    role_password = "synthetic_rls_password"
    sys_engine = sa.create_engine(
        TEST_DB_CONFIG.sys_url_sync, isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    with sys_engine.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{db_name}"'))
        conn.execute(
            sa.text(
                f"CREATE ROLE \"{role_name}\" LOGIN PASSWORD '{role_password}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
            )
        )

    db_url = sa.make_url(TEST_DB_CONFIG.sys_url_sync).set(database=db_name)
    admin_engine = sa.create_engine(db_url, poolclass=NullPool)
    org_id = uuid.uuid4()
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    try:
        with admin_engine.begin() as conn:
            conn.execute(
                sa.text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            )
            conn.execute(
                sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
            )
            Base.metadata.create_all(conn)
            for table in ("case", "case_search_word"):
                for stmt in enable_workspace_table_rls(table).split(";"):
                    if stmt.strip():
                        conn.execute(sa.text(stmt))

            conn.execute(
                sa.text(
                    "INSERT INTO public.organization (id, name, slug, is_active) "
                    "VALUES (:id, 'Synthetic Explain Org', 'synthetic-explain-org', true)"
                ),
                {"id": org_id},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO public.workspace (id, organization_id, name, last_case_number) "
                    "VALUES (:a, :org, 'ws_a', 2500), (:b, :org, 'ws_b', 200)"
                ),
                {"a": ws_a, "b": ws_b, "org": org_id},
            )

            # Grant standard app privileges before installing views so view
            # migration copies SELECT grants and revokes write grants.
            conn.execute(sa.text(f'GRANT USAGE ON SCHEMA public TO "{role_name}"'))
            conn.execute(
                sa.text(
                    f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role_name}"'
                )
            )
            conn.execute(
                sa.text(
                    f'GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO "{role_name}"'
                )
            )

        # Install case search functions, triggers, indexes, and views.
        async_admin = create_async_engine(
            db_url.set(drivername="postgresql+asyncpg"), poolclass=NullPool
        )

        async def _provision_and_seed() -> None:
            async with AsyncSession(async_admin, expire_on_commit=False) as s:
                async with s.begin():
                    await provision_case_search(s)
                    await s.execute(
                        sa.text(
                            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role_name}"'
                        )
                    )
                    # Re-sync view grants after provision_case_search created them.
                    await s.execute(
                        sa.text(
                            f"""
                            DO $$
                            BEGIN
                                IF to_regclass('public.case_search_source') IS NOT NULL THEN
                                    EXECUTE 'GRANT SELECT ON public.case_search_source, public.case_search_vocabulary TO "{role_name}"';
                                END IF;
                            END $$;
                            """
                        )
                    )
                    await s.execute(
                        sa.text("""
                            INSERT INTO public."case" (
                                id, workspace_id, case_number, summary, description,
                                priority, severity, status, created_at, updated_at
                            )
                            SELECT
                                md5('explain-a-' || g::text)::uuid,
                                CAST(:ws_a AS uuid),
                                g,
                                'Host' || g::text || ' routine event'
                                    || CASE WHEN g <= 5 THEN ' okta login alert-code-7741 exfiltration' ELSE '' END,
                                'Telemetry payload segment' || g::text
                                    || ' process worker' || g::text
                                    || ' asset' || g::text
                                    || ' node' || g::text,
                                'MEDIUM'::casepriority,
                                'MEDIUM'::caseseverity,
                                'NEW'::casestatus,
                                now() - (g * interval '1 minute'),
                                now() - (g * interval '1 minute')
                            FROM generate_series(1, 2500) AS g
                        """),
                        {"ws_a": ws_a},
                    )
                    await s.execute(
                        sa.text("""
                            INSERT INTO public."case" (
                                id, workspace_id, case_number, summary, description,
                                priority, severity, status, created_at, updated_at
                            )
                            SELECT
                                md5('explain-b-' || g::text)::uuid,
                                CAST(:ws_b AS uuid),
                                g,
                                'Other workspace vanguard event ' || g::text,
                                'Other tenant payload ' || g::text,
                                'MEDIUM'::casepriority,
                                'MEDIUM'::caseseverity,
                                'NEW'::casestatus,
                                now() - (g * interval '1 minute'),
                                now() - (g * interval '1 minute')
                            FROM generate_series(1, 200) AS g
                        """),
                        {"ws_b": ws_b},
                    )
            await async_admin.dispose()

        asyncio.run(_provision_and_seed())

        with admin_engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as conn:
            conn.execute(sa.text('VACUUM ANALYZE public."case"'))
            conn.execute(sa.text("VACUUM ANALYZE public.case_search_word"))

        yield admin_engine, role_name, org_id, ws_a, ws_b
    finally:
        admin_engine.dispose()
        with sys_engine.connect() as conn:
            conn.execute(
                sa.text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": db_name},
            )
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{db_name}"'))
            conn.execute(sa.text(f'DROP ROLE IF EXISTS "{role_name}"'))
        sys_engine.dispose()


async def test_explain_as_non_owner_role_pushes_search_conditions_into_indexes(
    rls_explain_database: tuple[Engine, str, uuid.UUID, uuid.UUID, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real statements built by CaseSearchService push search operators into Index Cond under RLS."""
    admin_engine, role_name, org_id, ws_a, _ws_b = rls_explain_database
    app_url = admin_engine.url.set(
        drivername="postgresql+psycopg",
        username=role_name,
        password="synthetic_rls_password",
    )
    app_engine = create_async_engine(app_url, poolclass=NullPool)
    role = Role(
        type="user",
        workspace_id=ws_a,
        organization_id=org_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
    )

    async def capture_and_explain(
        run_call: Any, *, force_direct_join: bool = False
    ) -> tuple[list[tuple[str, str]], list[str]]:
        if force_direct_join:
            monkeypatch.setattr(
                search_bounds, "VIEW_MATERIALIZE_LIMIT", 2, raising=False
            )
        else:
            monkeypatch.setattr(
                search_bounds, "VIEW_MATERIALIZE_LIMIT", 10_000, raising=False
            )

        captured: list[tuple[str, Any]] = []

        def record(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            if (
                "pg_class" in statement
                or "pg_proc" in statement
                or "pg_extension" in statement
                or "pg_attribute" in statement
            ):
                return
            if (
                "case_search_source" in statement
                or 'FROM "case"' in statement
                or 'FROM public."case"' in statement
            ):
                captured.append((statement, parameters))

        event.listen(app_engine.sync_engine, "before_cursor_execute", record)
        try:
            async with AsyncSession(app_engine, expire_on_commit=False) as s:
                async with s.begin():
                    await s.execute(
                        sa.text("SELECT set_config('app.rls_bypass', 'off', true)")
                    )
                    await s.execute(
                        sa.text(
                            "SELECT set_config('app.current_workspace_id', :ws, true)"
                        ),
                        {"ws": str(ws_a)},
                    )
                    svc = CaseSearchService(
                        s,
                        role,
                        fields=CaseFieldsService(s, role),
                        hierarchy=CaseHierarchyService(s, role),
                    )
                    await run_call(svc)
        finally:
            event.remove(app_engine.sync_engine, "before_cursor_execute", record)

        all_conds: list[tuple[str, str]] = []
        async with app_engine.begin() as conn:
            await conn.execute(
                sa.text("SELECT set_config('app.rls_bypass', 'off', true)")
            )
            await conn.execute(
                sa.text("SELECT set_config('app.current_workspace_id', :ws, true)"),
                {"ws": str(ws_a)},
            )
            await conn.execute(sa.text("SET LOCAL jit = off"))
            # On a small 800-row test table, multi-trigram GIN startup cost can
            # exceed a Seq Scan. Disabling Seq Scan lets PostgreSQL pick the GIN
            # index when pushdown is permitted; under RLS without the views
            # (on main), PostgreSQL still cannot put @@, &&, %>>, or ~~ in Index Cond.
            await conn.execute(sa.text("SET LOCAL enable_seqscan = off"))
            await conn.execute(
                sa.text("SET LOCAL pg_trgm.strict_word_similarity_threshold = 0.65")
            )
            # Confirm RLS really is enforced for this login.
            is_bypass = await conn.scalar(
                sa.text(
                    "SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user"
                )
            )
            assert is_bypass is False
            for stmt, params in captured:
                if "pg_class" in stmt or "pg_proc" in stmt or "pg_extension" in stmt:
                    continue
                res = await conn.exec_driver_sql(
                    f"EXPLAIN (FORMAT JSON) {stmt}", params
                )
                plan_json = res.scalar_one()
                all_conds.extend(_collect_index_conds(plan_json[0]["Plan"]))
        return all_conds, [stmt for stmt, _ in captured]

    try:
        # 1. Full-text word (materialized branch)
        ft_conds, _ = await capture_and_explain(
            lambda svc: svc.query_cases(
                CaseSearchRequest(
                    search_term="okta",
                    search_mode=SearchMode.FULL_TEXT,
                    include_count=False,
                ),
                case_addons_enabled=False,
            )
        )
        assert any(
            idx == "ix_case_summary_tsv" and "@@" in cond for idx, cond in ft_conds
        ), f"Expected ix_case_summary_tsv Index Cond, got: {ft_conds}"

        # 2. Full-text word (direct-join branch, > VIEW_MATERIALIZE_LIMIT)
        direct_conds, _ = await capture_and_explain(
            lambda svc: svc.query_cases(
                CaseSearchRequest(
                    search_term="okta",
                    search_mode=SearchMode.FULL_TEXT,
                    include_count=False,
                ),
                case_addons_enabled=False,
            ),
            force_direct_join=True,
        )
        assert any(
            idx == "ix_case_summary_tsv" and "@@" in cond for idx, cond in direct_conds
        ), f"Expected direct-join ix_case_summary_tsv Index Cond, got: {direct_conds}"

        # 3. Typo/fuzzy search pushes both %>> (vocab trgm) and && (words GIN) into Index Cond
        typo_conds, _ = await capture_and_explain(
            lambda svc: svc.query_cases(
                CaseSearchRequest(
                    search_term="exfiltraton",
                    search_mode=SearchMode.FULL_TEXT,
                    include_count=False,
                ),
                case_addons_enabled=False,
            )
        )
        assert any(
            idx == "ix_case_search_word_word_trgm" and "%>>" in cond
            for idx, cond in typo_conds
        ), f"Expected ix_case_search_word_word_trgm Index Cond, got: {typo_conds}"
        assert any(
            idx == "ix_case_summary_words" and "&&" in cond for idx, cond in typo_conds
        ), f"Expected ix_case_summary_words Index Cond, got: {typo_conds}"

        # 4. Literal search pushes LIKE (~~) into trigram GIN Index Cond
        lit_conds, _ = await capture_and_explain(
            lambda svc: svc.query_cases(
                CaseSearchRequest(
                    search_term="alert-code-7741",
                    search_mode=SearchMode.LITERAL,
                    include_count=False,
                ),
                case_addons_enabled=False,
            )
        )
        assert any(
            idx == "ix_case_summary_trgm" and "~~" in cond for idx, cond in lit_conds
        ), f"Expected ix_case_summary_trgm Index Cond, got: {lit_conds}"

        # 5. Omitted-mode legacy substring search pushes LIKE (~~) into trigram GIN Index Cond
        leg_conds, _ = await capture_and_explain(
            lambda svc: svc.query_cases(
                CaseSearchRequest(search_term="okta", include_count=False),
                case_addons_enabled=False,
            )
        )
        assert any(
            idx == "ix_case_summary_trgm" and "~~" in cond for idx, cond in leg_conds
        ), f"Expected legacy ix_case_summary_trgm Index Cond, got: {leg_conds}"

        # 6. Uncapped unfiltered counts read case_search_source in one query
        # (no ID probe, no join to "case") and push search predicates into Index Cond.
        agg_conds, agg_stmts = await capture_and_explain(
            lambda svc: svc.query_aggregates(
                CaseQuery(search_term="okta", search_mode=SearchMode.FULL_TEXT),
                case_addons_enabled=False,
            )
        )
        assert any(
            idx == "ix_case_summary_tsv" and "@@" in cond for idx, cond in agg_conds
        ), f"Expected aggregate ix_case_summary_tsv Index Cond, got: {agg_conds}"
        view_stmts = [s for s in agg_stmts if "case_search_source" in s]
        assert len(view_stmts) == 1
        assert "count(" in view_stmts[0].lower()
        assert "JOIN" not in view_stmts[0].upper()

        # 7. Uncapped counts > VIEW_MATERIALIZE_LIMIT without extra filters also
        # read case_search_source alone in one query (no ID probe, no join).
        agg_view_conds, agg_view_stmts = await capture_and_explain(
            lambda svc: svc.query_aggregates(
                CaseQuery(
                    search_term="okta",
                    search_mode=SearchMode.FULL_TEXT,
                    cap_broad_matches=False,
                ),
                case_addons_enabled=False,
            ),
            force_direct_join=True,
        )
        assert any(
            idx == "ix_case_summary_tsv" and "@@" in cond
            for idx, cond in agg_view_conds
        ), f"Expected view-only aggregate Index Cond, got: {agg_view_conds}"
        view_stmts_over = [s for s in agg_view_stmts if "case_search_source" in s]
        assert len(view_stmts_over) == 1
        assert "count(" in view_stmts_over[0].lower()
        assert "JOIN" not in view_stmts_over[0].upper()

        # 8. Uncapped counts > VIEW_MATERIALIZE_LIMIT WITH extra filters keep the join to "case".
        agg_filt_conds, agg_filt_stmts = await capture_and_explain(
            lambda svc: svc.query_aggregates(
                CaseQuery(
                    search_term="okta",
                    search_mode=SearchMode.FULL_TEXT,
                    cap_broad_matches=False,
                    status=[CaseStatus.NEW],
                ),
                case_addons_enabled=False,
            ),
            force_direct_join=True,
        )
        assert any(
            idx == "ix_case_summary_tsv" and "@@" in cond
            for idx, cond in agg_filt_conds
        ), f"Expected filtered aggregate Index Cond, got: {agg_filt_conds}"
        filt_count_stmts = [s for s in agg_filt_stmts if "count(" in s.lower()]
        assert len(filt_count_stmts) == 1
        assert "JOIN" in filt_count_stmts[0].upper()
    finally:
        await app_engine.dispose()


@pytest.mark.parametrize(
    "rls_mode",
    [config.RLSMode.OFF, config.RLSMode.SHADOW, config.RLSMode.ENFORCE],
)
@pytest.mark.parametrize("use_owner_login", [True, False])
async def test_all_session_entrypoints_and_tx_boundaries_set_view_rls_context(
    rls_explain_database: tuple[Engine, str, uuid.UUID, uuid.UUID, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    rls_mode: config.RLSMode,
    use_owner_login: bool,
) -> None:
    """Every path reaching case search sets app.rls_bypass or app.current_workspace_id.

    Verifies:
    - Raw session with neither setting returns 0 rows even as table owner.
    - API routes (WorkspaceActorRouteRole + AsyncDBSession), internal/worker/agent
      routes (ExecutorWorkspaceRole + AsyncDBSession), and MCP
      (CasesService.with_session) all return ws_a's cases and never ws_b's
      across off, shadow, and enforce modes (including table owner in mode off).
    - Searching after commit(), rollback(), and savepoint rollback in the same
      session re-applies the transaction-local setting and keeps returning rows.
    """
    admin_engine, role_name, org_id, ws_a, _ws_b = rls_explain_database
    monkeypatch.setattr(config, "TRACECAT__RLS_MODE", rls_mode)

    if use_owner_login:
        test_url = admin_engine.url.set(drivername="postgresql+asyncpg")
    else:
        test_url = admin_engine.url.set(
            drivername="postgresql+asyncpg",
            username=role_name,
            password="synthetic_rls_password",
        )
    test_async_engine = create_async_engine(test_url, poolclass=NullPool)
    monkeypatch.setattr(db_engine, "get_async_engine", lambda: test_async_engine)

    user_role = Role(
        type="user",
        workspace_id=ws_a,
        organization_id=org_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"case:read"}),
    )
    executor_role = Role(
        type="service",
        workspace_id=ws_a,
        organization_id=org_id,
        user_id=None,
        service_id="tracecat-executor",
        scopes=frozenset({"case:read"}),
    )

    try:
        # 0. Fail-closed proof: a raw session that sets neither GUC sees 0 rows
        # in the views, even when logged in as the table owner!
        async with AsyncSession(test_async_engine, expire_on_commit=False) as raw_s:
            async with raw_s.begin():
                src_count = await raw_s.scalar(
                    sa.text("SELECT count(*) FROM public.case_search_source")
                )
                vocab_count = await raw_s.scalar(
                    sa.text("SELECT count(*) FROM public.case_search_vocabulary")
                )
                assert src_count == 0
                assert vocab_count == 0

        # 1. MCP / service helper path: CasesService.with_session(role=user_role)
        async with CasesService.with_session(role=user_role) as svc:
            bypass_val = await svc.session.scalar(
                sa.text("SELECT current_setting('app.rls_bypass', true)")
            )
            ws_val = await svc.session.scalar(
                sa.text("SELECT current_setting('app.current_workspace_id', true)")
            )
            if rls_mode == config.RLSMode.ENFORCE:
                assert bypass_val == "off"
                assert ws_val == str(ws_a)
            else:
                assert bypass_val == "on"

            res1 = await svc.query_cases(
                CaseSearchRequest(
                    search_term="okta",
                    search_mode=SearchMode.FULL_TEXT,
                    include_count=True,
                )
            )
            assert len(res1.items) == 5
            assert res1.total_estimate == 5

            # Never leaks ws_b's word even in mode OFF / SHADOW!
            other_res = await svc.query_cases(
                CaseSearchRequest(
                    search_term="vanguard",
                    search_mode=SearchMode.FULL_TEXT,
                    include_count=True,
                )
            )
            assert len(other_res.items) == 0
            assert other_res.total_estimate == 0

            # 2. Same session after commit() -> after_begin re-applies context!
            await svc.session.commit()
            res_after_commit = await svc.query_cases(
                CaseSearchRequest(
                    search_term="exfiltraton",
                    search_mode=SearchMode.FULL_TEXT,
                    include_count=False,
                )
            )
            assert len(res_after_commit.items) == 5

            # 3. Same session after rollback() -> after_begin re-applies context!
            await svc.session.rollback()
            res_after_rollback = await svc.query_cases(
                CaseSearchRequest(
                    search_term="alert-code-7741",
                    search_mode=SearchMode.LITERAL,
                    include_count=False,
                )
            )
            assert len(res_after_rollback.items) == 5

            # 4. Same session after savepoint rollback -> outer tx context holds!
            with pytest.raises(RuntimeError, match="forced savepoint rollback"):
                async with svc.session.begin_nested():
                    await svc.session.execute(sa.text("SELECT 1"))
                    raise RuntimeError("forced savepoint rollback")
            res_after_sp = await svc.query_cases(
                CaseSearchRequest(search_term="okta", include_count=False)
            )
            assert len(res_after_sp.items) == 5

        # 5. API (public) & Internal / Worker / Agent-tool routes using real
        # get_async_session() (no session override!) and ctx_role set like RoleACL.
        app = create_app()
        app.include_router(cases_router)

        previous_role = ctx_role.get()

        async def _dep_user_role() -> Role:
            ctx_role.set(user_role)
            return user_role

        async def _dep_exec_role() -> Role:
            ctx_role.set(executor_role)
            return executor_role

        app.dependency_overrides[get_args(WorkspaceActorRouteRole)[1].dependency] = (
            _dep_user_role
        )
        app.dependency_overrides[get_args(ExecutorWorkspaceRole)[1].dependency] = (
            _dep_exec_role
        )

        try:
            with patch(
                "tracecat.cases.service.CasesService.has_entitlement",
                return_value=False,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                    base_url="http://test",
                ) as client:
                    for path in ("/cases/search", "/internal/cases/search"):
                        resp = await client.post(
                            path,
                            json={
                                "search_term": "okta",
                                "search_mode": "full_text",
                                "include_count": True,
                            },
                        )
                        assert resp.status_code == 200, (path, rls_mode, resp.text)
                        body = resp.json()
                        assert len(body["items"]) == 5
                        assert body["total_estimate"] == 5

                    for agg_path in (
                        "/cases/search/aggregate",
                        "/internal/cases/search/aggregate",
                    ):
                        agg_resp = await client.post(
                            agg_path,
                            json={
                                "search_term": "exfiltraton",
                                "search_mode": "full_text",
                            },
                        )
                        assert agg_resp.status_code == 200, (
                            agg_path,
                            rls_mode,
                            agg_resp.text,
                        )
                        assert agg_resp.json()["total"] == 5
        finally:
            ctx_role.set(previous_role)
    finally:
        await test_async_engine.dispose()


async def test_uncapped_exact_aggregates_over_limit_reads_view_alone_unless_filtered(
    aggregate_service: CasesService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Uncapped unfiltered aggregates skip fetch_view_match_ids and read the view in one query."""
    await provision_case_search(aggregate_service.session)
    monkeypatch.setattr(search_bounds, "VIEW_MATERIALIZE_LIMIT", 3)

    statuses_and_priorities = [
        (CaseStatus.NEW, CasePriority.HIGH),
        (CaseStatus.NEW, CasePriority.LOW),
        (CaseStatus.IN_PROGRESS, CasePriority.HIGH),
        (CaseStatus.ON_HOLD, CasePriority.LOW),
        (CaseStatus.RESOLVED, CasePriority.HIGH),
        (CaseStatus.CLOSED, CasePriority.LOW),
    ]
    for idx, (status, priority) in enumerate(statuses_and_priorities):
        case = await _add_text_case(
            aggregate_service,
            summary=f"security incident {idx}",
            description="broad match body",
            status=status,
        )
        case.priority = priority
    await aggregate_service.session.flush()

    captured: list[str] = []

    def record(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        if (
            "case_search_source" in statement
            and "pg_class" not in statement
            and "pg_attribute" not in statement
        ):
            captured.append(statement)

    sync_engine = aggregate_service.session.get_bind()
    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        # Uncapped, no extra filters -> single view-only query (no LIMIT ID probe, no JOIN)
        unfiltered = await aggregate_service.query_case_aggregates(
            CaseQuery(
                search_term="security",
                search_mode=SearchMode.FULL_TEXT,
                cap_broad_matches=False,
            )
        )
        assert unfiltered.total == 6
        assert unfiltered.capped is False
        assert unfiltered.status_groups is not None
        assert unfiltered.status_groups.new == 2
        assert unfiltered.status_groups.in_progress == 1
        assert unfiltered.status_groups.on_hold == 1
        assert unfiltered.status_groups.resolved == 1
        assert unfiltered.status_groups.closed == 1
        assert len(captured) == 1
        assert "count(" in captured[0].lower()
        assert "JOIN" not in captured[0].upper()

        captured.clear()

        # Uncapped literal, no extra filters -> also single view-only query
        literal_unfiltered = await aggregate_service.query_case_aggregates(
            CaseQuery(
                search_term="security",
                search_mode=SearchMode.LITERAL,
                cap_broad_matches=False,
            )
        )
        assert literal_unfiltered.total == 6
        assert len(captured) == 1
        assert "count(" in captured[0].lower()
        assert "JOIN" not in captured[0].upper()

        captured.clear()

        # Uncapped, with extra filter -> probes IDs and keeps join to "case"
        filtered = await aggregate_service.query_case_aggregates(
            CaseQuery(
                search_term="security",
                search_mode=SearchMode.FULL_TEXT,
                cap_broad_matches=False,
                priority=[CasePriority.HIGH],
            )
        )
        assert filtered.total == 3
        assert filtered.capped is False
        assert filtered.status_groups is not None
        assert filtered.status_groups.new == 1
        assert filtered.status_groups.in_progress == 1
        assert filtered.status_groups.on_hold == 0
        assert filtered.status_groups.resolved == 1
        assert filtered.status_groups.closed == 0
        assert len(captured) == 2
        count_stmts = [s for s in captured if "count(" in s.lower()]
        assert len(count_stmts) == 1
        assert "JOIN" in count_stmts[0].upper()
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)


@pytest.mark.parametrize(
    ("search_term", "search_mode", "expected"),
    [
        # Full text always uses _TEXT_INDEX_ONLY in fetch_view_match_ids.
        ("security", SearchMode.FULL_TEXT, True),
        ("ok", SearchMode.FULL_TEXT, True),
        ("CASE-0042", SearchMode.FULL_TEXT, True),
        # Literal uses _TEXT_INDEX_ONLY only with [A-Za-z0-9]{3} and not short-ID.
        ("vanguard", SearchMode.LITERAL, True),
        ("alert-code-7741", SearchMode.LITERAL, True),
        ("security", SearchMode.LITERAL, True),
        ("t-c", SearchMode.LITERAL, False),
        ("a-b", SearchMode.LITERAL, False),
        ("---", SearchMode.LITERAL, False),
        ("CASE-0042", SearchMode.LITERAL, False),
        ("0042", SearchMode.LITERAL, False),
        ("CASE", SearchMode.LITERAL, False),
        # Omitted (legacy) mode uses the same trigram + non-short-ID guard.
        ("vanguard", None, True),
        ("okta", None, True),
        ("ok", None, False),
        ("a-b", None, False),
        ("CASE-0042", None, False),
        ("0042", None, False),
        ("CASE", None, False),
        ("E-1", None, False),
    ],
)
def test_use_text_index_only_for_view_match_ids_condition(
    search_term: str,
    search_mode: SearchMode | None,
    expected: bool,
) -> None:
    """_TEXT_INDEX_ONLY applies only to full text or usable-trigram non-short-ID terms."""
    query = CaseQuery(search_term=search_term, search_mode=search_mode)
    lexical = CaseSearchService.parse_lexical_query(query)
    assert _use_text_index_only_for_view_match_ids(query, lexical=lexical) is expected


async def test_fetch_view_match_ids_scopes_text_index_only_to_single_statement(
    aggregate_service: CasesService,
) -> None:
    """_TEXT_INDEX_ONLY is restored immediately after fetch_view_match_ids returns."""
    await provision_case_search(aggregate_service.session)
    await _add_text_case(
        aggregate_service, summary="vanguard alert", description="body"
    )
    await aggregate_service.session.flush()

    session = aggregate_service.session
    assert await session.scalar(sa.text("SHOW enable_indexscan")) == "on"
    assert await session.scalar(sa.text("SHOW enable_seqscan")) == "on"

    count, ids = await search_bounds.fetch_view_match_ids(
        session,
        workspace_id=aggregate_service.workspace_id,
        view_predicate=sa.true(),
        use_text_index_only=True,
    )
    assert count == 1
    assert ids is not None and len(ids) == 1

    # Immediately restored so the very next statement keeps index scans.
    assert await session.scalar(sa.text("SHOW enable_indexscan")) == "on"
    assert await session.scalar(sa.text("SHOW enable_seqscan")) == "on"
