from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, cast

import pytest
from fastapi import HTTPException

from tracecat.agent.catalog import router as agent_catalog_router
from tracecat.agent.folders import router as agent_folder_router
from tracecat.agent.preset import router as agent_preset_router
from tracecat.agent.session import router as agent_session_router
from tracecat.agent.skill import router as skill_router
from tracecat.agent.skill.folders import router as skill_folder_router
from tracecat.agent.skill.tags import definitions_router as skill_tag_definitions_router
from tracecat.agent.skill.tags import router as skill_tags_router
from tracecat.agent.tags import definitions_router as agent_tag_definitions_router
from tracecat.auth.types import Role
from tracecat.cases.dropdowns import router as case_dropdowns_router
from tracecat.cases.durations import router as case_durations_router
from tracecat.cases.rows import router as case_rows_router
from tracecat.cases.tag_definitions import router as case_tag_definitions_router
from tracecat.cases.tags import internal_router as internal_case_tags_router
from tracecat.cases.tags import router as case_tags_router
from tracecat.cases.versions import router as case_versions_router
from tracecat.contexts import ctx_role
from tracecat.exceptions import ScopeDeniedError
from tracecat.forms import internal_router as internal_forms_router
from tracecat.forms import router as forms_router
from tracecat.integrations import router as integrations_router
from tracecat.invitations import router as invitations_router
from tracecat.organization import router as organization_router
from tracecat.registry.actions import router as registry_actions_router
from tracecat.registry.repositories import router as registry_repos_router
from tracecat.tables import router as tables_router
from tracecat.tables.folders import router as table_folder_router
from tracecat.triggers import router as triggers_router
from tracecat.vcs import router as vcs_router
from tracecat.workflow.executions import router as workflow_executions_router
from tracecat.workflow.store import router as workflow_store_router
from tracecat.workspaces import router as workspaces_router

type AsyncEndpoint = Callable[..., Awaitable[object]]


async def _assert_endpoint_requires_scope(
    endpoint: AsyncEndpoint, required_scopes: str | Sequence[str]
) -> None:
    allowed_scopes = (
        frozenset({required_scopes})
        if isinstance(required_scopes, str)
        else frozenset(required_scopes)
    )
    no_scope_role = Role(
        type="user",
        service_id="tracecat-api",
        scopes=frozenset(),
    )
    token = ctx_role.set(no_scope_role)
    try:
        with pytest.raises(ScopeDeniedError):
            await endpoint()
    finally:
        ctx_role.reset(token)

    allowed_role = Role(
        type="user",
        service_id="tracecat-api",
        scopes=allowed_scopes,
    )
    token = ctx_role.set(allowed_role)
    try:
        with pytest.raises(TypeError):
            await endpoint()
    finally:
        ctx_role.reset(token)


async def _assert_endpoint_requires_all_scopes(
    endpoint: AsyncEndpoint, required_scopes: Sequence[str]
) -> None:
    required = frozenset(required_scopes)

    for missing_scope in required:
        partial_role = Role(
            type="user",
            service_id="tracecat-api",
            scopes=required - {missing_scope},
        )
        token = ctx_role.set(partial_role)
        try:
            with pytest.raises(ScopeDeniedError):
                await endpoint()
        finally:
            ctx_role.reset(token)

    allowed_role = Role(
        type="user",
        service_id="tracecat-api",
        scopes=required,
    )
    token = ctx_role.set(allowed_role)
    try:
        with pytest.raises(TypeError):
            await endpoint()
    finally:
        ctx_role.reset(token)


