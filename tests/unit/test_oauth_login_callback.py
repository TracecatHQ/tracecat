"""Platform OIDC login callback, driven through the API with a mocked provider."""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
import respx
from fastapi.testclient import TestClient
from fastapi_users.exceptions import UserAlreadyExists, UserNotExists
from fastapi_users.jwt import generate_jwt
from fastapi_users.router.oauth import (
    CSRF_TOKEN_COOKIE_NAME,
    CSRF_TOKEN_KEY,
    STATE_TOKEN_AUDIENCE,
)

from tracecat import config
from tracecat.api.app import create_app
from tracecat.auth.enums import AuthType
from tracecat.auth.secrets import get_user_auth_secret
from tracecat.auth.users import auth_backend, get_user_manager
from tracecat.db.models import User
from tracecat.logger import logger

ISSUER = "https://issuer.test"
REDIRECT_URL = "https://tracecat.test/auth/oauth/callback"
SENSITIVE = "synthetic-provider-detail"
STATE_TOKEN = "synthetic-csrf-token"

INVALID_STATE = (400, {"detail": "OAUTH_INVALID_STATE"})
SIGN_IN_FAILED = (400, {"detail": "OAUTH_SIGN_IN_FAILED"})
PROVIDER_UNAVAILABLE = (502, {"detail": "OAUTH_PROVIDER_UNAVAILABLE"})
EMAIL_NOT_VERIFIED = (400, {"detail": "OAUTH_EMAIL_NOT_VERIFIED"})


@dataclass(frozen=True, slots=True)
class LoginContext:
    client: TestClient
    token_route: respx.Route
    userinfo_route: respx.Route
    user_manager: AsyncMock
    logs: list[str]


@pytest.fixture
def login(monkeypatch: pytest.MonkeyPatch) -> Iterator[LoginContext]:
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.OIDC})
    monkeypatch.setattr(config, "TRACECAT__PUBLIC_APP_URL", "https://tracecat.test")
    monkeypatch.setattr(config, "OIDC_ISSUER", ISSUER)
    monkeypatch.setattr(config, "OIDC_CREDENTIALS__ARN", None)
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "synthetic-client")
    monkeypatch.setattr(config, "OIDC_CLIENT_SECRET", "synthetic-client-secret")
    monkeypatch.setenv("USER_AUTH_SECRET", "synthetic-user-auth-secret-of-32-bytes")

    user_manager = AsyncMock()
    user_manager.oauth_callback.return_value = User(
        id=uuid.uuid4(), email="user@example.com", is_active=True
    )
    strategy = AsyncMock()
    strategy.write_token.return_value = "synthetic-session"

    logs: list[str] = []
    sink = logger.add(logs.append, format="{level} {message} {extra}")
    with respx.mock(assert_all_called=False) as provider:
        provider.get(f"{ISSUER}/.well-known/openid-configuration").respond(
            json={
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "userinfo_endpoint": f"{ISSUER}/userinfo",
            }
        )
        token_route = provider.post(f"{ISSUER}/token").respond(
            json={"access_token": "synthetic-access-token", "token_type": "Bearer"}
        )
        userinfo_route = provider.get(f"{ISSUER}/userinfo").respond(
            json={"sub": "synthetic-account", "email": "user@example.com"}
        )
        app = create_app()
        app.dependency_overrides[get_user_manager] = lambda: user_manager
        app.dependency_overrides[auth_backend.get_strategy] = lambda: strategy
        client = TestClient(
            app, base_url="https://tracecat.test", raise_server_exceptions=False
        )
        yield LoginContext(client, token_route, userinfo_route, user_manager, logs)
    logger.remove(sink)


def _state(
    *,
    secret: str | None = None,
    audience: str = STATE_TOKEN_AUDIENCE,
    lifetime_seconds: int = 60,
) -> str:
    return generate_jwt(
        {CSRF_TOKEN_KEY: STATE_TOKEN, "aud": audience},
        secret or get_user_auth_secret(),
        lifetime_seconds,
    )


def _callback(
    login: LoginContext, params: dict[str, str], *, cookie: str | None = STATE_TOKEN
) -> httpx2.Response:
    # Bytes, because the client encodes string headers as ASCII only.
    headers = (
        {b"cookie": f"{CSRF_TOKEN_COOKIE_NAME}={cookie}".encode()} if cookie else None
    )
    return login.client.get("/auth/oauth/callback", params=params, headers=headers)


