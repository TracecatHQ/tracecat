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
from tracecat.auth.users import auth_backend, cookie_transport, get_user_manager
from tracecat.contexts import ctx_role
from tracecat.db.models import User
from tracecat.feature_flags import router as feature_flags_router_module
from tracecat.feature_flags.enums import FeatureFlag
from tracecat.feature_flags.router import get_feature_flags


@pytest.fixture
def feature_flags_app() -> Generator[tuple[FastAPI, AsyncMock], None, None]:
    """Minimal app mounting /feature-flags with its real cookie-session auth chain."""
    app = FastAPI()
    app.include_router(feature_flags_router_module.router)

    strategy = AsyncMock()
    strategy.read_token.return_value = None
    app.dependency_overrides[auth_backend.get_strategy] = lambda: strategy
    app.dependency_overrides[get_user_manager] = lambda: AsyncMock()

    token = ctx_role.set(None)
    try:
        yield app, strategy
    finally:
        ctx_role.reset(token)
        app.dependency_overrides.clear()


def _make_user(*, is_active: bool = True) -> User:
    return User(id=uuid.uuid4(), email="user@example.com", is_active=is_active)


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


def test_get_feature_flags_rejects_missing_session_cookie(
    feature_flags_app: tuple[FastAPI, AsyncMock],
) -> None:
    app, strategy = feature_flags_app

    response = TestClient(app).get("/feature-flags")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    strategy.read_token.assert_not_awaited()


def test_get_feature_flags_rejects_invalid_session_cookie(
    feature_flags_app: tuple[FastAPI, AsyncMock],
) -> None:
    app, strategy = feature_flags_app

    response = TestClient(
        app, cookies={cookie_transport.cookie_name: "invalid-session-token"}
    ).get("/feature-flags")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    strategy.read_token.assert_awaited_once()
    assert strategy.read_token.await_args.args[0] == "invalid-session-token"


def test_get_feature_flags_rejects_inactive_user_session(
    feature_flags_app: tuple[FastAPI, AsyncMock],
) -> None:
    app, strategy = feature_flags_app
    strategy.read_token.return_value = _make_user(is_active=False)

    response = TestClient(
        app, cookies={cookie_transport.cookie_name: "inactive-user-token"}
    ).get("/feature-flags")

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    strategy.read_token.assert_awaited_once()
    assert strategy.read_token.await_args.args[0] == "inactive-user-token"


def test_get_feature_flags_returns_sorted_flags_for_authenticated_user(
    feature_flags_app: tuple[FastAPI, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, strategy = feature_flags_app
    strategy.read_token.return_value = _make_user(is_active=True)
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

    response = TestClient(
        app, cookies={cookie_transport.cookie_name: "valid-session-token"}
    ).get("/feature-flags")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "enabled_features": [
            FeatureFlag.AI_RANKING.value,
            FeatureFlag.WORKFLOW_CONCURRENCY_LIMITS.value,
        ]
    }
    strategy.read_token.assert_awaited_once()
    assert strategy.read_token.await_args.args[0] == "valid-session-token"
    authenticate_user.assert_not_awaited()


def test_get_feature_flags_returns_empty_list_when_none_enabled(
    feature_flags_app: tuple[FastAPI, AsyncMock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, strategy = feature_flags_app
    strategy.read_token.return_value = _make_user(is_active=True)
    monkeypatch.setattr(feature_flags_router_module, "TRACECAT__FEATURE_FLAGS", set())

    response = TestClient(
        app, cookies={cookie_transport.cookie_name: "valid-session-token"}
    ).get("/feature-flags")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"enabled_features": []}