async def _assert_endpoint_requires_any_scope(
    endpoint: AsyncEndpoint,
    *,
    allowed_scopes: Sequence[str],
    denied_scopes: Sequence[str] = (),
) -> None:
    no_scope_role = Role(
        type="user",
        service_id="tracecat-api",
        scopes=frozenset(),
    )
    token = ctx_role.set(no_scope_role)
    try:
        with pytest.raises(ScopeDeniedError):
            await endpoint()
    finally:
        ctx_role.reset(token)

    for denied_scope in denied_scopes:
        denied_role = Role(
            type="user",
            service_id="tracecat-api",
            scopes=frozenset({denied_scope}),
        )
        token = ctx_role.set(denied_role)
        try:
            with pytest.raises(ScopeDeniedError):
                await endpoint()
        finally:
            ctx_role.reset(token)

    for allowed_scope in allowed_scopes:
        allowed_role = Role(
            type="user",
            service_id="tracecat-api",
            scopes=frozenset({allowed_scope}),
        )
        token = ctx_role.set(allowed_role)
        try:
            with pytest.raises(TypeError):
                await endpoint()
        finally:
            ctx_role.reset(token)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (registry_repos_router.list_repository_versions, "org:registry:read"),
        (registry_repos_router.list_registry_repositories, "org:registry:read"),
        (registry_repos_router.get_registry_repository, "org:registry:read"),
        (registry_repos_router.list_repository_commits, "org:registry:read"),
        (registry_repos_router.compare_registry_versions, "org:registry:read"),
        (registry_repos_router.get_previous_registry_version, "org:registry:read"),
        (registry_repos_router.sync_registry_repository, "org:registry:update"),
        (registry_repos_router.create_registry_repository, "org:registry:create"),
        (registry_repos_router.update_registry_repository, "org:registry:update"),
        (registry_repos_router.delete_registry_repository, "org:registry:delete"),
        (registry_repos_router.promote_registry_version, "org:registry:update"),
        (registry_repos_router.delete_registry_version, "org:registry:delete"),
    ],
)
async def test_registry_repository_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (registry_actions_router.list_registry_actions, "org:registry:read"),
        (registry_actions_router.get_registry_action, "org:registry:read"),
    ],
)
async def test_registry_action_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (agent_preset_router.list_agent_presets, "agent:read"),
        (agent_preset_router.get_agent_preset, "agent:read"),
        (agent_preset_router.get_agent_preset_by_slug, "agent:read"),
        (agent_preset_router.list_agent_preset_versions, "agent:read"),
        (agent_preset_router.get_agent_preset_version, "agent:read"),
        (agent_preset_router.compare_agent_preset_versions, "agent:read"),
        (agent_preset_router.create_agent_preset, "agent:create"),
        (agent_preset_router.update_agent_preset, "agent:update"),
        (agent_preset_router.restore_agent_preset_version, "agent:update"),
        (agent_preset_router.delete_agent_preset, "agent:delete"),
    ],
)
async def test_agent_preset_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (agent_folder_router.get_directory, "agent:read"),
    ],
)
async def test_agent_folder_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (table_folder_router.get_directory, "table:read"),
        (table_folder_router.list_folders, "table:read"),
        (table_folder_router.create_folder, "table:create"),
        (table_folder_router.update_folder, "table:update"),
        (table_folder_router.move_folder, "table:update"),
        (table_folder_router.delete_folder, "table:delete"),
        (tables_router.move_table, "table:update"),
    ],
)
async def test_table_folder_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (skill_folder_router.get_directory, "agent:read"),
        (skill_router.list_skills, "agent:read"),
        (skill_router.move_skill, "agent:update"),
        (skill_tags_router.list_skill_tags, "agent:read"),
        (skill_tags_router.add_skill_tag, "agent:update"),
        (skill_tags_router.remove_skill_tag, "agent:update"),
    ],
)
async def test_skill_scope_guards(endpoint: AsyncEndpoint, required_scope: str) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "endpoint",
    [
        agent_catalog_router.list_catalog,
        agent_catalog_router.get_catalog_entry,
        agent_catalog_router.get_workspace_models,
        agent_catalog_router.get_workspace_model_access,
    ],
)
async def test_agent_catalog_read_scope_guards(endpoint: AsyncEndpoint) -> None:
    await _assert_endpoint_requires_scope(endpoint, "agent:read")


@pytest.mark.anyio
async def test_workspace_model_access_update_requires_agent_update() -> None:
    """Saving a workspace's model subset needs agent:update."""
    await _assert_endpoint_requires_scope(
        agent_catalog_router.update_workspace_model_access, "agent:update"
    )


