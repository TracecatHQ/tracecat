"""HTTP-level tests for registry actions endpoints."""

import asyncio
from collections.abc import Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from cachetools import LRUCache, TTLCache
from fastapi import status
from fastapi.testclient import TestClient

import tracecat.auth.credentials as auth_credentials_module
import tracecat.registry.actions.service as registry_actions_service
from tracecat.auth.types import Role
from tracecat.exceptions import RegistryError
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.registry.actions.types import IndexEntry


@pytest.fixture(autouse=True)
def empty_registry_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test without registry state cached by an earlier one."""
    monkeypatch.setattr(
        registry_actions_service,
        "_registry_states",
        TTLCache(
            maxsize=registry_actions_service.REGISTRY_STATE_CACHE_MAX_ORGS,
            ttl=registry_actions_service.REGISTRY_STATE_CACHE_TTL_SECONDS,
        ),
    )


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


@contextmanager
def _uncached_list_service(
    list_actions: Callable[..., Awaitable[list]],
    *,
    cache_bytes: int = 1024 * 1024,
) -> Iterator[AsyncMock]:
    """Run against an empty list cache, with the index read replaced."""
    with (
        patch.object(
            registry_actions_service,
            "_action_lists",
            LRUCache(maxsize=cache_bytes, getsizeof=len),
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
            new=AsyncMock(side_effect=list_actions),
        ) as mock_list,
    ):
        yield mock_list


def _list_task(role: Role) -> asyncio.Task[bytes]:
    return asyncio.create_task(
        RegistryActionsService(AsyncMock(), role=role).list_minimal_actions_json()
    )


@pytest.mark.anyio
async def test_concurrent_list_misses_build_the_list_once(
    test_admin_role: Role,
) -> None:
    """A storm on a cold cache reads the index once, not once per request."""
    release = asyncio.Event()

    async def slow_list(*, include_locked: bool) -> list:
        await release.wait()
        return []

    with _uncached_list_service(slow_list) as mock_list:
        tasks = [_list_task(test_admin_role) for _ in range(10)]
        await asyncio.sleep(0)
        release.set()
        payloads = await asyncio.gather(*tasks)

    assert payloads == [b"[]"] * 10
    mock_list.assert_awaited_once()
    assert registry_actions_service._action_list_fills == {}


@pytest.mark.anyio
async def test_failed_fill_hands_over_to_one_waiter(
    test_admin_role: Role,
) -> None:
    """After a failed fill, callers that arrive later still share one fill."""
    fail_first = asyncio.Event()
    waiter_filling = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def list_actions(*, include_locked: bool) -> list:
        nonlocal calls
        calls += 1
        if calls == 1:
            await fail_first.wait()
            raise RegistryError("index read failed")
        waiter_filling.set()
        await release.wait()
        return []

    with _uncached_list_service(list_actions) as mock_list:
        first = _list_task(test_admin_role)
        waiter = _list_task(test_admin_role)
        for _ in range(10):
            await asyncio.sleep(0)
        # The first fill fails while the waiter is queued on its lock.
        fail_first.set()
        await waiter_filling.wait()
        late = _list_task(test_admin_role)
        for _ in range(10):
            await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, waiter, late, return_exceptions=True)

    assert isinstance(results[0], RegistryError)
    assert results[1:] == [b"[]", b"[]"]
    assert mock_list.await_count == 2
    assert registry_actions_service._action_list_fills == {}


@pytest.mark.anyio
async def test_list_larger_than_the_cache_is_served_uncached(
    test_admin_role: Role,
) -> None:
    entry = IndexEntry(
        id=uuid4(),
        namespace="core.cases",
        name="create_case",
        action_type="udf",
        description="Create a case",
        default_title="Create case",
        display_group="Cases",
        options={},
    )

    async def list_actions(*, include_locked: bool) -> list:
        return [(entry, "tracecat_registry")]

    with _uncached_list_service(list_actions, cache_bytes=16) as mock_list:
        first = await _list_task(test_admin_role)
        second = await _list_task(test_admin_role)
        assert len(registry_actions_service._action_lists) == 0

    assert first == second
    assert len(first) > 16
    assert mock_list.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "old_read_ends_at",
    [
        pytest.param(2.0, id="newer-state-still-cached"),
        pytest.param(6.1, id="newer-state-expired"),
    ],
)
async def test_slow_state_read_never_outlives_the_ttl(
    test_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    old_read_ends_at: float,
) -> None:
    """A read that began before a sync and ends after it is never served."""
    now = 0.0
    monkeypatch.setattr(
        registry_actions_service,
        "_registry_states",
        TTLCache(
            maxsize=registry_actions_service.REGISTRY_STATE_CACHE_MAX_ORGS,
            ttl=registry_actions_service.REGISTRY_STATE_CACHE_TTL_SECONDS,
            timer=lambda: now,
        ),
    )
    repo_id = uuid4()
    old_repos = ((repo_id, "tracecat_registry", uuid4()),)
    new_repos = ((repo_id, "tracecat_registry", uuid4()),)
    old_read_started = asyncio.Event()
    release_old_read = asyncio.Event()
    calls = 0

    async def repository_states() -> tuple:
        nonlocal calls
        calls += 1
        if calls == 1:
            old_read_started.set()
            await release_old_read.wait()
            return old_repos
        return new_repos

    with (
        patch.object(
            registry_actions_service,
            "_action_lists",
            LRUCache(maxsize=1024 * 1024, getsizeof=len),
        ),
        patch.object(
            RegistryActionsService,
            "_current_repository_states",
            new=AsyncMock(side_effect=repository_states),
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
            new=AsyncMock(return_value=[]),
        ),
    ):
        # The old read starts at t=0 and stalls.
        slow = _list_task(test_admin_role)
        await old_read_started.wait()
        # A sync lands; at t=1 a later request reads and publishes it.
        now = 1.0
        await _list_task(test_admin_role)
        now = old_read_ends_at
        release_old_read.set()
        await slow
        # The next request must not be served the old read's state.
        await _list_task(test_admin_role)

    org_id = test_admin_role.organization_id
    assert org_id is not None
    assert registry_actions_service._registry_states[org_id].repositories == (new_repos)