def _assert_failed(
    login: LoginContext,
    response: httpx2.Response,
    expected: tuple[int, dict[str, str]],
) -> None:
    assert (response.status_code, response.json()) == expected
    login.user_manager.oauth_callback.assert_not_awaited()
    assert "set-cookie" not in response.headers


def _assert_provider_not_called(login: LoginContext) -> None:
    assert not login.token_route.called
    assert not login.userinfo_route.called


@pytest.mark.parametrize("state_kind", ["missing", "malformed", "expired", "audience"])
def test_invalid_state_is_rejected_before_the_code_exchange(
    login: LoginContext, state_kind: str
) -> None:
    params = {"code": "synthetic-code"}
    match state_kind:
        case "malformed":
            params["state"] = "not-a-token"
        case "expired":
            params["state"] = _state(lifetime_seconds=-60)
        case "audience":
            params["state"] = _state(audience="another-audience")

    response = _callback(login, params)

    _assert_failed(login, response, INVALID_STATE)
    _assert_provider_not_called(login)


def test_state_signed_with_another_secret_is_rejected_before_the_code_exchange(
    login: LoginContext,
) -> None:
    state = _state(secret="another-synthetic-secret-of-32-bytes")

    response = _callback(login, {"code": "synthetic-code", "state": state})

    _assert_failed(login, response, INVALID_STATE)
    _assert_provider_not_called(login)


@pytest.mark.parametrize("cookie", [None, "another-token", "t\u00f6ken"])
def test_cookie_mismatch_is_rejected_before_the_code_exchange(
    login: LoginContext, cookie: str | None
) -> None:
    response = _callback(
        login, {"code": "synthetic-code", "state": _state()}, cookie=cookie
    )

    _assert_failed(login, response, INVALID_STATE)
    _assert_provider_not_called(login)


@pytest.mark.parametrize(
    ("params", "logged_error"),
    [
        ({}, None),
        ({"error": "access_denied"}, "access_denied"),
        ({"error": SENSITIVE, "code": "synthetic-code"}, "other"),
    ],
    ids=["missing-code", "access-denied", "unknown-error"],
)
def test_callback_without_a_usable_code_fails_generically(
    login: LoginContext, params: dict[str, str], logged_error: str | None
) -> None:
    response = _callback(login, {**params, "state": _state()})

    _assert_failed(login, response, SIGN_IN_FAILED)
    _assert_provider_not_called(login)
    logs = "".join(line for line in login.logs if line.startswith("WARNING"))
    assert f"'oauth_error': {logged_error!r}" in logs
    assert SENSITIVE not in logs


@pytest.mark.parametrize(
    ("provider_status", "expected"),
    [
        (400, SIGN_IN_FAILED),
        (401, SIGN_IN_FAILED),
        (429, PROVIDER_UNAVAILABLE),
        (503, PROVIDER_UNAVAILABLE),
    ],
)
@pytest.mark.parametrize("endpoint", ["token", "userinfo"])
def test_provider_error_response_maps_to_a_generic_error(
    login: LoginContext,
    endpoint: str,
    provider_status: int,
    expected: tuple[int, dict[str, str]],
) -> None:
    route = login.token_route if endpoint == "token" else login.userinfo_route
    route.respond(
        provider_status,
        json={"error": "invalid_grant", "error_description": SENSITIVE},
    )

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    _assert_failed(login, response, expected)
    assert route.call_count == 1
    logs = "".join(login.logs)
    assert f"'provider_status': {provider_status}" in logs
    assert "'oauth_error': 'invalid_grant'" in logs
    _assert_no_provider_detail(response, logs)


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
@pytest.mark.parametrize("endpoint", ["token", "userinfo"])
def test_unreachable_provider_returns_502(
    login: LoginContext, endpoint: str, error: type[httpx.TransportError]
) -> None:
    route = login.token_route if endpoint == "token" else login.userinfo_route
    route.mock(side_effect=error(f"{ISSUER} {SENSITIVE}"))

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    _assert_failed(login, response, PROVIDER_UNAVAILABLE)
    logs = "".join(login.logs)
    assert error.__name__ in logs
    _assert_no_provider_detail(response, logs)


@pytest.mark.parametrize("endpoint", ["token", "userinfo"])
@pytest.mark.parametrize("body", [SENSITIVE, "{}", "null"])
def test_malformed_provider_response_returns_502(
    login: LoginContext, endpoint: str, body: str
) -> None:
    route = login.token_route if endpoint == "token" else login.userinfo_route
    route.respond(200, text=body)

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    _assert_failed(login, response, PROVIDER_UNAVAILABLE)
    _assert_no_provider_detail(response, "".join(login.logs))