@pytest.mark.anyio
async def test_agent_catalog_list_accepts_service_account_with_scope() -> None:
    # Managed service-account key is authorized by its granted scopes.
    endpoint = cast(AsyncEndpoint, agent_catalog_router.list_catalog)
    organization_id = uuid.uuid4()
    denied_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=organization_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"agent:create"}),
    )
    token = ctx_role.set(denied_role)
    try:
        with pytest.raises(ScopeDeniedError):
            await endpoint()
    finally:
        ctx_role.reset(token)

    allowed_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=organization_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )
    token = ctx_role.set(allowed_role)
    try:
        with pytest.raises(TypeError):
            await endpoint()
    finally:
        ctx_role.reset(token)


@pytest.mark.anyio
async def test_registry_repository_sync_accepts_service_account_with_scope() -> None:
    endpoint = cast(AsyncEndpoint, registry_repos_router.sync_registry_repository)
    organization_id = uuid.uuid4()
    denied_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=organization_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"org:registry:read"}),
    )
    token = ctx_role.set(denied_role)
    try:
        with pytest.raises(ScopeDeniedError):
            await endpoint()
    finally:
        ctx_role.reset(token)

    allowed_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=organization_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"org:registry:update"}),
    )
    token = ctx_role.set(allowed_role)
    try:
        with pytest.raises(TypeError):
            await endpoint()
    finally:
        ctx_role.reset(token)


@pytest.mark.anyio
async def test_list_org_members_accepts_service_account_with_scope() -> None:
    endpoint = cast(AsyncEndpoint, organization_router.list_org_members)
    organization_id = uuid.uuid4()
    denied_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=organization_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"org:rbac:read"}),
    )
    token = ctx_role.set(denied_role)
    try:
        with pytest.raises(ScopeDeniedError):
            await endpoint()
    finally:
        ctx_role.reset(token)

    allowed_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=organization_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"org:member:read"}),
    )
    token = ctx_role.set(allowed_role)
    try:
        with pytest.raises(TypeError):
            await endpoint()
    finally:
        ctx_role.reset(token)


