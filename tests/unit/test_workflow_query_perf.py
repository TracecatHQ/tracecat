"""Regression tests for ENG-2817 workflow query performance fixes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.approvals.service import ApprovalService, SessionInfo

from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.service import AgentSessionService
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.db.models import (
    Action,
    AgentSession,
    Case,
    CaseTrigger,
    Organization,
    Schedule,
    User,
    Webhook,
    WebhookApiKey,
    Workflow,
    WorkflowDefinition,
    WorkflowTag,
    WorkflowTagLink,
    Workspace,
)
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import TracecatValidationError
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.pagination import CursorPaginationParams
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.folders.service import WorkflowFolderService
from tracecat.workflow.management.management import WorkflowsManagementService

pytestmark = pytest.mark.usefixtures("db")

_CASCADE_TABLES = (
    "FROM action",
    "FROM webhook\n",
    "FROM webhook ",
    "FROM webhook_api_key",
    "FROM case_trigger",
    "FROM schedule",
)


def _has_cascade_select(statements: list[str]) -> list[str]:
    return [
        stmt
        for stmt in statements
        if stmt.lstrip().upper().startswith("SELECT")
        and any(marker in stmt for marker in _CASCADE_TABLES)
    ]


class _StatementRecorder:
    def __init__(self, sync_conn: Any) -> None:
        self._conn = sync_conn
        self.statements: list[str] = []

    def _on_execute(
        self, _conn: Any, _cursor: Any, statement: str, *_args: Any
    ) -> None:
        self.statements.append(statement)

    def __enter__(self) -> _StatementRecorder:
        event.listen(self._conn, "before_cursor_execute", self._on_execute)
        return self

    def __exit__(self, *_exc: Any) -> None:
        event.remove(self._conn, "before_cursor_execute", self._on_execute)

    @property
    def selects(self) -> list[str]:
        return [s for s in self.statements if s.lstrip().upper().startswith("SELECT")]


async def _seed_rich_workflow(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    title: str = "Perf Workflow",
    alias: str | None = "perf_workflow",
) -> Workflow:
    workflow = Workflow(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        title=title,
        description="Workflow with actions and triggers",
        status="online",
        version=2,
        alias=alias,
    )
    session.add(workflow)
    await session.flush()

    for version in (1, 2):
        session.add(
            WorkflowDefinition(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                workflow_id=workflow.id,
                version=version,
                content={"title": title, "version": version},
            )
        )
    for idx in range(3):
        session.add(
            Action(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                workflow_id=workflow.id,
                type="core.transform.transform",
                title=f"Action {idx}",
                description="Action payload",
                inputs='{"payload": "data"}',
            )
        )
    webhook = Webhook(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        workflow_id=workflow.id,
        status="online",
    )
    session.add(webhook)
    await session.flush()
    session.add(
        WebhookApiKey(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            webhook_id=webhook.id,
            hashed="h" * 64,
            salt="s" * 32,
            preview="tc_sk_...test",
        )
    )
    session.add(
        CaseTrigger(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            workflow_id=workflow.id,
            status="online",
            event_types=["case_created"],
        )
    )
    session.add(
        Schedule(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            workflow_id=workflow.id,
            status="online",
            cron="*/5 * * * *",
        )
    )
    tag = WorkflowTag(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        name=f"tag-{workflow.id.hex[:6]}",
        ref=f"tag-{workflow.id.hex[:6]}",
    )
    session.add(tag)
    await session.flush()
    session.add(WorkflowTagLink(tag_id=tag.id, workflow_id=workflow.id))
    await session.commit()
    return workflow


def _dsl(marker: str) -> DSLInput:
    return DSLInput.model_validate(
        {
            "title": f"Workflow {marker}",
            "description": "Publish perf test",
            "entrypoint": {"ref": "a1"},
            "actions": [
                {
                    "ref": "a1",
                    "action": "core.transform.transform",
                    "args": {"value": marker},
                }
            ],
        }
    )


@pytest.mark.anyio
async def test_list_all_workflows_skips_selectin_cascades_and_uses_raiseload(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    workflow = await _seed_rich_workflow(session, workspace_id=svc_workspace.id)
    session.expunge_all()

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    mgmt = WorkflowsManagementService(session, role=svc_role)

    with _StatementRecorder(sync_conn) as rec:
        rows = await mgmt.list_all_workflows()

    assert len(rows) == 1
    loaded_wf, latest_defn, trigger_summary = rows[0]
    assert loaded_wf.id == workflow.id
    assert len(loaded_wf.tags) == 1
    assert latest_defn is not None
    assert latest_defn.version == 2
    assert trigger_summary is not None
    assert trigger_summary.webhook_active is True
    assert trigger_summary.schedule_count_online == 1
    assert len(rec.selects) == 2
    assert not _has_cascade_select(rec.selects[1:])
    assert "CAST(" not in rec.selects[0].upper()

    with pytest.raises(InvalidRequestError):
        _ = loaded_wf.actions


@pytest.mark.anyio
async def test_list_workflows_uses_defn_index_without_cast_and_scopes_workspace(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    org = await session.get(Organization, svc_workspace.organization_id)
    assert org is not None
    other_ws = Workspace(id=uuid.uuid4(), organization_id=org.id, name="other-ws")
    session.add(other_ws)
    await session.flush()

    wf_a = await _seed_rich_workflow(
        session, workspace_id=svc_workspace.id, title="WS A", alias="ws_a"
    )
    await _seed_rich_workflow(
        session, workspace_id=other_ws.id, title="WS B", alias="ws_b"
    )
    session.expunge_all()

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    mgmt = WorkflowsManagementService(session, role=svc_role)
    captured: list[tuple[str, Any]] = []

    def _capture(_conn: Any, _cursor: Any, stmt: str, params: Any, *_rest: Any) -> None:
        captured.append((stmt, params))

    event.listen(sync_conn, "before_cursor_execute", _capture)
    try:
        page = await mgmt.list_workflows(CursorPaginationParams(limit=10))
    finally:
        event.remove(sync_conn, "before_cursor_execute", _capture)

    assert len(page.items) == 1
    loaded_wf, latest_defn, _ = page.items[0]
    assert loaded_wf.id == wf_a.id
    assert latest_defn is not None
    assert latest_defn.version == 2

    selects = [s for s, _ in captured if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2
    assert not _has_cascade_select(selects[1:])

    main_sql, main_params = captured[0]
    assert "CAST(" not in main_sql.upper()
    assert "workflow.workspace_id =" in main_sql
    # Both latest_defn_subq and the WorkflowDefinition outer join scope by workspace_id.
    assert main_sql.count("workflow_definition.workspace_id =") == 2
    assert "case_trigger.workspace_id =" in main_sql
    assert "webhook.workspace_id =" in main_sql
    # Both schedule_count_subq and ranked_schedule_subq scope by workspace_id.
    assert main_sql.count("schedule.workspace_id =") == 2

    # Disable seqscan locally so Postgres deterministically picks the index even
    # on a 2-row unit test table, proving the composite index is eligible.
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    raw_conn = await (await session.connection()).get_raw_connection()
    driver_conn = raw_conn.driver_connection
    assert driver_conn is not None
    plan_rows = await driver_conn.fetch(f"EXPLAIN {main_sql}", *main_params)
    plan_text = "\n".join(row[0] for row in plan_rows)
    assert "ix_workflow_definition_workspace_id_workflow_id_version" in plan_text
    assert f"workspace_id = '{svc_workspace.id}'::uuid" in plan_text


@pytest.mark.anyio
async def test_get_directory_items_skips_selectin_cascades(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    workflow = await _seed_rich_workflow(session, workspace_id=svc_workspace.id)
    session.expunge_all()

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    folder_svc = WorkflowFolderService(session, role=svc_role)

    with _StatementRecorder(sync_conn) as rec:
        items = await folder_svc.get_directory_items("/")

    assert len(items) == 1
    item = items[0]
    assert item.type == "workflow"
    assert item.id == WorkflowUUID.new(workflow.id).short()
    assert item.tags is not None
    assert len(item.tags) == 1
    assert item.latest_definition is not None
    assert item.latest_definition.version == 2
    assert item.trigger_summary is not None
    assert item.trigger_summary.webhook_active is True
    assert len(rec.selects) == 3
    assert not _has_cascade_select(rec.selects[1:])
    assert "CAST(" not in rec.selects[0].upper()


@pytest.mark.anyio
async def test_create_workflow_definition_queries_only_max_version(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    workflow = await _seed_rich_workflow(session, workspace_id=svc_workspace.id)
    wf_id = WorkflowUUID.new(workflow.id)
    defn_svc = WorkflowDefinitionsService(session, role=svc_role)
    session.expunge_all()

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None

    with _StatementRecorder(sync_conn) as rec:
        created = await defn_svc.create_workflow_definition(wf_id, _dsl("v3"))

    assert created.version == 3
    version_select = rec.selects[0]
    assert "max(workflow_definition.version)" in version_select.lower()
    assert "workflow_definition.content" not in version_select.lower()

    with pytest.raises(TracecatValidationError, match="already exists"):
        await defn_svc.create_initial_workflow_definition(wf_id, _dsl("dup"))


@pytest.mark.anyio
async def test_enrich_sessions_and_initial_artifacts_skip_selectin_cascades(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    workflow = await _seed_rich_workflow(
        session, workspace_id=svc_workspace.id, title="Target WF", alias="target_wf"
    )
    assignee = User(
        id=uuid.uuid4(),
        email=f"case-assignee-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="x",
    )
    session.add(assignee)
    await session.flush()

    case_row = Case(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        case_number=42,
        summary="Triage alert",
        description="Alert body",
        priority=CasePriority.HIGH,
        severity=CaseSeverity.HIGH,
        status=CaseStatus.NEW,
        assignee_id=assignee.id,
    )
    session.add(case_row)
    wf_session = AgentSession(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        entity_type=AgentSessionEntity.WORKFLOW.value,
        entity_id=workflow.id,
        title="WF session",
    )
    case_session = AgentSession(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        entity_type=AgentSessionEntity.CASE.value,
        entity_id=case_row.id,
        title="Case session",
    )
    session.add_all([wf_session, case_session])
    await session.commit()
    session.expunge_all()

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None

    # _enrich_sessions projects only Workflow.id, title, alias
    search_svc = AgentSessionSearchService(session, role=svc_role)
    with _StatementRecorder(sync_conn) as rec_search:
        enriched = await search_svc._enrich_sessions([wf_session])

    assert len(enriched) == 1
    assert enriched[0].workflow is not None
    assert enriched[0].workflow.id == workflow.id
    assert enriched[0].workflow.title == "Target WF"
    assert enriched[0].workflow.alias == "target_wf"
    assert enriched[0].title == "target_wf"
    assert not _has_cascade_select(rec_search.selects)

    # build_initial_artifact emits exactly 1 SELECT for WORKFLOW and 1 for CASE
    session_svc = AgentSessionService(session, role=svc_role)
    with _StatementRecorder(sync_conn) as rec_wf_art:
        wf_artifact = await session_svc.build_initial_artifact(wf_session)
    assert wf_artifact is not None
    assert wf_artifact.type == "workflow"
    assert wf_artifact.title == "Target WF"
    assert wf_artifact.is_published is True
    assert len(rec_wf_art.selects) == 1

    with _StatementRecorder(sync_conn) as rec_case_art:
        case_artifact = await session_svc.build_initial_artifact(case_session)
    assert case_artifact is not None
    assert case_artifact.type == "case"
    assert case_artifact.title == "Triage alert"
    assert len(rec_case_art.selects) == 1


@pytest.mark.anyio
async def test_list_sessions_enriched_skips_selectin_cascades_and_uses_raiseload(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
) -> None:
    workflow = await _seed_rich_workflow(session, workspace_id=svc_workspace.id)
    agent_session = AgentSession(
        id=uuid.uuid4(),
        workspace_id=svc_workspace.id,
        entity_type=AgentSessionEntity.WORKFLOW.value,
        entity_id=workflow.id,
        title="Approval session",
    )
    session.add(agent_session)
    await session.commit()
    session.expunge_all()

    sync_conn = (await session.connection()).sync_connection
    assert sync_conn is not None
    approvals_svc = ApprovalService(session, role=svc_role)

    with _StatementRecorder(sync_conn) as rec:
        enriched = await approvals_svc.list_sessions_enriched(
            [
                SessionInfo(
                    session_id=agent_session.id,
                    start_time=datetime.now(UTC),
                    parent_workflow_id=workflow.id,
                    root_workflow_id=workflow.id,
                )
            ]
        )

    assert len(enriched) == 1
    assert enriched[0].parent_workflow is not None
    assert enriched[0].parent_workflow.id == workflow.id
    assert len(rec.selects) == 2
    assert not _has_cascade_select(rec.selects)

    with pytest.raises(InvalidRequestError):
        _ = enriched[0].parent_workflow.actions
