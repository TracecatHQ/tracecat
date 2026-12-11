"""HTTP-level tests for SAML login and ACS routing and gating."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI, Response, status
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from saml2.saml import assertion_from_string

import tracecat.auth.saml as saml_module
from tracecat import config
from tracecat.api.common import bootstrap_role
from tracecat.auth.enums import AuthType
from tracecat.auth.users import auth_backend, get_user_manager
from tracecat.db.engine import get_async_session, get_async_session_bypass_rls
from tracecat.db.models import SAMLRequestData


def _override_saml_db_session(client: TestClient) -> Mock:
    db_session = Mock()
    db_session.add = Mock()
    db_session.commit = AsyncMock()

    async def override_get_async_session_bypass_rls() -> Mock:
        return db_session

    app = cast(FastAPI, client.app)
    app.dependency_overrides[get_async_session_bypass_rls] = (
        override_get_async_session_bypass_rls
    )
    return db_session


@pytest.mark.anyio
async def test_saml_login_uses_resolved_org_for_auth_gate(
    client: TestClient,
) -> None:
    organization_id = uuid.uuid4()
    _override_saml_db_session(client)
    saml_client = Mock()
    saml_client.prepare_for_authenticate.return_value = (
        "req-123",
        {"headers": [("Location", "https://idp.example.com/sso")]},
    )

    with (
        patch.object(
            saml_module,
            "resolve_auth_organization_id",
            AsyncMock(return_value=organization_id),
        ) as resolve_org_mock,
        patch.object(
            saml_module,
            "verify_auth_type",
            AsyncMock(),
        ) as verify_auth_type_mock,
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
    ):
        response = client.get("/auth/saml/login?org=example-org")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"redirect_url": "https://idp.example.com/sso"}
    resolve_org_mock.assert_awaited_once()
    verify_auth_type_mock.assert_awaited_once_with(
        AuthType.SAML,
        role=bootstrap_role(organization_id),
        session=ANY,
    )


@pytest.mark.anyio
async def test_saml_login_stops_before_handler_when_org_scoped_gate_fails(
    client: TestClient,
) -> None:
    organization_id = uuid.uuid4()
    _override_saml_db_session(client)

    with (
        patch.object(
            saml_module,
            "resolve_auth_organization_id",
            AsyncMock(return_value=organization_id),
        ),
        patch.object(
            saml_module,
            "verify_auth_type",
            AsyncMock(
                side_effect=saml_module.HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Auth type saml is not enabled",
                )
            ),
        ),
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(),
        ) as get_metadata_mock,
    ):
        response = client.get("/auth/saml/login?org=example-org")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["detail"] == "Auth type saml is not enabled"
    get_metadata_mock.assert_not_awaited()


class _FakeScalars:
    def __init__(self, values: Sequence[object]) -> None:
        self._values = values

    def all(self) -> list[object]:
        return list(self._values)


class _FakeExecuteResult:
    def __init__(self, values: Sequence[object]) -> None:
        self._values = values

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._values)

    def scalar_one_or_none(self) -> object | None:
        return self._values[0] if self._values else None


class _InMemorySamlSession:
    """Minimal async session backing SAMLRequestData and org membership lookups."""

    def __init__(
        self,
        requests: list[SAMLRequestData],
        *,
        has_membership: bool = True,
    ) -> None:
        self.requests: dict[str, SAMLRequestData] = {req.id: req for req in requests}
        self.has_membership = has_membership
        self.commits = 0

    async def execute(self, statement: Any) -> _FakeExecuteResult:
        compiled = statement.compile()
        sql = str(compiled)
        params = compiled.params

        if "FROM organization_membership" in sql:
            return _FakeExecuteResult([object()] if self.has_membership else [])

        if "DELETE FROM saml_request_data" in sql:
            request_id = next(value for key, value in params.items() if "id" in key)
            relay_state = next(
                (value for key, value in params.items() if "relay_state" in key),
                None,
            )
            row = self.requests.get(request_id)
            if row is not None and (
                relay_state is None or row.relay_state == relay_state
            ):
                self.requests.pop(request_id, None)
                return _FakeExecuteResult([row])
            return _FakeExecuteResult([])

        if "FROM saml_request_data" in sql:
            if "saml_request_data.relay_state =" in sql:
                relay_state = next(
                    value for key, value in params.items() if "relay_state" in key
                )
                now = next(
                    value for key, value in params.items() if "expires_at" in key
                )
                matched = [
                    req.id
                    for req in self.requests.values()
                    if req.relay_state == relay_state and req.expires_at > now
                ]
                return _FakeExecuteResult(matched)

            return _FakeExecuteResult(list(self.requests.values()))

        raise AssertionError(f"Unexpected SQL in SAML ACS test: {sql}")

    async def delete(self, obj: object) -> None:
        if isinstance(obj, SAMLRequestData):
            self.requests.pop(obj.id, None)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass


def _valid_assertion(email: str = "user@example.com") -> Any:
    return assertion_from_string(
        f"""
        <saml2:Assertion xmlns:saml2="urn:oasis:names:tc:SAML:2.0:assertion">
          <saml2:AttributeStatement>
            <saml2:Attribute Name="email">
              <saml2:AttributeValue>{email}</saml2:AttributeValue>
            </saml2:Attribute>
          </saml2:AttributeStatement>
        </saml2:Assertion>
        """
    )


def _setup_acs_overrides(
    client: TestClient,
    session: _InMemorySamlSession,
    *,
    user_id: uuid.UUID | None = None,
) -> tuple[Mock, AsyncMock]:
    resolved_user_id = user_id or uuid.uuid4()
    user = SimpleNamespace(
        id=resolved_user_id,
        email="user@example.com",
        is_active=True,
        is_superuser=False,
    )
    user_manager = Mock()
    user_manager.saml_callback = AsyncMock(return_value=user)
    user_manager.on_after_login = AsyncMock()
    strategy = Mock()

    async def override_session() -> _InMemorySamlSession:
        return session

    async def override_user_manager() -> Mock:
        return user_manager

    def override_strategy() -> Mock:
        return strategy

    app = cast(FastAPI, client.app)
    app.dependency_overrides[get_async_session] = override_session
    app.dependency_overrides[get_user_manager] = override_user_manager
    app.dependency_overrides[auth_backend.get_strategy] = override_strategy

    login_response = Response(status_code=status.HTTP_200_OK)
    login_response.headers["set-cookie"] = "session=synthetic; Path=/"
    login_mock = AsyncMock(return_value=login_response)
    return user_manager, login_mock


def _make_saml_client(
    *,
    in_response_to: str | None = "req-valid-1234567890",
    email: str = "user@example.com",
) -> Mock:
    authn_response = SimpleNamespace(
        in_response_to=in_response_to,
        assertion=_valid_assertion(email),
    )
    saml_client = Mock()
    saml_client.parse_authn_request_response.return_value = authn_response
    return saml_client


@pytest.mark.anyio
async def test_saml_acs_succeeds_without_service_headers(
    client: TestClient,
) -> None:
    organization_id = uuid.uuid4()
    relay_state = f"{organization_id}:valid-relay-token"
    request_id = "req-valid-1234567890"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id=request_id,
                relay_state=relay_state,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        ]
    )
    user_manager, login_mock = _setup_acs_overrides(client, session)
    saml_client = _make_saml_client(in_response_to=request_id)

    with (
        patch.object(saml_module, "set_rls_context", AsyncMock()) as set_rls_mock,
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
        patch.object(
            saml_module,
            "_select_authorized_email",
            AsyncMock(return_value=("user@example.com", None)),
        ),
        patch.object(
            saml_module,
            "is_superadmin_saml_bootstrap_allowed_for_org",
            AsyncMock(return_value=False),
        ),
        patch.object(saml_module.auth_backend, "login", login_mock),
    ):
        response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
        )

    assert response.status_code == status.HTTP_200_OK
    assert "session=synthetic" in response.headers["set-cookie"]
    assert set_rls_mock.await_count == 2
    for call in set_rls_mock.await_args_list:
        assert call.args == (session,)
        assert call.kwargs == {
            "org_id": organization_id,
            "workspace_id": None,
            "user_id": None,
            "bypass": False,
        }
    assert request_id not in session.requests
    user_manager.saml_callback.assert_awaited_once()
    user_manager.on_after_login.assert_awaited_once()


@pytest.mark.anyio
async def test_saml_acs_ignores_legacy_ui_service_headers(
    client: TestClient,
) -> None:
    organization_id = uuid.uuid4()
    relay_state = f"{organization_id}:rollout-relay-token"
    request_id = "req-rollout-1234567890"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id=request_id,
                relay_state=relay_state,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        ]
    )
    _user_manager, login_mock = _setup_acs_overrides(client, session)
    saml_client = _make_saml_client(in_response_to=request_id)

    with (
        patch.object(saml_module, "set_rls_context", AsyncMock()),
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
        patch.object(
            saml_module,
            "_select_authorized_email",
            AsyncMock(return_value=("user@example.com", None)),
        ),
        patch.object(
            saml_module,
            "is_superadmin_saml_bootstrap_allowed_for_org",
            AsyncMock(return_value=False),
        ),
        patch.object(saml_module.auth_backend, "login", login_mock),
    ):
        response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
            headers={
                "x-tracecat-service-key": "stale-or-retired-key",
                "x-tracecat-role-type": "service",
                "x-tracecat-role-service-id": "tracecat-ui",
            },
        )

    assert response.status_code == status.HTTP_200_OK


@pytest.mark.anyio
async def test_saml_acs_rejects_missing_relay_state(client: TestClient) -> None:
    session = _InMemorySamlSession([])
    _setup_acs_overrides(client, session)

    response = client.post(
        "/auth/saml/acs",
        data={"SAMLResponse": "synthetic-response"},
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY


@pytest.mark.anyio
async def test_saml_acs_rejects_unknown_relay_state(client: TestClient) -> None:
    organization_id = uuid.uuid4()
    session = _InMemorySamlSession([])
    _setup_acs_overrides(client, session)

    with patch.object(
        saml_module, "create_saml_client", AsyncMock()
    ) as create_client_mock:
        response = client.post(
            "/auth/saml/acs",
            data={
                "SAMLResponse": "synthetic-response",
                "RelayState": f"{organization_id}:unknown-token",
            },
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Authentication failed"
    create_client_mock.assert_not_awaited()


@pytest.mark.anyio
async def test_saml_acs_rejects_expired_relay_state(client: TestClient) -> None:
    organization_id = uuid.uuid4()
    relay_state = f"{organization_id}:expired-token"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id="req-expired-1234567890",
                relay_state=relay_state,
                expires_at=datetime.now(UTC) - timedelta(seconds=10),
            )
        ]
    )
    _setup_acs_overrides(client, session)

    with patch.object(
        saml_module, "create_saml_client", AsyncMock()
    ) as create_client_mock:
        response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Authentication failed"
    create_client_mock.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("in_response_to", [None, "", "_", "short"])
async def test_saml_acs_rejects_invalid_in_response_to(
    client: TestClient,
    in_response_to: str | None,
) -> None:
    organization_id = uuid.uuid4()
    relay_state = f"{organization_id}:valid-relay-token"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id="req-valid-1234567890",
                relay_state=relay_state,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        ]
    )
    _setup_acs_overrides(client, session)
    saml_client = _make_saml_client(in_response_to=in_response_to)

    with (
        patch.object(saml_module, "set_rls_context", AsyncMock()),
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
    ):
        response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Authentication failed"


@pytest.mark.anyio
async def test_saml_acs_rejects_unknown_in_response_to(client: TestClient) -> None:
    organization_id = uuid.uuid4()
    relay_state = f"{organization_id}:valid-relay-token"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id="req-valid-1234567890",
                relay_state=relay_state,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        ]
    )
    _setup_acs_overrides(client, session)
    saml_client = _make_saml_client(in_response_to="req-unknown-9999999999")

    with (
        patch.object(saml_module, "set_rls_context", AsyncMock()),
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
    ):
        response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Authentication failed"


@pytest.mark.anyio
async def test_saml_acs_rejects_mismatched_in_response_to_relay_state(
    client: TestClient,
) -> None:
    organization_id = uuid.uuid4()
    relay_a = f"{organization_id}:relay-a"
    relay_b = f"{organization_id}:relay-b"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id="req-a-1234567890",
                relay_state=relay_a,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
            SAMLRequestData(
                id="req-b-1234567890",
                relay_state=relay_b,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
        ]
    )
    _setup_acs_overrides(client, session)
    saml_client = _make_saml_client(in_response_to="req-b-1234567890")

    with (
        patch.object(saml_module, "set_rls_context", AsyncMock()),
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
    ):
        response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_a},
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Authentication failed"
    assert "req-b-1234567890" in session.requests


@pytest.mark.anyio
async def test_saml_acs_rejects_replayed_request(client: TestClient) -> None:
    organization_id = uuid.uuid4()
    relay_state = f"{organization_id}:one-time-relay-token"
    request_id = "req-replay-1234567890"
    session = _InMemorySamlSession(
        [
            SAMLRequestData(
                id=request_id,
                relay_state=relay_state,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        ]
    )
    _user_manager, login_mock = _setup_acs_overrides(client, session)
    saml_client = _make_saml_client(in_response_to=request_id)

    with (
        patch.object(saml_module, "set_rls_context", AsyncMock()),
        patch.object(
            saml_module,
            "get_org_saml_metadata_url",
            AsyncMock(return_value="https://metadata.example.com"),
        ),
        patch.object(
            saml_module,
            "create_saml_client",
            AsyncMock(return_value=saml_client),
        ),
        patch.object(
            saml_module,
            "_select_authorized_email",
            AsyncMock(return_value=("user@example.com", None)),
        ),
        patch.object(
            saml_module,
            "is_superadmin_saml_bootstrap_allowed_for_org",
            AsyncMock(return_value=False),
        ),
        patch.object(saml_module.auth_backend, "login", login_mock),
    ):
        first_response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
        )
        replay_response = client.post(
            "/auth/saml/acs",
            data={"SAMLResponse": "synthetic-response", "RelayState": relay_state},
        )

    assert first_response.status_code == status.HTTP_200_OK
    assert replay_response.status_code == status.HTTP_400_BAD_REQUEST
    assert replay_response.json()["detail"] == "Authentication failed"


def test_saml_acs_shares_single_request_session_dependency(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACS, user_manager, and strategy must resolve one shared get_async_session."""
    monkeypatch.setattr(config, "USER_AUTH_SECRET", "synthetic-user-auth-secret")
    acs_route = next(
        route
        for route in saml_module.router.routes
        if isinstance(route, APIRoute) and route.endpoint is saml_module.sso_acs
    )

    calls: list[object] = []

    def collect(dependant: Any) -> None:
        if dependant.call is not None:
            calls.append(dependant.call)
        for child in dependant.dependencies:
            collect(child)

    collect(acs_route.dependant)

    assert get_async_session in calls
    assert get_async_session_bypass_rls not in calls

    session = _InMemorySamlSession([])
    main_checkouts = 0
    bypass_checkouts = 0

    async def counting_main_session() -> _InMemorySamlSession:
        nonlocal main_checkouts
        main_checkouts += 1
        return session

    async def counting_bypass_session() -> _InMemorySamlSession:
        nonlocal bypass_checkouts
        bypass_checkouts += 1
        return session

    app = cast(FastAPI, client.app)
    app.dependency_overrides[get_async_session] = counting_main_session
    app.dependency_overrides[get_async_session_bypass_rls] = counting_bypass_session

    response = client.post(
        "/auth/saml/acs",
        data={
            "SAMLResponse": "synthetic-response",
            "RelayState": f"{uuid.uuid4()}:unknown-token",
        },
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert main_checkouts == 1
    assert bypass_checkouts == 0
