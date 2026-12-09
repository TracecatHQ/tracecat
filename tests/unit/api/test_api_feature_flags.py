"""HTTP coverage for GET /feature-flags authentication and response shape."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from typing import get_type_hints
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from tests._route_utils import iter_effective_api_routes
from tracecat.api.app import app as api_app
from tracecat.auth import credentials
from tracecat.auth.credentials import AuthenticatedUserOnly
from tracecat.auth.users import current_active_user, get_user_manager
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session
from tracecat.db.models import User
from tracecat.feature_flags import router as feature_flags_router_module
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.feature_flags.router import get_feature_flags


@pytest.fixture
def feature_flags_app() -> Generator[FastAPI, None, None]:
    """Minimal app mounting /feature-flags with its real auth dependency."""
    app = FastAPI()
    app.include_router(feature_flags_router_module.router)

    async def override_get_async_session() -> AsyncMock:
        return AsyncMock()

    app.dependency_overrides[get_async_session] = override_get_async_session
    app.dependency_overrides[get_user_manager] = lambda: AsyncMock()

    token = ctx_role.set(None)
    try:
        yield app
    finally:
        ctx_role.reset(token)
        app.dependency_overrides.clear()


def _sign_in(app: FastAPI) -> User:
    user = User(id=uuid.uuid4(), email="user@example.com", is_active=True)
    app.dependency_overrides[current_active_user] = lambda: user
    return user


def test_get_feature_flags_uses_authenticated_user_only_dependency() -> None:
    role_annotation = get_type_hints(get_feature_flags, include_extras=True)["_role"]
    assert role_annotation == AuthenticatedUserOnly

    matching_routes = [
        route
        for route in iter_effective_api_routes(api_app)
        if route.path == "/feature-flags" and "GET" in (route.methods or ())
    ]
    assert len(matching_routes) == 1
    dependency_names = {
        getattr(dependency.call, "__name__", None)
        for dependency in matching_routes[0].dependant.dependencies
    }
    assert "authenticated_user_only" in dependency_names


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer not-a-session"},
        {"Authorization": "Bearer tc_org_sk_keyid123456_secret"},
        {"x-tracecat-service-key": "internal-service-secret"},
    ],
    ids=[
        "no-credentials",
        "unmanaged-bearer",
        "service-account-key",
        "internal-service-key",
    ],
)
def test_get_feature_flags_rejects_unauthenticated_requests(
    feature_flags_app: FastAPI,
    headers: dict[str, str],
) -> None:
    response = TestClient(feature_flags_app).get("/feature-flags", headers=headers)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_get_feature_flags_returns_sorted_flags_for_authenticated_user(
    feature_flags_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sign_in(feature_flags_app)
    authenticate_user = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_user", authenticate_user)
    monkeypatch.setattr(
        feature_flags_router_module,
        "TRACECAT__FEATURE_FLAGS",
        {
            FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS,
            FeatureFlag.AI_RANKING,
        },
    )

    response = TestClient(feature_flags_app).get("/feature-flags")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "enabled_features": [
            FeatureFlag.AI_RANKING.value,
            FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS.value,
        ]
    }
    authenticate_user.assert_not_awaited()


def test_get_feature_flags_returns_empty_list_when_none_enabled(
    feature_flags_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sign_in(feature_flags_app)
    monkeypatch.setattr(feature_flags_router_module, "TRACECAT__FEATURE_FLAGS", set())

    response = TestClient(feature_flags_app).get("/feature-flags")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"enabled_features": []}