@pytest.mark.anyio
async def test_agent_catalog_reads_reject_workspace_bound_service_accounts() -> None:
    # A tc_ws_sk_ key resolves on org routes; it must not see the org-wide catalog.
    workspace_id = uuid.uuid4()
    bound_role = Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        bound_workspace_id=workspace_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )
    session = cast(Any, None)  # Guard raises before the session is touched
    token = ctx_role.set(bound_role)
    try:
        with pytest.raises(HTTPException) as exc_info:
            await agent_catalog_router.list_catalog(role=bound_role, session=session)
        assert exc_info.value.status_code == 403

        with pytest.raises(HTTPException) as exc_info:
            await agent_catalog_router.get_catalog_entry(
                catalog_id=uuid.uuid4(), role=bound_role, session=session
            )
        assert exc_info.value.status_code == 403
    finally:
        ctx_role.reset(token)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (agent_tag_definitions_router.list_agent_tags, "agent:read"),
        (agent_tag_definitions_router.get_agent_tag, "agent:read"),
        (agent_tag_definitions_router.create_agent_tag, "agent:create"),
        (agent_tag_definitions_router.update_agent_tag, "agent:update"),
        (agent_tag_definitions_router.delete_agent_tag, "agent:delete"),
    ],
)
async def test_agent_tag_definition_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (skill_tag_definitions_router.list_skill_tags, "agent:read"),
        (skill_tag_definitions_router.get_skill_tag, "agent:read"),
        (skill_tag_definitions_router.create_skill_tag, "agent:create"),
        (skill_tag_definitions_router.update_skill_tag, "agent:update"),
        (skill_tag_definitions_router.delete_skill_tag, "agent:delete"),
    ],
)
async def test_skill_tag_definition_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
async def test_table_update_row_requires_table_update_scope() -> None:
    await _assert_endpoint_requires_scope(tables_router.update_row, "table:update")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "endpoint",
    [
        workspaces_router.list_workspaces,
        workspaces_router.search_workspaces,
    ],
)
async def test_workspace_collection_scope_guards(endpoint: AsyncEndpoint) -> None:
    await _assert_endpoint_requires_any_scope(
        endpoint,
        allowed_scopes=("org:read", "org:workspace:read", "workspace:read"),
        denied_scopes=("workflow:read",),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (
            case_durations_router.list_case_duration_definitions,
            "case:read",
        ),
        (
            case_durations_router.get_case_duration_definition,
            "case:read",
        ),
        (
            case_durations_router.get_case_duration_capabilities,
            "case:read",
        ),
        (
            case_durations_router.create_case_duration_definition,
            "case:create",
        ),
        (
            case_durations_router.update_case_duration_definition,
            "case:update",
        ),
        (
            case_durations_router.delete_case_duration_definition,
            "case:delete",
        ),
        (case_durations_router.list_case_durations, "case:read"),
        (case_durations_router.get_case_duration, "case:read"),
        (case_durations_router.create_case_duration, "case:create"),
        (case_durations_router.update_case_duration, "case:update"),
        (case_durations_router.delete_case_duration, "case:delete"),
    ],
)
async def test_case_duration_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (case_versions_router.list_case_versions, "case:read"),
        (case_versions_router.compare_case_version, "case:read"),
        (case_versions_router.restore_case_version, "case:update"),
    ],
)
async def test_case_version_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (case_tag_definitions_router.list_case_tags, "case:read"),
        (case_tag_definitions_router.get_case_tag, "case:read"),
        (case_tag_definitions_router.create_case_tag, "case:create"),
        (case_tag_definitions_router.update_case_tag, "case:update"),
        (case_tag_definitions_router.delete_case_tag, "case:delete"),
    ],
)
async def test_case_tag_definition_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (case_tags_router.list_tags, "case:read"),
        (case_tags_router.add_tag, "case:update"),
        (case_tags_router.remove_tag, "case:update"),
        (internal_case_tags_router.list_tags, "case:read"),
        (internal_case_tags_router.add_tag, "case:update"),
        (internal_case_tags_router.remove_tag, "case:update"),
    ],
)
async def test_case_tag_assignment_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (agent_session_router.get_pending_session_count, "agent:read"),
        (agent_session_router.search_sessions, "agent:read"),
    ],
)
async def test_agent_session_search_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (organization_router.get_organization_entitlements, "org:read"),
        (organization_router.get_organization_limits, "org:read"),
    ],
)
async def test_organization_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (invitations_router.revoke_invitation, "org:member:invite"),
    ],
)
async def test_invitations_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scopes"),
    [
        (
            workflow_store_router.publish_workflow,
            ("workflow:update", "workspace_sync:push"),
        ),
    ],
)
async def test_workflow_store_scope_guards(
    endpoint: AsyncEndpoint, required_scopes: str | Sequence[str]
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scopes)


@pytest.mark.anyio
async def test_list_workflow_repositories_requires_workspace_sync_read_or_update() -> (
    None
):
    await _assert_endpoint_requires_any_scope(
        workflow_store_router.list_workflow_repositories,
        allowed_scopes=("workspace_sync:read", "workspace_sync:update"),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "endpoint",
    [
        workflow_store_router.list_workflow_commits,
        workflow_store_router.list_workflow_branches,
    ],
)
async def test_workflow_sync_read_endpoints_accept_push_or_pull_scope(
    endpoint: AsyncEndpoint,
) -> None:
    await _assert_endpoint_requires_any_scope(
        endpoint,
        allowed_scopes=("workspace_sync:pull", "workspace_sync:push"),
    )


@pytest.mark.anyio
async def test_pull_workflows_requires_pull_scope() -> None:
    await _assert_endpoint_requires_scope(
        workflow_store_router.pull_workflows, "workspace_sync:pull"
    )
    endpoint = cast(AsyncEndpoint, workflow_store_router.pull_workflows)
    token = ctx_role.set(
        Role(
            type="user",
            service_id="tracecat-api",
            scopes=frozenset({"workspace_sync:push"}),
        )
    )
    try:
        with pytest.raises(ScopeDeniedError):
            await endpoint()
    finally:
        ctx_role.reset(token)