def test_authorize_then_callback_signs_the_user_in(login: LoginContext) -> None:
    authorize = login.client.get("/auth/oauth/authorize")
    authorization_url = urlsplit(authorize.json()["authorization_url"])
    query = parse_qs(authorization_url.query)

    # The client keeps the cookie that /authorize set.
    response = login.client.get(
        "/auth/oauth/callback",
        params={"code": "synthetic-code", "state": query["state"][0]},
    )

    assert response.status_code == 204
    assert "synthetic-session" in response.headers["set-cookie"]
    token_request = parse_qs(login.token_route.calls.last.request.content.decode())
    assert token_request["code"] == ["synthetic-code"]
    assert token_request["redirect_uri"] == query["redirect_uri"] == [REDIRECT_URL]
    call = login.user_manager.oauth_callback.await_args
    assert call.args[:4] == (
        "oidc",
        "synthetic-access-token",
        "synthetic-account",
        "user@example.com",
    )
    assert call.kwargs == {"associate_by_email": True, "is_verified_by_default": True}
    login.user_manager.on_after_login.assert_awaited_once()


def _respond_with_profile(login: LoginContext, **claims: object) -> None:
    login.userinfo_route.respond(
        json={"sub": "synthetic-account", "email": "user@example.com", **claims}
    )


@pytest.mark.parametrize("claim", [False, "false", "False"])
def test_unverified_email_creates_an_unverified_account_without_linking(
    login: LoginContext, claim: object
) -> None:
    login.user_manager.get_by_oauth_account.side_effect = UserNotExists()
    _respond_with_profile(login, email_verified=claim)

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    assert response.status_code == 204
    login.user_manager.get_by_oauth_account.assert_awaited_once_with(
        "oidc", "synthetic-account"
    )
    call = login.user_manager.oauth_callback.await_args
    assert call.kwargs == {
        "associate_by_email": False,
        "is_verified_by_default": False,
    }


def test_unverified_email_of_an_existing_account_is_refused(
    login: LoginContext,
) -> None:
    login.user_manager.get_by_oauth_account.side_effect = UserNotExists()
    login.user_manager.oauth_callback.side_effect = UserAlreadyExists()
    _respond_with_profile(login, email_verified=False)

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    assert (response.status_code, response.json()) == EMAIL_NOT_VERIFIED
    assert "set-cookie" not in response.headers


def test_unverified_superadmin_email_is_refused(
    login: LoginContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__AUTH_SUPERADMIN_EMAIL", "User@Example.com")
    login.user_manager.get_by_oauth_account.side_effect = UserNotExists()
    _respond_with_profile(login, email_verified=False)

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    _assert_failed(login, response, EMAIL_NOT_VERIFIED)


def test_unverified_email_still_signs_in_an_already_linked_identity(
    login: LoginContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TRACECAT__AUTH_SUPERADMIN_EMAIL", "user@example.com")
    _respond_with_profile(login, email_verified=False)

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    assert response.status_code == 204
    login.user_manager.oauth_callback.assert_awaited_once()


@pytest.mark.parametrize(
    "claims", [{"email_verified": True}, {"email_verified": "true"}, {}]
)
def test_verified_or_absent_email_claim_signs_in(
    login: LoginContext, claims: dict[str, object]
) -> None:
    login.user_manager.get_by_oauth_account.side_effect = UserNotExists()
    _respond_with_profile(login, **claims)

    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    assert response.status_code == 204
    call = login.user_manager.oauth_callback.await_args
    assert call.kwargs == {"associate_by_email": True, "is_verified_by_default": True}
    login.user_manager.get_by_oauth_account.assert_not_awaited()


def test_absent_email_claim_is_logged(login: LoginContext) -> None:
    response = _callback(login, {"code": "synthetic-code", "state": _state()})

    assert response.status_code == 204
    assert any("email_verified" in line for line in login.logs)


def _assert_no_provider_detail(response: httpx2.Response, logs: str) -> None:
    assert SENSITIVE not in response.text
    assert ISSUER not in response.text
    assert SENSITIVE not in logs
    for secret in ("synthetic-code", "synthetic-client-secret", "synthetic-access"):
        assert secret not in logs
