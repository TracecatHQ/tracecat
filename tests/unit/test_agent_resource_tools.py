"""Resource-bound agent tools: generation, pinning and call-time checks."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.activities import BuildToolDefsResult
from tracecat_ee.agent.workflows.durable import _approved_internal_tool_name

from tracecat.agent.adapter.vercel import (
    UIMessage,
    attach_resource_tool_labels,
    ui_tool_names,
)
from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.resources import tools
from tracecat.agent.resources.labels import resource_tool_labels
from tracecat.agent.resources.names import granted_operation, resource_tool_approvals
from tracecat.agent.resources.spec import ResourceToolError, ResourceToolErrorCode
from tracecat.agent.resources.tools import (
    ResourceToolBuild,
    build_resource_tools,
    list_resource_tools,
    resource_tool_call_args,
)
from tracecat.agent.resources.types import (
    ResourceAccess,
    ResourceBinding,
    ResourceKind,
    ResourceToolGrant,
    ResourceToolLabel,
    merge_resource_bindings,
)
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CasesService
from tracecat.db.models import Table, Workspace
from tracecat.exceptions import TracecatNotFoundError
from tracecat.registry.lock.types import RegistryLock
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableCreate,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import TablesService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> None:
    """These tests never touch object storage."""


@pytest.fixture(autouse=True)
def resource_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> AsyncSession:
    """Load resources through the test's transaction."""

    @asynccontextmanager
    async def use_test_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(tools, "get_async_session_context_manager", use_test_session)
    return session


@pytest.fixture
async def tables(session: AsyncSession, svc_admin_role: Role) -> TablesService:
    return TablesService(session=session, role=svc_admin_role)


async def _alerts(tables: TablesService, name: str = "alerts") -> Table:
    return await tables.create_table(
        TableCreate(
            name=name,
            columns=[
                TableColumnCreate(name="title", type=SqlType.TEXT),
                TableColumnCreate(name="score", type=SqlType.INTEGER),
            ],
        )
    )


def _table_binding(table: Table, access: ResourceAccess) -> ResourceBinding:
    return ResourceBinding(kind=ResourceKind.TABLE, resource_id=table.id, access=access)


def _names(build: ResourceToolBuild) -> dict[str, str]:
    """Generated tool name by operation."""
    return {grant.operation: name for name, grant in build.grants.items()}


def _schema(definition: MCPToolDefinition, field: str) -> dict[str, Any]:
    schema = definition.parameters_json_schema
    prop = schema["properties"][field]
    if ref := prop.get("$ref"):
        return schema["$defs"][ref.rsplit("/", 1)[-1]]
    return prop


@pytest.mark.anyio
async def test_read_binding_generates_only_read_tools(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)

    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)], workspace_id=svc_workspace.id
    )

    names = _names(build)
    assert set(names) == {"search_rows", "lookup_rows"}
    assert all(name.startswith("resource.table.alerts_") for name in build.grants)
    assert all(g.resource_id == table.id for g in build.grants.values())
    lookup = build.definitions[names["lookup_rows"]]
    assert lookup.parameters_json_schema["additionalProperties"] is False
    assert _schema(lookup, "column")["enum"] == ["title", "score"]


@pytest.mark.anyio
async def test_write_binding_types_columns_and_hides_pinned_arg(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)

    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)], workspace_id=svc_workspace.id
    )

    names = _names(build)
    insert = build.definitions[names["insert_row"]]
    assert insert.parameters_json_schema["additionalProperties"] is False
    assert "table" not in insert.parameters_json_schema["properties"]
    row = _schema(insert, "row_data")
    assert {k: v["type"] for k, v in row["properties"].items()} == {
        "title": "string",
        "score": "integer",
    }
    assert row["additionalProperties"] is False
    assert granted_operation(build.grants[names["update_row"]]).action == (
        "core.table.update_row"
    )


@pytest.mark.anyio
async def test_row_data_is_typed_and_omitted_columns_stay_unset(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)], workspace_id=svc_workspace.id
    )
    grant = build.grants[_names(build)["update_row"]]
    row_id = uuid.uuid4()

    args = await resource_tool_call_args(
        grant,
        {"row_id": str(row_id), "row_data": {"score": 3}},
        workspace_id=svc_workspace.id,
    )
    assert args == {"row_id": str(row_id), "row_data": {"score": 3}, "table": "alerts"}

    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            grant,
            {"row_id": str(row_id), "row_data": {"missing": 1}},
            workspace_id=svc_workspace.id,
        )
    assert exc.value.code == ResourceToolErrorCode.INVALID_ARGUMENTS


@pytest.mark.anyio
async def test_lookup_rows_can_match_null(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)], workspace_id=svc_workspace.id
    )

    args = await resource_tool_call_args(
        build.grants[_names(build)["lookup_rows"]],
        {"column": "title", "value": None},
        workspace_id=svc_workspace.id,
    )
    assert args["value"] is None
    assert "value" in args