@pytest.mark.anyio
async def test_publish_workflow_requires_push_scope() -> None:
    endpoint = cast(AsyncEndpoint, workflow_store_router.publish_workflow)

    for denied_scopes in [
        frozenset(),
        frozenset({"workflow:update"}),
        frozenset({"workspace_sync:pull"}),
        frozenset({"workspace_sync:push"}),
        frozenset({"workflow:update", "workspace_sync:pull"}),
    ]:
        token = ctx_role.set(
            Role(
                type="user",
                service_id="tracecat-api",
                scopes=denied_scopes,
            )
        )
        try:
            with pytest.raises(ScopeDeniedError):
                await endpoint()
        finally:
            ctx_role.reset(token)

    for allowed_scopes in [
        frozenset({"workflow:update", "workspace_sync:push"}),
    ]:
        token = ctx_role.set(
            Role(
                type="user",
                service_id="tracecat-api",
                scopes=allowed_scopes,
            )
        )
        try:
            with pytest.raises(TypeError):
                await endpoint()
        finally:
            ctx_role.reset(token)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (workflow_executions_router.cancel_workflow_execution, "workflow:terminate"),
        (workflow_executions_router.terminate_workflow_execution, "workflow:terminate"),
    ],
)
async def test_workflow_execution_stop_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (case_dropdowns_router.list_dropdown_definitions, "case:read"),
        (case_dropdowns_router.create_dropdown_definition, "case:create"),
        (case_dropdowns_router.get_dropdown_definition, "case:read"),
        (case_dropdowns_router.update_dropdown_definition, "case:update"),
        (case_dropdowns_router.delete_dropdown_definition, "case:delete"),
        (case_dropdowns_router.add_dropdown_option, "case:create"),
        (case_dropdowns_router.update_dropdown_option, "case:update"),
        (case_dropdowns_router.delete_dropdown_option, "case:delete"),
        (case_dropdowns_router.reorder_dropdown_options, "case:update"),
        (case_dropdowns_router.list_case_dropdown_values, "case:read"),
        (case_dropdowns_router.set_case_dropdown_value, "case:update"),
        (case_rows_router.list_case_rows, "case:read"),
        (case_rows_router.list_case_linked_tables, "case:read"),
        (case_rows_router.link_case_row, "case:update"),
        (case_rows_router.batch_link_case_rows, "case:update"),
        (case_rows_router.batch_unlink_case_rows, "case:update"),
        (case_rows_router.unlink_case_row, "case:update"),
        (case_rows_router.list_linked_cases, "case:read"),
    ],
)
async def test_case_scope_guards(endpoint: AsyncEndpoint, required_scope: str) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
async def test_insert_case_row_requires_case_update_and_table_create() -> None:
    await _assert_endpoint_requires_all_scopes(
        case_rows_router.insert_case_row,
        ("case:update", "table:create"),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (integrations_router.list_integrations, "integration:read"),
        (integrations_router.get_integration, "integration:read"),
        (integrations_router.connect_provider, "integration:update"),
        (integrations_router.disconnect_integration, "integration:update"),
        (integrations_router.delete_integration, "integration:delete"),
        (integrations_router.test_connection, "integration:update"),
        (integrations_router.update_integration, "integration:update"),
        (integrations_router.create_custom_provider, "integration:create"),
        (integrations_router.list_providers, "integration:read"),
        (integrations_router.get_provider, "integration:read"),
        (integrations_router.list_mcp_integrations, "integration:read"),
        (integrations_router.get_mcp_integration, "integration:read"),
        (integrations_router.update_mcp_integration, "integration:update"),
        (integrations_router.delete_mcp_integration, "integration:delete"),
    ],
)
async def test_integration_scope_guards(
    endpoint: AsyncEndpoint, required_scope: str
) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "endpoint",
    [
        integrations_router.create_mcp_integration,
        integrations_router.connect_platform_mcp_catalog,
        integrations_router.connect_mcp_integration,
    ],
)
async def test_mcp_create_scope_guards(endpoint: AsyncEndpoint) -> None:
    await _assert_endpoint_requires_all_scopes(
        endpoint,
        ("integration:create", "integration:read"),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scopes"),
    [
        (triggers_router.list_event_sources, ("trigger:read",)),
        (triggers_router.create_event_source, ("trigger:create",)),
        (triggers_router.get_event_source, ("trigger:read",)),
        (triggers_router.update_event_source, ("trigger:update",)),
        (triggers_router.list_triggers, ("trigger:read",)),
        (triggers_router.create_trigger, ("trigger:create",)),
        (triggers_router.get_trigger, ("trigger:read",)),
        (triggers_router.update_trigger, ("trigger:update",)),
        (triggers_router.delete_trigger, ("trigger:delete",)),
        (triggers_router.create_trigger_binding, ("trigger:update",)),
        (triggers_router.update_trigger_binding, ("trigger:update",)),
        (triggers_router.delete_trigger_binding, ("trigger:delete",)),
    ],
)
async def test_trigger_scope_guards(
    endpoint: AsyncEndpoint, required_scopes: tuple[str, ...]
) -> None:
    await _assert_endpoint_requires_all_scopes(endpoint, required_scopes)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scopes"),
    [
        (forms_router.list_forms, ("form:read",)),
        (forms_router.create_form, ("form:create",)),
        (forms_router.get_form, ("form:read",)),
        (forms_router.update_form, ("form:update",)),
        (forms_router.delete_form, ("form:delete",)),
        (forms_router.validate_form, ("form:read",)),
        (forms_router.render_form, ("form:read",)),
        (forms_router.search_form_users, ("form:read",)),
        (forms_router.submit_form, ("form:read", "form:submit")),
        (forms_router.upload_form_file, ("form:read", "form:submit")),
        (forms_router.download_form_file, ("form:read",)),
        (forms_router.list_form_submissions, ("form:submission:read",)),
        (forms_router.get_form_submission, ("form:read",)),
        (forms_router.delete_form_submission, ("form:submission:delete",)),
        (internal_forms_router.list_forms, ("form:read",)),
        (internal_forms_router.get_form, ("form:read",)),
        (internal_forms_router.upsert_form, ("form:create", "form:update")),
        (internal_forms_router.list_submissions, ("form:submission:read",)),
        (internal_forms_router.get_submission, ("form:submission:read",)),
        (internal_forms_router.delete_submission, ("form:submission:delete",)),
        (internal_forms_router.download_file, ("form:submission:read",)),
    ],
)
async def test_form_scope_guards(
    endpoint: AsyncEndpoint, required_scopes: tuple[str, ...]
) -> None:
    await _assert_endpoint_requires_all_scopes(endpoint, required_scopes)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("endpoint", "required_scope"),
    [
        (vcs_router.github_app_install_callback, "org:vcs:update"),
        (vcs_router.save_github_app_credentials, "org:vcs:update"),
        (vcs_router.delete_github_app_credentials, "org:vcs:delete"),
        (vcs_router.get_github_app_credentials_status, "org:vcs:read"),
        (vcs_router.save_gitlab_token_credentials, "org:vcs:update"),
        (vcs_router.delete_gitlab_token_credentials, "org:vcs:delete"),
        (vcs_router.get_gitlab_token_credentials_status, "org:vcs:read"),
        (vcs_router.save_bitbucket_token_credentials, "org:vcs:update"),
        (vcs_router.delete_bitbucket_token_credentials, "org:vcs:delete"),
        (vcs_router.get_bitbucket_token_credentials_status, "org:vcs:read"),
        (vcs_router.save_bitbucket_data_center_token_credentials, "org:vcs:update"),
        (vcs_router.delete_bitbucket_data_center_token_credentials, "org:vcs:delete"),
        (vcs_router.get_bitbucket_data_center_token_credentials_status, "org:vcs:read"),
    ],
)
async def test_vcs_scope_guards(endpoint: AsyncEndpoint, required_scope: str) -> None:
    await _assert_endpoint_requires_scope(endpoint, required_scope)


@pytest.mark.anyio
async def test_update_workspace_accepts_workspace_or_git_sync_crud_scopes() -> None:
    from tracecat.workspaces import router as workspaces_router

    await _assert_endpoint_requires_any_scope(
        workspaces_router.update_workspace,
        allowed_scopes=(
            "workspace:update",
            "workspace_sync:update",
            "workspace_sync:delete",
        ),
    )
