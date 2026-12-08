from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.service import AuditService
from tracecat.auth.types import Role
from tracecat.exceptions import TracecatNotFoundError
from tracecat.variables.schemas import VariableCreate, VariableSearch, VariableUpdate
from tracecat.variables.service import VariablesService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture
async def service(session: AsyncSession, svc_role: Role) -> VariablesService:
    return VariablesService(session=session, role=svc_role)


@pytest.fixture
def variable_create_params() -> VariableCreate:
    return VariableCreate(
        name="api_config",
        description="Primary API configuration",
        values={"base_url": "https://example.com", "token": "abc123"},
        environment="test",
    )


@pytest.mark.anyio
class TestVariablesService:
    async def test_create_and_get_variable(
        self, service: VariablesService, variable_create_params: VariableCreate
    ) -> None:
        created = await service.create_variable(variable_create_params)
        assert created.name == variable_create_params.name
        assert created.values == variable_create_params.values

        fetched = await service.get_variable_by_name(variable_create_params.name)
        assert fetched.name == variable_create_params.name
        assert fetched.values == variable_create_params.values
        assert fetched.environment == variable_create_params.environment

    async def test_update_variable(
        self, service: VariablesService, variable_create_params: VariableCreate
    ) -> None:
        created = await service.create_variable(variable_create_params)

        variable = await service.get_variable(created.id)
        updated = await service.update_variable(
            variable,
            VariableUpdate(
                values={"base_url": "https://api.example.com", "timeout": 30}
            ),
        )
        assert updated.values == {
            "base_url": "https://api.example.com",
            "timeout": 30,
        }

    async def test_delete_variable(
        self, service: VariablesService, variable_create_params: VariableCreate
    ) -> None:
        created = await service.create_variable(variable_create_params)

        variable = await service.get_variable(created.id)
        await service.delete_variable(variable)

        with pytest.raises(TracecatNotFoundError):
            await service.get_variable(created.id)

    async def test_list_variables_filters_environment(
        self, service: VariablesService, variable_create_params: VariableCreate
    ) -> None:
        await service.create_variable(variable_create_params)
        await service.create_variable(
            VariableCreate(
                name="api_config_prod",
                description="Prod config",
                values={"base_url": "https://prod.example.com"},
                environment="prod",
            )
        )

        all_variables = await service.list_variables()
        assert {var.environment for var in all_variables} >= {"test", "prod"}

        test_variables = await service.list_variables(environment="test")
        assert all(var.environment == "test" for var in test_variables)
        assert any(var.name == variable_create_params.name for var in test_variables)

    async def test_search_variables(
        self, service: VariablesService, variable_create_params: VariableCreate
    ) -> None:
        created = await service.create_variable(variable_create_params)

        results = await service.search_variables(
            VariableSearch(names={variable_create_params.name}, environment="test")
        )
        assert len(results) == 1
        assert results[0].id == created.id


@pytest.mark.anyio
async def test_variable_audit_events_carry_name_and_key_names(
    service: VariablesService, variable_create_params: VariableCreate
) -> None:
    with patch.object(AuditService, "create_event", AsyncMock()) as create_event:
        created = await service.create_variable(variable_create_params)
        await service.update_variable(created, VariableUpdate(values={"timeout": 30}))
        await service.delete_variable(created)

    data_by_action = {
        call.kwargs["action"]: call.kwargs["data"]
        for call in create_event.await_args_list
        if call.kwargs["status"] == AuditEventStatus.SUCCESS
    }
    assert data_by_action["create"] == {
        "variable_name": "api_config",
        "key_names": ["base_url", "token"],
    }
    assert data_by_action["update"] == {
        "variable_name": "api_config",
        "key_names": ["timeout"],
        "changed_fields": ["values"],
    }
    assert data_by_action["delete"] == {
        "variable_name": "api_config",
        "key_names": ["timeout"],
    }


@pytest.mark.anyio
async def test_read_variable_by_name_audits_only_the_actor_read(
    service: VariablesService, variable_create_params: VariableCreate
) -> None:
    created = await service.create_variable(variable_create_params)

    with patch.object(AuditService, "create_event", AsyncMock()) as create_event:
        await service.get_variable_by_name(created.name, environment="test")
        assert create_event.await_count == 0
        variable = await service.read_variable_by_name(created.name, environment="test")

    assert variable.id == created.id
    create_event.assert_awaited_once_with(
        resource_type="workspace_variable",
        action="read",
        resource_id=created.id,
        data={"variable_name": "api_config", "key_names": ["base_url", "token"]},
    )
