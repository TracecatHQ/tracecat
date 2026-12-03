"""HTTP-level tests for registry actions endpoints."""

import asyncio
from collections.abc import Generator
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from cachetools import LRUCache
from fastapi import status
from fastapi.testclient import TestClient

import tracecat.auth.credentials as auth_credentials_module
import tracecat.registry.actions.service as registry_actions_service
from tracecat.auth.types import Role
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.actions.types import IndexEntry


@pytest.fixture
def mock_role_acl_dependency(
    test_admin_role: Role,
) -> Generator[AsyncMock, None, None]:
    """Bypass RoleACL auth for registry action route tests."""
    with patch.object(
        auth_credentials_module, "_role_dependency", new_callable=AsyncMock
    ) as mock_role_dependency:
        mock_role_dependency.return_value = test_admin_role
        yield mock_role_dependency


@pytest.mark.anyio
async def test_list_registry_actions_include_locked_returns_availability_metadata(
    client: TestClient,
    test_admin_role: Role,
    mock_role_acl_dependency: AsyncMock,
) -> None:
    """Test GET /registry/actions supports include_locked."""

    entries = [
        (
            IndexEntry(
                id=uuid4(),
                namespace="core.cases",
                name="create_task",
                action_type="udf",
                description="Create a task",
                default_title="Create task",
                display_group="Cases",
                options={"required_entitlements": ["case_addons"]},
                missing_entitlements=("case_addons",),
            ),
            "tracecat_registry",
        )
    ]
    with (
        patch.object(
            registry_actions_service,
            "_action_lists",
            LRUCache(maxsize=1024 * 1024, getsizeof=len),
        ),
        patch.object(
            RegistryActionsService,
            "_current_repository_states",
            new=AsyncMock(return_value=((uuid4(), "tracecat_registry", uuid4()),)),
        ),
        patch.object(
            RegistryActionsService,
            "_get_enabled_entitlements",
            new=AsyncMock(return_value=set()),
        ),
        patch.object(
            RegistryActionsService,
            "_is_custom_registry_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            RegistryActionsService,
            "list_actions_from_index",
            new=AsyncMock(return_value=entries),
        ) as mock_list,
    ):
        response = client.get("/registry/actions", params={"include_locked": "true"})

    assert response.status_code == status.HTTP_200_OK
    payload = response.json()
    assert payload[0]["availability"] == {
        "locked": True,
        "missing_entitlements": ["case_addons"],
    }
    mock_list.assert_awaited_once_with(include_locked=True)


@pytest.mark.anyio
async def test_concurrent_list_misses_build_the_list_once(
    test_admin_role: Role,
) -> None:
    """A storm on a cold cache reads the index once, not once per request."""
    release = asyncio.Event()

    async def slow_list(*, include_locked: bool) -> list:
        await release.wait()
        return []

    with (
        patch.object(
            registry_actions_service,
            "_action_lists",
            LRUCache(maxsize=1024 * 1024, getsizeof=len),
        ),
        patch.object(
            RegistryActionsService,
            "_current_repository_states",
            new=AsyncMock(return_value=((uuid4(), "tracecat_registry", uuid4()),)),
        ),
        patch.object(
            RegistryActionsService,
            "_get_enabled_entitlements",
            new=AsyncMock(return_value=set()),
        ),
        patch.object(
            RegistryActionsService,
            "_is_custom_registry_enabled",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            RegistryActionsService,
            "list_actions_from_index",
            new=AsyncMock(side_effect=slow_list),
        ) as mock_list,
    ):
        tasks = [
            asyncio.create_task(
                RegistryActionsService(
                    AsyncMock(), role=test_admin_role
                ).list_minimal_actions_json()
            )
            for _ in range(10)
        ]
        await asyncio.sleep(0)
        release.set()
        payloads = await asyncio.gather(*tasks)

    assert payloads == [b"[]"] * 10
    mock_list.assert_awaited_once()
    assert registry_actions_service._action_list_fill_locks == {}
