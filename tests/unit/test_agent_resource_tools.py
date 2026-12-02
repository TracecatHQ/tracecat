"""Resource-bound agent tools: generation, pinning and call-time checks."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, get_type_hints
from unittest.mock import MagicMock

import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.agent.activities import BuildToolDefsResult
from tracecat_ee.agent.workflows.durable import _approved_internal_tool_name
from tracecat_registry.core import cases as core_cases
from tracecat_registry.core import table as core_table

from tracecat.agent.common.types import MCPToolDefinition
from tracecat.agent.mcp.utils import canonical_mcp_tool_name
from tracecat.agent.resources import tools
from tracecat.agent.resources.enums import (
    ResourceAccess,
    ResourceKind,
    ResourceToolErrorCode,
)
from tracecat.agent.resources.exceptions import ResourceToolError
from tracecat.agent.resources.kinds import RESOURCE_KINDS, granted_operation
from tracecat.agent.resources.names import resource_id_hash
from tracecat.agent.resources.policy import (
    resource_rule_names,
    resource_tool_approvals,
    without_stale_resource_rules,
)
from tracecat.agent.resources.tools import (
    ResourceToolBuild,
    build_resource_tools,
    list_resource_tools,
    resolve_resource_tool_call,
    resource_tool_call_args,
)
from tracecat.agent.resources.types import (
    ResourceBinding,
    ResourceOperation,
    ResourceToolCall,
    ResourceToolGrant,
    merge_resource_bindings,
)
from tracecat.agent.tokens import MCPTokenClaims
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CasesService
from tracecat.db.models import Table, Workspace
from tracecat.exceptions import TracecatNotFoundError
from tracecat.registry.constants import ReservedToolNamespace, reserved_tool_namespace
from tracecat.registry.lock.types import RegistryLock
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
async def test_read_binding_generates_only_read_tools(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)

    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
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
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )

    names = _names(build)
    insert = build.definitions[names["insert_row"]]
    assert insert.parameters_json_schema["additionalProperties"] is False
    assert "table" not in insert.parameters_json_schema["properties"]
    row = _schema(insert, "row_data")
    assert row["properties"] == {
        "title": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "score": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
    }
    assert row["additionalProperties"] is False
    assert granted_operation(build.grants[names["update_row"]]).action == (
        "core.table.update_row"
    )


@pytest.mark.anyio
async def test_row_data_passes_through_for_the_tables_service_to_validate(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )
    grant = build.grants[_names(build)["update_row"]]
    row_id = str(uuid.uuid4())

    # Clearing a nullable column and exact decimals reach the service unchanged.
    for row_data in ({"score": None}, {"score": "12345678901234567890.123456"}):
        args = await resource_tool_call_args(
            grant,
            {"row_id": row_id, "row_data": row_data},
            workspace_id=svc_workspace.id,
        )
        assert args == {"row_id": row_id, "row_data": row_data, "table": "alerts"}

    with pytest.raises(ResourceToolError) as exc:
        await resource_tool_call_args(
            grant, {"row_id": row_id, "extra": 1}, workspace_id=svc_workspace.id
        )
    assert exc.value.code == ResourceToolErrorCode.INVALID_ARGUMENTS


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


def _schema_leaves(schema: Any) -> tuple[set[str], set[str]]:
    """JSON types and enum values anywhere in a schema."""
    types: set[str] = set()
    values: set[str] = set()
    if isinstance(schema, dict):
        match schema.get("type"):
            case str() as kind:
                types.add(kind)
            case list() as kinds:
                types.update(kinds)
        values.update(str(v) for v in schema.get("enum", ()))
        for child in schema.values():
            child_types, child_values = _schema_leaves(child)
            types |= child_types
            values |= child_values
    elif isinstance(schema, list):
        for child in schema:
            child_types, child_values = _schema_leaves(child)
            types |= child_types
            values |= child_values
    return types, values


_ACTION_MODULES = {"core.cases": core_cases, "core.table": core_table}


@pytest.mark.parametrize(
    "operation",
    [op for spec in RESOURCE_KINDS.values() for op in spec.operations],
    ids=lambda op: op.action,
)
def test_arguments_match_their_action_parameters(operation: ResourceOperation) -> None:
    namespace, function = operation.action.rsplit(".", 1)
    parameters = get_type_hints(vars(_ACTION_MODULES[namespace])[function])
    for name, field in operation.arguments.model_fields.items():
        assert name in parameters, f"{operation.action} has no '{name}'"
        assert _schema_leaves(
            TypeAdapter(field.annotation).json_schema()
        ) == _schema_leaves(TypeAdapter(parameters[name]).json_schema()), name


@pytest.mark.anyio
async def test_lookup_rows_can_match_null(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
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


@pytest.mark.anyio
async def test_resolve_resource_tool_call_pins_the_granted_table(
    tables: TablesService, svc_workspace: Workspace, svc_role: Role
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.READ)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )
    name = _names(build)["search_rows"]
    assert svc_role.organization_id is not None
    claims = MCPTokenClaims(
        workspace_id=svc_workspace.id,
        organization_id=svc_role.organization_id,
        session_id=uuid.uuid4(),
        allowed_actions=[],
        resource_grants=build.grants,
    )

    call = await resolve_resource_tool_call(name, {"search_term": "x"}, claims)

    assert call == ResourceToolCall(
        action="core.table.search_rows",
        args=await resource_tool_call_args(
            build.grants[name], {"search_term": "x"}, workspace_id=svc_workspace.id
        ),
    )
    assert call.args["table"] == "alerts"
    assert call.args["search_term"] == "x"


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
        scopes=_ALL_SCOPES,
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

    # Action parameters a resource tool does not expose stay unreachable.
    update = build.grants[_names(build)["update"]]
    for grant_, hidden in (
        (grant, {"content": "x", "workflow_id": str(uuid.uuid4())}),
        (update, {"verdict": "true_positive"}),
    ):
        with pytest.raises(ResourceToolError) as exc:
            await resource_tool_call_args(grant_, hidden, workspace_id=svc_workspace.id)
        assert exc.value.code == ResourceToolErrorCode.INVALID_ARGUMENTS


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
async def test_plain_dollar_and_braces_text_is_allowed(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    table = await _alerts(tables)
    build = await build_resource_tools(
        [_table_binding(table, ResourceAccess.WRITE)],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )
    text = "costs $5 for {{ name }} or ${ x } or $ {{ y }}"

    args = await resource_tool_call_args(
        build.grants[_names(build)["insert_row"]],
        {"row_data": {"title": text}},
        workspace_id=svc_workspace.id,
    )
    assert args["row_data"] == {"title": text}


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
async def test_approval_rules_survive_a_table_rename(
    tables: TablesService, svc_workspace: Workspace
) -> None:
    alerts = await _alerts(tables, name="alerts_q4")
    binding = _table_binding(alerts, ResourceAccess.WRITE)
    before = await build_resource_tools(
        [binding], workspace_id=svc_workspace.id, scopes=_ALL_SCOPES
    )
    old_insert = next(
        name for name, g in before.grants.items() if g.operation == "insert_row"
    )
    old_search = next(
        name for name, g in before.grants.items() if g.operation == "search_rows"
    )
    approvals = {old_insert: True, old_search: False}

    await tables.update_table(alerts, TableUpdate(name="alerts_q5"))
    after = await build_resource_tools(
        [binding], workspace_id=svc_workspace.id, scopes=_ALL_SCOPES
    )
    assert old_insert not in after.grants
    new_insert = next(
        name for name, g in after.grants.items() if g.operation == "insert_row"
    )
    new_search = next(
        name for name, g in after.grants.items() if g.operation == "search_rows"
    )

    rules = resource_tool_approvals(
        after.grants, approvals, approval_defaults={"core.table.search_rows"}
    )
    assert rules[new_insert] is True
    assert rules[new_search] is False

    # A rule under the current name wins over one under an older name.
    rules = resource_tool_approvals(
        after.grants, {**approvals, new_insert: False}, approval_defaults=()
    )
    assert rules[new_insert] is False


def test_rule_names_list_own_name_then_older_names_asking_first() -> None:
    current = "resource.table.alerts_1a2b3c4d.insert_row"
    approvals = {
        "resource.table.a_old_1a2b3c4d.insert_row": False,
        "resource.table.b_old_1a2b3c4d.insert_row": True,
        # Another operation or resource never governs this tool.
        "resource.table.a_old_1a2b3c4d.search_rows": True,
        "resource.table.alerts_9f8e7d6c.insert_row": True,
        "core.table.insert_row": False,
    }

    assert resource_rule_names(current, approvals) == [
        current,
        "resource.table.b_old_1a2b3c4d.insert_row",
        "resource.table.a_old_1a2b3c4d.insert_row",
    ]
    assert resource_rule_names("core.table.insert_row", approvals) == [
        "core.table.insert_row"
    ]


def test_without_stale_resource_rules_match_generated_tools_by_id_hash() -> None:
    bound_id, unbound_id = uuid.uuid4(), uuid.uuid4()
    bound = f"resource.table.renamed_{resource_id_hash(bound_id)}.search_rows"
    unbound = f"resource.table.alerts_{resource_id_hash(unbound_id)}.search_rows"
    wrong_kind = f"resource.case.c_{resource_id_hash(bound_id)}.get"
    write_tool = f"resource.table.renamed_{resource_id_hash(bound_id)}.insert_row"
    approvals = {
        bound: True,
        unbound: True,
        wrong_kind: True,
        write_tool: True,
        "core.x": True,
    }
    read = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=bound_id, access=ResourceAccess.READ
    )
    write = read.model_copy(update={"access": ResourceAccess.WRITE})

    # Read access does not generate the write tool, so its rule is stale.
    assert without_stale_resource_rules(approvals, [read]) == {
        bound: True,
        "core.x": True,
    }
    # Any binding granting write keeps it.
    assert without_stale_resource_rules(approvals, [read, write]) == {
        bound: True,
        write_tool: True,
        "core.x": True,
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


_ROUTED_SPELLINGS = [
    ("resource.table.alerts_1a2b3c4d.insert_row", ReservedToolNamespace.RESOURCE),
    (
        "resource__table__alerts_1a2b3c4d__insert_row",
        ReservedToolNamespace.RESOURCE,
    ),
    (
        "mcp__tracecat-registry__resource__case__c_1a2b3c4d__get",
        ReservedToolNamespace.RESOURCE,
    ),
    (
        "mcp.tracecat-registry.resource.case.c_1a2b3c4d.get",
        ReservedToolNamespace.RESOURCE,
    ),
    ("mcp.tracecat_registry.internal.tasks.list", ReservedToolNamespace.INTERNAL),
    ("mcp__tracecat_registry__internal__tasks__list", ReservedToolNamespace.INTERNAL),
    ("internal__builder__update_preset", ReservedToolNamespace.INTERNAL),
    ("core.table.insert_row", None),
    ("mcp__tracecat-registry__core__http_request", None),
    ("mcp__linear__resource", None),
    ("mcp__linear__resource__table", None),
    ("resource", None),
]


@pytest.mark.parametrize(("name", "namespace"), _ROUTED_SPELLINGS)
def test_reserved_namespace_reads_every_routed_spelling(
    name: str, namespace: ReservedToolNamespace | None
) -> None:
    assert reserved_tool_namespace(name) is namespace


@pytest.mark.parametrize(("name", "namespace"), _ROUTED_SPELLINGS)
def test_reserved_namespace_agrees_with_authorized_name(
    name: str, namespace: ReservedToolNamespace | None
) -> None:
    head, dot, _ = canonical_mcp_tool_name(name).partition(".")
    authorized = head if dot and head in set(ReservedToolNamespace) else None
    assert authorized == namespace


@pytest.mark.anyio
async def test_descriptions_say_template_expressions_are_rejected(
    session: AsyncSession,
    tables: TablesService,
    svc_admin_role: Role,
    svc_workspace: Workspace,
) -> None:
    table = await _alerts(tables)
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
            _table_binding(table, ResourceAccess.READ),
            ResourceBinding(
                kind=ResourceKind.CASE, resource_id=case.id, access=ResourceAccess.READ
            ),
        ],
        workspace_id=svc_workspace.id,
        scopes=_ALL_SCOPES,
    )

    notes = {
        build.grants[name].operation: "${{" in definition.description
        for name, definition in build.definitions.items()
    }
    # Tools without arguments have nothing to warn about.
    assert notes == {
        "search_rows": True,
        "lookup_rows": True,
        "get": False,
        "list_comments": False,
    }