@pytest.mark.anyio
async def test_binding_to_another_workspace_resource_fails(
    tables: TablesService,
) -> None:
    table = await _alerts(tables)

    with pytest.raises(ResourceToolError) as exc:
        await build_resource_tools(
            [_table_binding(table, ResourceAccess.READ)], workspace_id=uuid.uuid4()
        )
    assert exc.value.code == ResourceToolErrorCode.RESOURCE_NOT_FOUND


@pytest.mark.anyio
async def test_rename_and_recreate_cannot_redirect_grant(
    tables: TablesService, svc_workspace: Workspace, svc_role: Role
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)], workspace_id=svc_workspace.id
    )
    name = _names(build)["search_rows"]
    grant = build.grants[name]

    await tables.update_table(table, TableUpdate(name="alerts_archive"))
    await _alerts(tables, name="alerts")

    args = await resource_tool_call_args(grant, {}, workspace_id=svc_workspace.id)
    assert args["table"] == "alerts_archive"

    # Listing keeps the signed name but describes the pinned table.
    assert svc_role.organization_id is not None
    claims = MCPTokenClaims(
        workspace_id=svc_workspace.id,
        organization_id=svc_role.organization_id,
        session_id=uuid.uuid4(),
        allowed_actions=[],
        resource_grants=build.grants,
    )
    listed = {d.name: d for d in await list_resource_tools(claims)}
    assert "alerts_archive" in listed[name.replace(".", "__")].description

    await tables.delete_table(table)
    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(grant, {}, workspace_id=svc_workspace.id)
    assert exc.value.code == ResourceToolErrorCode.RESOURCE_NOT_FOUND


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("args", "code"),
    [
        ({"table": "other"}, ResourceToolErrorCode.PINNED_ARGUMENT),
        ({"paginate": False}, ResourceToolErrorCode.INVALID_ARGUMENTS),
        ({"unknown": 1}, ResourceToolErrorCode.INVALID_ARGUMENTS),
    ],
)
async def test_model_args_never_override_pinned_values(
    tables: TablesService,
    svc_workspace: Workspace,
    args: dict[str, object],
    code: ResourceToolErrorCode,
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)], workspace_id=svc_workspace.id
    )

    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            build.grants[_names(build)["search_rows"]],
            args,
            workspace_id=svc_workspace.id,
        )
    assert exc.value.code == code


@pytest.mark.anyio
async def test_case_tools_pin_case_id(
    session: AsyncSession, svc_admin_role: Role, svc_workspace: Workspace
) -> None:
    case = await CasesService(session=session, role=svc_admin_role).create_case(
        CaseCreate(
            summary="Phishing report",
            description="Reported by a user",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    build = await build_resource_tools(
        [
            ResourceBinding(
                kind=ResourceKind.CASE,
                resource_id=case.id,
                access=ResourceAccess.WRITE,
            )
        ],
        workspace_id=svc_workspace.id,
    )
    name = _names(build)["add_comment"]
    assert name.startswith(f"resource.case.case_{case.case_number:04d}_")
    grant = build.grants[name]

    args = await resource_tool_call_args(
        grant, {"content": "Looked at it"}, workspace_id=svc_workspace.id
    )
    assert args == {"content": "Looked at it", "case_id": str(case.id)}
    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            grant,
            {"content": "x", "case_id": str(uuid.uuid4())},
            workspace_id=svc_workspace.id,
        )
    assert exc.value.code == ResourceToolErrorCode.PINNED_ARGUMENT


def test_unknown_operation_is_rejected() -> None:
    forged = ResourceToolGrant(
        kind=ResourceKind.TABLE, resource_id=uuid.uuid4(), operation="drop_table"
    )

    with pytest.raises(ResourceToolError) as exc:
        granted_operation(forged)
    assert exc.value.code == ResourceToolErrorCode.UNKNOWN_OPERATION


@pytest.mark.anyio
async def test_update_row_is_scoped_to_its_table(tables: TablesService) -> None:
    """core.table.update_row cannot reach a row of another table by ID."""
    alerts = await _alerts(tables)
    other = await _alerts(tables, name="other")
    row = await tables.insert_row(other, TableRowInsert(data={"title": "secret"}))

    with pytest.raises(TracecatNotFoundError):
        await tables.update_row(alerts, row["id"], {"title": "overwritten"})
    assert (await tables.get_row(other, row["id"]))["title"] == "secret"


def test_resource_tools_inherit_their_action_approval() -> None:
    case_id = uuid.uuid4()
    grants = {
        f"resource.case.c_1.{operation}": ResourceToolGrant(
            kind=ResourceKind.CASE, resource_id=case_id, operation=operation
        )
        for operation in ("get", "update", "add_comment", "list_comments")
    }
    approvals = {
        "core.cases.update_case": True,
        "core.cases.create_comment": True,
        "resource.case.c_1.add_comment": False,
    }

    rules = resource_tool_approvals(
        grants, approvals, approval_defaults={"core.cases.list_comments"}
    )

    assert rules == {
        "resource.case.c_1.update": True,
        "resource.case.c_1.add_comment": False,
        "resource.case.c_1.list_comments": True,
    }


def test_approved_resource_calls_route_to_trusted_server() -> None:
    assert (
        _approved_internal_tool_name(
            "mcp__tracecat-registry__resource__table__alerts_1a2b3c4d__search_rows"
        )
        == "resource__table__alerts_1a2b3c4d__search_rows"
    )
    assert (
        _approved_internal_tool_name("resource.case.case_0001_1a2b3c4d.update")
        == "resource__case__case_0001_1a2b3c4d__update"
    )
    assert _approved_internal_tool_name("core.table.search_rows") is None


def test_merge_keeps_widest_access() -> None:
    resource_id = uuid.uuid4()
    read = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=resource_id, access=ResourceAccess.READ
    )
    write = read.model_copy(update={"access": ResourceAccess.WRITE})

    assert merge_resource_bindings([read], [write], [read]) == [write]


