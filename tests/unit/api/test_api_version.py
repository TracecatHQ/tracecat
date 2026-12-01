"""HTTP coverage for GET /version build metadata and authentication."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime
from typing import get_type_hints
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, status
from fastapi.testclient import TestClient

from tracecat import __version__ as APP_VERSION
from tracecat import config as tracecat_config
from tracecat.api.app import AppInfo, get_app_version
from tracecat.auth import credentials, ip_allowlist_enforcement
from tracecat.auth.dependencies import UserOrServiceAccountRole
from tracecat.auth.ip_allowlist import OrgIPAllowlist
from tracecat.auth.types import Role
from tracecat.build_info import parse_build_time
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session
from tracecat.db.models import User

ORG_KEY = "tc_org_sk_keyid123456_secret"
WS_KEY = "tc_ws_sk_keyid123456_secret"


@pytest.fixture
def version_app(monkeypatch: pytest.MonkeyPatch) -> Generator[FastAPI, None, None]:
    """Minimal app mounting GET /version with its real auth dependency."""
    app = FastAPI()
    app.add_api_route("/version", get_app_version, methods=["GET"])

    async def override_get_async_session() -> AsyncMock:
        return AsyncMock()

    async def no_user() -> None:
        return None

    app.dependency_overrides[get_async_session] = override_get_async_session
    app.dependency_overrides[credentials.optional_current_active_user] = no_user
    monkeypatch.setattr(credentials, "set_rls_context", AsyncMock())
    monkeypatch.setattr(credentials, "set_rls_context_from_role", AsyncMock())
    monkeypatch.setattr(
        credentials, "compute_effective_scopes", AsyncMock(return_value=frozenset())
    )
    monkeypatch.setattr(
        ip_allowlist_enforcement,
        "get_org_ip_allowlist",
        AsyncMock(return_value=OrgIPAllowlist(enabled=False, networks=())),
    )

    token = ctx_role.set(None)
    try:
        yield app
    finally:
        ctx_role.reset(token)
        app.dependency_overrides.clear()


def _sign_in(app: FastAPI) -> User:
    user = User(id=uuid.uuid4(), email="user@example.com", is_active=True)
    app.dependency_overrides[credentials.optional_current_active_user] = lambda: user
    return user


def _service_account_role(workspace_id: uuid.UUID | None) -> Role:
    return Role(
        type="service_account",
        service_id="tracecat-api",
        organization_id=uuid.uuid4(),
        workspace_id=workspace_id,
        bound_workspace_id=workspace_id,
        service_account_id=uuid.uuid4(),
        scopes=frozenset(),
    )


def test_get_app_version_uses_user_or_service_account_role() -> None:
    role_annotation = get_type_hints(get_app_version, include_extras=True)["role"]
    assert role_annotation == UserOrServiceAccountRole


def test_info_schema_does_not_expose_version() -> None:
    assert "version" not in AppInfo.model_fields


@pytest.mark.parametrize(
    "build_version",
    ["1.2.3", "1.2.0-alpha.3", "1.0.0+20261201171319.6c5c6a0"],
)
def test_version_returns_build_stamped_metadata(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    build_version: str,
) -> None:
    _sign_in(version_app)
    commit = "6c5c6a00a1234567890abcdef1234567890abcde"
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", build_version)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", commit)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", "2026-12-01T12:34:56Z")

    response = TestClient(version_app).get("/version")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {
        "version": build_version,
        "commit": commit,
        "built_at": "2026-12-01T12:34:56Z",
    }


@pytest.mark.parametrize(
    ("raw_version", "raw_commit", "raw_time"),
    [
        (None, None, None),
        ("", "", ""),
        ("   ", "not-a-sha", "not-a-timestamp"),
        ("bad version", "12345", "2026-99-99"),
        ("bad\nversion", "zzzzzzz", "yesterday"),
    ],
)
def test_version_falls_back_to_package_version(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    raw_version: str | None,
    raw_commit: str | None,
    raw_time: str | None,
) -> None:
    _sign_in(version_app)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", raw_version)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", raw_commit)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", raw_time)

    response = TestClient(version_app).get("/version")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"version": APP_VERSION, "commit": None, "built_at": None}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-01T12:34:56Z", datetime(2026, 12, 1, 12, 34, 56, tzinfo=UTC)),
        ("2026-12-01T12:34:56", datetime(2026, 12, 1, 12, 34, 56, tzinfo=UTC)),
        ("2026-12-01T14:34:56+02:00", datetime(2026, 12, 1, 12, 34, 56, tzinfo=UTC)),
    ],
)
def test_parse_build_time_normalizes_to_utc(raw: str, expected: datetime) -> None:
    parsed = parse_build_time(raw)
    assert parsed == expected
    assert parsed is not None and parsed.tzinfo is UTC


def test_version_accepts_signed_in_user_without_organization(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same callers as main: a signed-in user needs no organization."""
    _sign_in(version_app)
    authenticate_user = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_user", authenticate_user)

    response = TestClient(version_app).get("/version")

    assert response.status_code == status.HTTP_200_OK
    authenticate_user.assert_not_awaited()


