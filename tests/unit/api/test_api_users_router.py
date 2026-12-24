import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import status
from fastapi.testclient import TestClient

from tests._route_utils import iter_effective_api_routes
from tracecat.api.app import app
from tracecat.auth.enums import CredentialChangeErrorCode
from tracecat.auth.router import current_active_user_token
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.auth.users import (
    CredentialChangeError,
    current_active_user,
    get_user_manager,
)
from tracecat.db.models import User


def test_fastapi_users_routes_set_authenticated_user_context() -> None:
    routes = [
        route
        for route in iter_effective_api_routes(app)
        if route.name.startswith("users:")
    ]

    route_names = {route.name for route in routes}
    assert route_names == {
        "users:current_user",
        "users:patch_current_user",
        "users:user",
        "users:patch_user",
        "users:delete_user",
    }

    for route in routes:
        dependency_names = {
            getattr(dependency.call, "__name__", None)
            for dependency in route.dependant.dependencies
        }
        assert "authenticated_user_only" in dependency_names


def _override_user_and_manager(
    user_manager: AsyncMock,
) -> User:
    user = User(
        id=uuid.uuid4(),
        email="user@example.com",
        hashed_password="hashed",
        is_active=True,
        is_verified=True,
        is_superuser=False,
        role=UserRole.BASIC,
        settings={},
    )
    app.dependency_overrides[current_active_user] = lambda: user
    app.dependency_overrides[current_active_user_token] = lambda: (user, "current")
    app.dependency_overrides[get_user_manager] = lambda: user_manager
    return user


@pytest.mark.anyio
async def test_patch_current_user_rejects_credential_fields(
    client: TestClient, test_admin_role: Role
) -> None:
    user_manager = AsyncMock()
    _override_user_and_manager(user_manager)

    for field, value in (("email", "other@example.com"), ("password", "x" * 16)):
        response = client.patch("/users/me", json={field: value})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    user_manager.update.assert_not_awaited()


@pytest.mark.anyio
async def test_patch_current_user_updates_profile_fields(
    client: TestClient, test_admin_role: Role
) -> None:
    user_manager = AsyncMock()
    user = _override_user_and_manager(user_manager)
    user_manager.update.return_value = user

    response = client.patch("/users/me", json={"first_name": "Ada"})

    assert response.status_code == status.HTTP_200_OK
    update = user_manager.update.await_args.args[0]
    assert update.model_dump(exclude_unset=True) == {"first_name": "Ada"}


@pytest.mark.anyio
async def test_change_password_route_returns_error_code(
    client: TestClient, test_admin_role: Role
) -> None:
    user_manager = AsyncMock()
    _override_user_and_manager(user_manager)
    user_manager.change_password.side_effect = CredentialChangeError(
        CredentialChangeErrorCode.INVALID_CURRENT_PASSWORD
    )

    response = client.post(
        "/users/me/password",
        json={"current_password": "wrong", "new_password": "new-password-1234"},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"]["code"] == "invalid_current_password"
    assert user_manager.change_password.await_args.kwargs["current_token"] == "current"


@pytest.mark.anyio
async def test_patch_current_user_merges_and_clears_default_settings(
    client: TestClient, test_admin_role: Role
) -> None:
    user_manager = AsyncMock()
    user = _override_user_and_manager(user_manager)
    org_a = str(uuid.uuid4())
    org_b = str(uuid.uuid4())
    ws_a = str(uuid.uuid4())
    ws_b = str(uuid.uuid4())
    user.settings = {
        "theme": "dark",
        "default_organization_id": org_a,
        "default_workspaces": {org_a: ws_a},
    }
    user_manager.update.return_value = user

    response = client.patch(
        "/users/me",
        json={"settings": {"default_workspaces": {org_b: ws_b}}},
    )
    assert response.status_code == status.HTTP_200_OK
    merged = user_manager.update.await_args.args[0].settings
    assert merged == {
        "theme": "dark",
        "default_organization_id": org_a,
        "default_workspaces": {org_a: ws_a, org_b: ws_b},
    }

    user.settings = merged
    response = client.patch(
        "/users/me",
        json={
            "settings": {
                "default_organization_id": None,
                "default_workspaces": {org_a: None},
            }
        },
    )
    assert response.status_code == status.HTTP_200_OK
    cleared = user_manager.update.await_args.args[0].settings
    assert cleared == {
        "theme": "dark",
        "default_workspaces": {org_b: ws_b},
    }


@pytest.mark.anyio
async def test_patch_current_user_rejects_invalid_default_settings(
    client: TestClient, test_admin_role: Role
) -> None:
    user_manager = AsyncMock()
    _override_user_and_manager(user_manager)

    for bad_settings in (
        {"default_organization_id": "not-a-uuid"},
        {"default_workspaces": "not-a-dict"},
        {"default_workspaces": {"not-a-uuid": str(uuid.uuid4())}},
        {"default_workspaces": {str(uuid.uuid4()): "not-a-uuid"}},
    ):
        response = client.patch("/users/me", json={"settings": bad_settings})
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    user_manager.update.assert_not_awaited()