def test_bindings_never_become_allowed_actions() -> None:
    grant = ResourceToolGrant(
        kind=ResourceKind.TABLE, resource_id=uuid.uuid4(), operation="insert_row"
    )
    name = "resource.table.alerts_1a2b3c4d.insert_row"
    result = BuildToolDefsResult(
        tool_definitions={
            name: MCPToolDefinition(
                name=name, description="", parameters_json_schema={}
            ),
            "core.http_request": MCPToolDefinition(
                name="core.http_request", description="", parameters_json_schema={}
            ),
        },
        registry_lock=RegistryLock(
            origins={"tracecat_registry": "pinned-version"},
            actions={"core.table.insert_row": "tracecat_registry"},
        ),
        resource_grants={name: grant},
    )

    assert result.allowed_actions() == ["core.http_request"]


@pytest.mark.anyio
async def test_chat_labels_resource_tools_with_their_build_time_names(
    session: AsyncSession,
    tables: TablesService,
    svc_admin_role: Role,
    svc_workspace: Workspace,
) -> None:
    short = await _alerts(tables, name="alerts_q4")
    # Long enough that the tool name truncates it.
    long = await _alerts(tables, name="security_alerts_triage_for_q4_2026")
    case = await CasesService(session=session, role=svc_admin_role).create_case(
        CaseCreate(
            summary="Sensitive case summary",
            description="Sensitive description",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    build = await build_resource_tools(
        [
            _table_binding(short, ResourceAccess.READ),
            _table_binding(long, ResourceAccess.READ),
            ResourceBinding(
                kind=ResourceKind.CASE, resource_id=case.id, access=ResourceAccess.WRITE
            ),
        ],
        workspace_id=svc_workspace.id,
    )
    display_names = {
        short.id: "alerts_q4",
        long.id: "security_alerts_triage_for_q4_2026",
        case.id: f"CASE-{case.case_number:04d}",
    }
    comment_tool = next(
        name for name, grant in build.grants.items() if grant.operation == "add_comment"
    )
    message = UIMessage(
        id="m1",
        role="assistant",
        parts=[
            *(
                {
                    "type": f"tool-{name}",
                    "toolCallId": f"call-{i}",
                    "state": "output-available",
                    "input": {},
                    "output": "[]",
                }
                for i, name in enumerate(build.grants)
            ),
            {
                "type": "tool-core.cases.get_case",
                "toolCallId": "generic",
                "state": "input-available",
                "input": {},
            },
            {
                "type": "data-approval-request",
                "data": [{"tool_call_id": "a1", "tool_name": comment_tool}],
            },
        ],
    )
    names = ui_tool_names([message]) | {"resource.table.gone_deadbeef.search_rows"}

    labels = await resource_tool_labels(session, svc_workspace.id, names)
    attach_resource_tool_labels([message], labels)

    assert labels == {
        name: ResourceToolLabel(
            kind=grant.kind,
            operation=grant.operation,
            display_name=display_names[grant.resource_id],
        )
        for name, grant in build.grants.items()
    }
    parts: list[dict[str, Any]] = message.model_dump(mode="json")["parts"]
    first_tool = parts[0]["type"].removeprefix("tool-")
    assert parts[0]["callProviderMetadata"]["tracecat"]["resource"] == labels[
        first_tool
    ].model_dump(mode="json")
    assert "callProviderMetadata" not in parts[len(build.grants)]
    assert parts[-1]["data"][0]["resource"] == labels[comment_tool].model_dump(
        mode="json"
    )
    assert "Sensitive" not in message.model_dump_json()

    # A renamed table no longer generates the old name, so it gets no label.
    await tables.update_table(short, TableUpdate(name="alerts_q5"))
    renamed = await resource_tool_labels(session, svc_workspace.id, names)
    assert {label.display_name for label in renamed.values()} == {
        "security_alerts_triage_for_q4_2026",
        f"CASE-{case.case_number:04d}",
    }