def test_signed_in_user_takes_precedence_over_bearer_key(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sign_in(version_app)
    authenticate_api_key = AsyncMock()
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    response = TestClient(version_app).get(
        "/version", headers={"Authorization": f"Bearer {ORG_KEY}"}
    )

    assert response.status_code == status.HTTP_200_OK
    authenticate_api_key.assert_not_awaited()


@pytest.mark.parametrize(
    ("api_key", "workspace_id"),
    [(ORG_KEY, None), (WS_KEY, uuid.uuid4())],
    ids=["org-key", "workspace-key"],
)
def test_version_accepts_service_account_api_key(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
    workspace_id: uuid.UUID | None,
) -> None:
    authenticate_api_key = AsyncMock(return_value=_service_account_role(workspace_id))
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_VERSION", "1.1.0")
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_COMMIT", None)
    monkeypatch.setattr(tracecat_config, "TRACECAT__BUILD_TIME", None)

    response = TestClient(version_app).get(
        "/version", headers={"Authorization": f"Bearer {api_key}"}
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"version": "1.1.0", "commit": None, "built_at": None}
    authenticate_api_key.assert_awaited_once_with(api_key=api_key, workspace_id=None)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer not-a-tracecat-key"},
        {"Authorization": "Bearer tc_scim_sk_scimtoken"},
        {"x-tracecat-service-key": "internal-service-secret"},
    ],
    ids=["no-credentials", "unmanaged-bearer", "scim-token", "internal-service-key"],
)
def test_version_rejects_missing_or_unsupported_credentials(
    version_app: FastAPI,
    headers: dict[str, str],
) -> None:
    """The existing service-account dependency answers 403 here."""
    response = TestClient(version_app).get("/version", headers=headers)

    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize(
    "authenticate_api_key",
    [
        AsyncMock(return_value=None),
        AsyncMock(side_effect=credentials.UNAUTHORIZED_EXCEPTION),
    ],
    ids=["malformed-key", "unknown-or-revoked-key"],
)
def test_version_rejects_bad_managed_api_key_with_401(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    authenticate_api_key: AsyncMock,
) -> None:
    monkeypatch.setattr(credentials, "_authenticate_api_key", authenticate_api_key)

    response = TestClient(version_app).get(
        "/version", headers={"Authorization": f"Bearer {ORG_KEY}"}
    )

    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_version_enforces_org_ip_allowlist_for_api_keys(
    version_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        credentials,
        "_authenticate_api_key",
        AsyncMock(return_value=_service_account_role(None)),
    )
    monkeypatch.setattr(
        credentials,
        "enforce_org_ip_allowlist",
        AsyncMock(
            side_effect=HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="IP address not allowed",
            )
        ),
    )

    response = TestClient(version_app).get(
        "/version", headers={"Authorization": f"Bearer {ORG_KEY}"}
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
