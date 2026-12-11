"""Resource-bound agent tools: generation, pinning and call-time checks."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.resources import tools
from tracecat.agent.resources.enums import (
    ResourceAccess,
    ResourceKind,
    ResourceToolErrorCode,
)
from tracecat.agent.resources.exceptions import ResourceToolError
from tracecat.agent.resources.policy import (
    resource_tool_approvals,
)
from tracecat.agent.resources.tools import (
    ResourceToolBuild,
    build_resource_tools,
    list_resource_tools,
    resource_tool_call_args,
)
from tracecat.agent.resources.types import (
    ResourceBinding,
    ResourceToolGrant,
)
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CasesService
from tracecat.db.models import Table, Workspace
from tracecat.exceptions import TracecatNotFoundError
from tracecat.tables.common import column_json_schema
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import (
    TableColumnCreate,
    TableCreate,
    TableRowInsert,
    TableUpdate,
)
from tracecat.tables.service import TablesService

pytestmark = pytest.mark.usefixtures("db")

_ALL_SCOPES = frozenset({"*"})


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
async def test_insert_schema_requires_non_nullable_columns_without_default(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await tables.create_table(
        TableCreate(
            name="assets",
            columns=[
                TableColumnCreate(name="host", type=SqlType.TEXT, nullable=False),
                TableColumnCreate(
                    name="tier", type=SqlType.SELECT, options=["gold", "silver"]
                ),
                TableColumnCreate(name="cost", type=SqlType.NUMERIC),
            ],
        )
    )
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )
    names = _names(build)

    insert = _schema(build.definitions[names["insert_row"]], "row_data")
    assert insert["required"] == ["host"]
    assert insert["properties"]["host"] == {"type": "string"}
    assert insert["properties"]["tier"]["anyOf"][0] == {
        "type": "string",
        "enum": ["gold", "silver"],
    }
    assert insert["properties"]["cost"]["anyOf"][0] == {"type": ["number", "string"]}
    assert "required" not in _schema(build.definitions[names["update_row"]], "row_data")


@pytest.mark.anyio
async def test_binding_to_another_workspace_resource_fails(
    tables: TablesService,
) -> None:
    table = await _alerts(tables)

    with pytest.raises(ResourceToolError) as exc:
        await build_resource_tools(
            [_table_binding(table, ResourceAccess.READ)],
            workspace_id=uuid.uuid4(),
            scopes=_ALL_SCOPES,
        )
    assert exc.value.code == ResourceToolErrorCode.RESOURCE_NOT_FOUND


@pytest.mark.anyio
async def test_rename_and_recreate_cannot_redirect_grant(
    tables: TablesService, svc_workspace: Workspace, svc_role: Role
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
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
        [_table_binding(table, ResourceAccess.READ)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )

    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            build.grants[_names(build)["search_rows"]],
            args,
            workspace_id=svc_workspace.id,
        )
    assert exc.value.code == code


_EXPR = "${{ FN.slice(SECRETS.synthetic.KEY, 0, 4) }}"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("operation", "args"),
    [
        ("search_rows", {"search_term": _EXPR}),
        ("lookup_rows", {"column": _EXPR, "value": "x"}),
        ("lookup_rows", {"column": "title", "value": _EXPR}),
        ("lookup_rows", {"column": "title", "value": {"k": [_EXPR]}}),
        ("lookup_rows", {"column": "title", "value": {_EXPR: 1}}),
        ("insert_row", {"row_data": {"title": _EXPR}}),
        ("insert_row", {"row_data": {_EXPR: "x"}}),
    ],
)
async def test_table_args_reject_template_expressions(
    tables: TablesService,
    svc_workspace: Workspace,
    operation: str,
    args: dict[str, Any],
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )

    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            build.grants[_names(build)[operation]], args, workspace_id=svc_workspace.id
        )
    assert exc.value.code == ResourceToolErrorCode.TEMPLATE_EXPRESSION


@pytest.mark.anyio
async def test_case_comment_rejects_template_expressions(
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
        scopes=_ALL_SCOPES,
    )

    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            build.grants[_names(build)["add_comment"]],
            {"content": f"see {_EXPR}"},
            workspace_id=svc_workspace.id,
        )
    assert exc.value.code == ResourceToolErrorCode.TEMPLATE_EXPRESSION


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


@pytest.mark.anyio
async def test_only_actions_the_invoker_can_execute_are_granted(
    tables: TablesService,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = await _alerts(tables)

    debug = MagicMock()
    monkeypatch.setattr(tools.logger, "debug", debug)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=frozenset({"action:core.table.search_rows:execute"}),
    )

    assert set(_names(build)) == {"search_rows"}
    assert set(build.definitions) == set(build.grants)
    dropped = {call.kwargs["action"] for call in debug.call_args_list}
    assert dropped == {
        "core.table.lookup_many",
        "core.table.insert_row",
        "core.table.update_row",
    }


@pytest.mark.anyio
async def test_unsupported_column_skips_only_the_tools_that_use_it(
    session: AsyncSession, tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)
    table.columns[0].type = "GEOMETRY"
    await session.flush()

    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )

    assert set(_names(build)) == {"search_rows", "lookup_rows"}
    assert set(build.definitions) == set(build.grants)


def test_non_nullable_json_column_excludes_null() -> None:
    assert column_json_schema(SqlType.JSONB, options=None, nullable=True) == {}
    schema = column_json_schema(SqlType.JSONB, options=None, nullable=False)
    assert "null" not in schema["type"]
