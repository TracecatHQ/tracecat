"""Tests for API exception handler status code and payload mapping."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from unittest.mock import Mock

import orjson
import pytest
from asyncpg import (
    CharacterNotInRepertoireError,
    ConnectionDoesNotExistError,
    UndefinedColumnError,
)
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from fastapi_users.exceptions import FastAPIUsersException, InvalidPasswordException
from sqlalchemy.exc import DBAPIError, IntegrityError
from temporalio.service import RPCError, RPCStatusCode

from tracecat.agent.approvals.policy import (
    UNLINKED_APPROVER_MESSAGE,
    ApproverNotAllowedError,
)
from tracecat.api import app as api_app
from tracecat.api import common as api_common
from tracecat.api.app import (
    _install_scim_exception_handlers,
    approver_not_allowed_exception_handler,
    authorization_exception_handler,
    scope_denied_exception_handler,
)
from tracecat.api.app import (
    create_app as create_api_app,
)
from tracecat.api.common import (
    database_exception_handler,
    generic_exception_handler,
    query_overflow_exception_handler,
    query_timeout_exception_handler,
    serialize_validation_errors,
    temporal_rpc_exception_handler,
    tracecat_exception_handler,
)
from tracecat.contexts import ctx_request_user_id
from tracecat.db.errors import CONNECTION_LOST_ERRORS
from tracecat.exceptions import (
    EntitlementRequired,
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatException,
    TracecatNotFoundError,
    TracecatRLSViolationError,
    TracecatValidationError,
)
from tracecat.executor.action_gateway import app as action_gateway_app
from tracecat.executor.action_gateway.app import create_app as create_action_gateway_app
from tracecat.forms.schemas import FormValidateRequest
from tracecat.query.errors import (
    TracecatQueryOverflowError,
    TracecatQueryTimeoutError,
)
from tracecat.tiers.enums import Entitlement


def _build_app(exc: Exception, path: str = "/boom") -> FastAPI:
    """Build an app registering the same handlers as the real API.

    Mirrors create_app() so subtype dispatch is exercised as in production:
    Starlette resolves handlers along the exception MRO, so a subtype with its
    own handler must win over the generic authorization handler.
    """
    app = FastAPI()
    for db_exc_type in (DBAPIError, *CONNECTION_LOST_ERRORS):
        app.add_exception_handler(db_exc_type, database_exception_handler)
    app.add_exception_handler(TracecatException, tracecat_exception_handler)
    app.add_exception_handler(
        TracecatQueryTimeoutError,
        query_timeout_exception_handler,
    )
    app.add_exception_handler(
        TracecatQueryOverflowError,
        query_overflow_exception_handler,
    )
    app.add_exception_handler(
        TracecatAuthorizationError, authorization_exception_handler
    )
    app.add_exception_handler(ScopeDeniedError, scope_denied_exception_handler)

    async def boom() -> None:
        raise exc

    app.add_api_route(path, boom, methods=["GET"])
    return app


def _get(exc: Exception):
    with TestClient(_build_app(exc), raise_server_exceptions=False) as client:
        return client.get("/boom")


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        pytest.param(
            TracecatAuthorizationError("denied"), 403, id="authorization-error-403"
        ),
        pytest.param(
            ScopeDeniedError(
                required_scopes=["org:rbac:update"], missing_scopes=["org:rbac:update"]
            ),
            403,
            id="scope-denied-subclass-403",
        ),
        pytest.param(
            TracecatRLSViolationError(
                "RLS blocked", table="secret", operation="SELECT"
            ),
            403,
            id="rls-subclass-403",
        ),
        pytest.param(
            TracecatValidationError("bad"), 500, id="other-tracecat-error-500"
        ),
        pytest.param(TracecatQueryTimeoutError(), 422, id="query-timeout-422"),
        pytest.param(TracecatQueryOverflowError(), 400, id="query-overflow-400"),
    ],
)
def test_exception_handler_status_codes(exc: Exception, expected_status: int) -> None:
    """Authorization denials return 403, not the generic 500."""
    assert _get(exc).status_code == expected_status


def test_tracecat_error_with_braces_keeps_its_message() -> None:
    """A brace in the message must not break logging and mask the error."""
    message = 'Failed to parse expression: {"key": "${{ ACTIONS.a.result'
    response = _get(TracecatValidationError(message))

    assert response.status_code == 500
    assert response.json()["type"] == "TracecatValidationError"
    assert response.json()["message"] == message


def test_authorization_response_is_fixed_and_opaque() -> None:
    """The generic 403 body must not echo the exception message."""
    response = _get(
        TracecatAuthorizationError(
            "Cannot grant scopes not held by the caller: org:owner:assign"
        )
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


def test_rls_violation_does_not_leak_internal_state() -> None:
    """RLS denials must not expose table, operation, or tenant identifiers.

    TracecatRLSViolationError puts these on ``detail``; serializing that on a
    403 would hand an unauthorized caller schema and tenant information.
    """
    response = _get(
        TracecatRLSViolationError(
            "RLS blocked access",
            table="secret",
            operation="SELECT",
            org_id="org-abc-123",
            workspace_id="ws-xyz-789",
        )
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}

    body = response.text
    for leaked in ("secret", "SELECT", "org-abc-123", "ws-xyz-789", "RLS"):
        assert leaked not in body


def test_scope_denied_keeps_its_structured_body() -> None:
    """The allowlisted subtype handler still returns machine-readable detail."""
    response = _get(
        ScopeDeniedError(
            required_scopes=["org:rbac:update"], missing_scopes=["org:rbac:update"]
        )
    )

    assert response.status_code == 403
    error = response.json()["error"]
    assert error["code"] == "insufficient_scope"
    assert error["missing_scopes"] == ["org:rbac:update"]


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_code"),
    [
        pytest.param(
            TracecatQueryTimeoutError(),
            422,
            "query_timeout",
            id="timeout",
        ),
        pytest.param(
            TracecatQueryOverflowError(),
            400,
            "query_numeric_overflow",
            id="overflow",
        ),
    ],
)
def test_query_error_response_contract(
    exc: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    response = _get(exc)

    assert response.status_code == expected_status
    body = response.json()
    assert body["type"] == type(exc).__name__
    assert body["message"] == str(exc)
    assert body["detail"] == {
        "code": expected_code,
        "message": str(exc),
    }


@pytest.mark.parametrize(
    ("rpc_status", "expected_status"),
    [
        (RPCStatusCode.DEADLINE_EXCEEDED, 503),
        (RPCStatusCode.UNAVAILABLE, 503),
        (RPCStatusCode.RESOURCE_EXHAUSTED, 503),
        (RPCStatusCode.INTERNAL, 500),
        (RPCStatusCode.NOT_FOUND, 500),
    ],
)
def test_temporal_rpc_errors_map_transient_faults_to_503(
    rpc_status: RPCStatusCode, expected_status: int
) -> None:
    app = FastAPI()
    app.add_exception_handler(Exception, generic_exception_handler)
    app.add_exception_handler(RPCError, temporal_rpc_exception_handler)

    async def boom() -> None:
        raise RPCError("downstream duration timeout", rpc_status, b"")

    app.add_api_route("/boom", boom, methods=["GET"])
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == expected_status
    if expected_status == 503:
        assert response.json()["detail"]["code"] == "temporal_unavailable"
    assert "downstream duration timeout" not in response.text


def test_temporal_rpc_errors_log_the_route_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Webhook URLs carry a credential in the path, so the log keeps the template.
    logged = Mock()
    monkeypatch.setattr(api_common, "logger", logged)
    app = FastAPI()
    app.add_exception_handler(RPCError, temporal_rpc_exception_handler)

    async def boom(secret: str) -> None:
        raise RPCError("timeout", RPCStatusCode.DEADLINE_EXCEEDED, b"")

    app.add_api_route("/webhooks/{secret}", boom, methods=["POST"])
    with TestClient(app) as client:
        response = client.post("/webhooks/live-webhook-secret")

    assert response.status_code == 503
    logged.warning.assert_called_once()
    assert logged.warning.call_args.kwargs["route"] == "/webhooks/{secret}"
    assert "live-webhook-secret" not in repr(logged.warning.call_args)


def test_refused_approver_gets_the_reason_in_a_403() -> None:
    app = create_api_app()
    assert (
        app.exception_handlers[ApproverNotAllowedError]
        is approver_not_allowed_exception_handler
    )
    request = Mock()
    request.url.path = "/approvals/decision"
    response = approver_not_allowed_exception_handler(
        request, ApproverNotAllowedError(UNLINKED_APPROVER_MESSAGE)
    )

    assert response.status_code == 403
    assert orjson.loads(bytes(response.body)) == {
        "detail": UNLINKED_APPROVER_MESSAGE,
        "error": {"code": "approver_not_allowed", "message": UNLINKED_APPROVER_MESSAGE},
    }


def test_raw_connection_lost_errors_are_handled_in_both_api_apps() -> None:
    for app in (create_api_app(), create_action_gateway_app()):
        for exc_type in CONNECTION_LOST_ERRORS:
            # The API wraps the database handler for SCIM; the raw types must
            # reach the same handler as DBAPIError.
            assert (
                app.exception_handlers[exc_type] is app.exception_handlers[DBAPIError]
            )


def test_temporal_rpc_handler_is_registered_in_both_api_apps() -> None:
    for app in (create_api_app(), create_action_gateway_app()):
        assert app.exception_handlers[RPCError] is temporal_rpc_exception_handler


def test_query_error_handlers_are_registered_in_both_api_apps() -> None:
    for app in (create_api_app(), create_action_gateway_app()):
        assert (
            app.exception_handlers[TracecatQueryTimeoutError]
            is query_timeout_exception_handler
        )
        assert (
            app.exception_handlers[TracecatQueryOverflowError]
            is query_overflow_exception_handler
        )


@pytest.mark.parametrize(
    "exc",
    [
        TracecatAuthorizationError("Cannot delete superuser"),
        ScopeDeniedError(
            required_scopes=["org:member:remove"], missing_scopes=["org:member:remove"]
        ),
        TracecatRLSViolationError(
            "Internal denial", table="secret", operation="SELECT"
        ),
    ],
)
@pytest.mark.parametrize("scim", [False, True])
def test_scim_authorization_envelope_preserves_opaque_denials(
    exc: Exception, scim: bool
) -> None:
    path = "/scim/v2/Users/protected" if scim else "/boom"
    app = _build_app(exc, path)
    _install_scim_exception_handlers(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(path)
    assert response.status_code == 403
    if scim:
        assert response.headers["content-type"] == "application/scim+json"
        assert response.json() == {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
            "status": "403",
            "detail": "Forbidden",
        }
    else:
        assert response.json() == _get(exc).json()


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("private internal detail"),
        IntegrityError("private SQL", {}, Exception("private value")),
    ],
)
@pytest.mark.parametrize("scim", [False, True])
def test_unexpected_scim_errors_are_sanitized(exc: Exception, scim: bool) -> None:
    path = "/scim/v2/Users" if scim else "/boom"
    app = _build_app(exc, path)
    _install_scim_exception_handlers(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(path)
    assert response.status_code == 500
    detail = "An unexpected error occurred. Please try again later."
    if scim:
        assert response.headers["content-type"] == "application/scim+json"
        assert response.json() == {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
            "status": "500",
            "detail": detail,
        }
    else:
        assert response.json() == {"message": detail}


class _TranslatedInterfaceError(Exception):
    """Stands in for SQLAlchemy's translated asyncpg error, whose cause is the driver's."""


def _translated(orig: Exception) -> Exception:
    try:
        raise _TranslatedInterfaceError("translated") from orig
    except _TranslatedInterfaceError as exc:
        return exc


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(
            DBAPIError(
                "SELECT private",
                {},
                ConnectionDoesNotExistError(
                    "connection was closed in the middle of operation"
                ),
            ),
            id="driver-error-as-orig",
        ),
        pytest.param(
            DBAPIError(
                "SELECT private",
                {},
                _translated(
                    ConnectionDoesNotExistError(
                        "connection was closed in the middle of operation"
                    )
                ),
            ),
            id="driver-error-as-cause",
        ),
        pytest.param(
            DBAPIError(
                "SELECT private",
                {},
                _TranslatedInterfaceError("connection is closed"),
                connection_invalidated=True,
            ),
            id="connection-invalidated",
        ),
        pytest.param(
            ConnectionDoesNotExistError(
                "connection was closed in the middle of operation"
            ),
            id="unwrapped-while-connecting",
        ),
    ],
)
def test_lost_database_connection_returns_coded_503(exc: Exception) -> None:
    response = _get(exc)

    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json()["detail"]["code"] == "db_connection_lost"
    assert "private" not in response.text


@pytest.mark.parametrize(
    ("orig", "expected_status"),
    [
        pytest.param(CharacterNotInRepertoireError("nul"), 422, id="data-error"),
        pytest.param(UndefinedColumnError("server bug"), 500, id="other-db-error"),
    ],
)
def test_other_database_errors_are_unchanged(
    orig: Exception, expected_status: int
) -> None:
    app = _build_app(DBAPIError("SELECT private", {}, orig))
    app.add_exception_handler(Exception, generic_exception_handler)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == expected_status
    assert "db_connection_lost" not in response.text


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(
            DBAPIError(
                "SELECT private",
                {},
                ConnectionDoesNotExistError("connection was closed"),
            ),
            id="wrapped",
        ),
        pytest.param(
            ConnectionDoesNotExistError("connection was closed"),
            id="unwrapped-while-connecting",
        ),
    ],
)
def test_scim_lost_database_connection_uses_scim_envelope(exc: Exception) -> None:
    app = _build_app(exc, "/scim/v2/Users")
    _install_scim_exception_handlers(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/scim/v2/Users")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.headers["content-type"] == "application/scim+json"
    assert response.json() == {
        "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
        "status": "503",
        "detail": "The database connection was lost. Please retry.",
    }


def test_scim_unstorable_input_uses_scim_envelope() -> None:
    exc = DBAPIError("INSERT ...", {}, CharacterNotInRepertoireError("private"))
    app = _build_app(exc, "/scim/v2/Groups")
    _install_scim_exception_handlers(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/scim/v2/Groups")
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/scim+json"
    assert response.json()["scimType"] == "invalidValue"


@pytest.mark.parametrize(
    "request_path", ["/scim/v2/Users/missing", "/api/scim/v2/Users/missing"]
)
def test_scim_errors_keep_their_status_under_an_unstripped_root_path(
    request_path: str,
) -> None:
    """The Helm ingress forwards ``/api``; a SCIM 404 must not become a 500."""
    app = _build_app(TracecatNotFoundError("User not found"), "/scim/v2/Users/missing")
    app.root_path = "/api"
    _install_scim_exception_handlers(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get(request_path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/scim+json"


@pytest.mark.parametrize("scim", [False, True])
@pytest.mark.parametrize(
    "method,suffix,status_code,detail",
    [
        ("GET", "/missing", 404, "Not Found"),
        ("POST", "/control", 405, "Method Not Allowed"),
        ("GET", "/control", 401, "Unauthorized"),
    ],
)
def test_http_errors_keep_status_and_use_the_correct_envelope(
    scim: bool, method: str, suffix: str, status_code: int, detail: str
) -> None:
    prefix = "/scim/v2" if scim else "/other"
    app = _build_app(
        HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Bearer"}),
        f"{prefix}/control",
    )
    _install_scim_exception_handlers(app)
    with TestClient(app) as client:
        response = client.request(method, f"{prefix}{suffix}")
    assert response.status_code == status_code
    if scim:
        assert response.headers["content-type"] == "application/scim+json"
        assert response.json() == {
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"],
            "status": str(status_code),
            "detail": detail,
        }
    else:
        assert response.json() == {"detail": detail}
    if status_code == 401:
        assert response.headers["www-authenticate"] == "Bearer"
    if status_code == 405:
        assert "GET" in response.headers["allow"]


@pytest.mark.parametrize("gateway", [False, True])
def test_validation_errors_leave_the_rejected_input_out_of_logs(
    monkeypatch: pytest.MonkeyPatch, gateway: bool
) -> None:
    # Valid base64 of the right size, but not a PNG: the image validator
    # rejects it, and the error's input is the whole data URI.
    image = "data:image/png;base64," + "A" * 4000
    module = action_gateway_app if gateway else api_app
    logged = Mock()
    monkeypatch.setattr(module, "logger", logged)
    app = FastAPI()
    app.add_exception_handler(
        RequestValidationError, module.validation_exception_handler
    )

    async def validate(params: FormValidateRequest) -> None:
        return None

    app.add_api_route("/validate", validate, methods=["POST"])
    option = {"value": "a", "image": image}
    body = {"config": {"layout": [{"field": "model", "options": [option]}]}}
    with TestClient(app) as client:
        response = client.post("/validate", json=body)

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["msg"] == "Value error, Image content is not a valid png file"
    assert error["loc"][-1] == "image"
    # A client's bad request is a WARNING on the API. A gateway 422 is from
    # the executor, so it is our own bug and stays an ERROR.
    log_call = logged.error if gateway else logged.warning
    log_call.assert_called_once()
    assert "A" * 100 not in str(log_call.call_args)
    # The executor keeps a gateway error with the run, so it is left out there too.
    assert ("input" in error) is not gateway


def test_validation_errors_replace_surrogates() -> None:
    errors = [
        {
            "type": "value_error",
            "loc": ("body", "a\ud800"),
            "msg": "bad",
            "input": "a\udfff",
            "ctx": {"error": ValueError("b\ud800")},
        }
    ]
    serialized = serialize_validation_errors(errors)
    assert orjson.loads(orjson.dumps(serialized)) == [
        {
            "type": "value_error",
            "loc": ["body", "a\ufffd"],
            "msg": "bad",
            "input": "a\ufffd",
            "ctx": {"error": "b\ufffd"},
        }
    ]


@pytest.mark.parametrize(
    "depth",
    [
        pytest.param(252, id="orjson-limit"),
        pytest.param(300, id="pydantic-core-limit"),
        pytest.param(995, id="python-recursion-limit"),
    ],
)
def test_deeply_nested_rejected_input_returns_422(depth: int) -> None:
    app = FastAPI()
    app.add_exception_handler(
        RequestValidationError, api_app.validation_exception_handler
    )

    async def validate(params: FormValidateRequest) -> None:
        return None

    app.add_api_route("/validate", validate, methods=["POST"])
    body = '{"n": ' * depth + "1" + "}" * depth
    with TestClient(app) as client:
        response = client.post(
            "/validate",
            content=body,
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["type"] == "missing"
    assert "input" not in error


def test_http_error_log_attributes_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A denied request is logged with who sent it and from where, so a probe
    # can be traced back to its source.
    logged = Mock()
    monkeypatch.setattr(api_common, "logger", logged)
    user_id = uuid.uuid4()
    app = FastAPI()
    app.add_exception_handler(HTTPException, api_common.http_exception_handler)

    async def denied() -> None:
        ctx_request_user_id.set(user_id)
        raise HTTPException(403, "Forbidden")

    app.add_api_route("/denied", denied, methods=["GET"])
    with TestClient(app, client=("10.0.0.5", 50000)) as client:
        response = client.get(
            "/denied",
            headers={
                "X-Forwarded-For": "203.0.113.7",
                "User-Agent": "Mozilla/5.0 (synthetic-recon)",
                "Cookie": "session=synthetic-cookie",
            },
        )

    assert response.status_code == 403
    logged.warning.assert_called_once()
    kwargs = logged.warning.call_args.kwargs
    assert kwargs["client_ip"] == "203.0.113.7"
    assert kwargs["user_agent"] == "browser/other"
    assert "user_agent_raw" not in kwargs
    assert "synthetic-recon" not in repr(logged.warning.call_args)
    assert kwargs["user_id"] == str(user_id)
    assert kwargs["credentials"] == ["cookie"]
    assert "synthetic-cookie" not in repr(logged.warning.call_args)


@pytest.mark.parametrize(
    ("exc_type", "handler", "exc_factory", "expected_status"),
    [
        pytest.param(
            TracecatAuthorizationError,
            api_app.authorization_exception_handler,
            lambda: TracecatAuthorizationError("denied"),
            403,
            id="authorization",
        ),
        pytest.param(
            ScopeDeniedError,
            api_app.scope_denied_exception_handler,
            lambda: ScopeDeniedError(
                required_scopes=["workflow:read"],
                missing_scopes=["workflow:read"],
            ),
            403,
            id="scope-denied",
        ),
        pytest.param(
            EntitlementRequired,
            api_app.entitlement_exception_handler,
            lambda: EntitlementRequired(Entitlement.SERVICE_ACCOUNTS),
            403,
            id="entitlement",
        ),
        pytest.param(
            FastAPIUsersException,
            api_app.fastapi_users_auth_exception_handler,
            lambda: InvalidPasswordException(reason="invalid"),
            401,
            id="fastapi-users",
        ),
    ],
)
def test_api_denial_handlers_attribute_caller_and_edge_ids(
    monkeypatch: pytest.MonkeyPatch,
    exc_type: type[Exception],
    handler: Callable[[Request, Exception], Response],
    exc_factory: Callable[[], Exception],
    expected_status: int,
) -> None:
    logged = Mock()
    monkeypatch.setattr(api_app, "logger", logged)
    user_id = uuid.uuid4()
    app = FastAPI()
    app.add_exception_handler(exc_type, handler)

    async def denied() -> None:
        ctx_request_user_id.set(user_id)
        raise exc_factory()

    app.add_api_route("/denied", denied, methods=["GET"])
    with TestClient(app, client=("10.0.0.5", 50000)) as client:
        response = client.get(
            "/denied",
            headers={
                "X-Forwarded-For": "203.0.113.7",
                "User-Agent": "curl/8.23.0",
                "X-Amzn-Trace-Id": "Root=1-67891233-abcdef012345678912345678",
                "CF-Ray": "8f1a2b3c4d5e6f70-SJC",
                "Authorization": "Bearer synthetic-secret-token",
            },
        )

    assert response.status_code == expected_status
    logged.warning.assert_called_once()
    kwargs = logged.warning.call_args.kwargs
    assert kwargs["client_ip"] == "203.0.113.7"
    assert kwargs["user_agent"] == "curl/8.23.0"
    assert kwargs["aws_trace_id"] == "1-67891233-abcdef012345678912345678"
    assert kwargs["cf_ray"] == "8f1a2b3c4d5e6f70-SJC"
    assert kwargs["credentials"] == ["bearer"]
    assert kwargs["user_id"] == str(user_id)
    assert "synthetic-secret-token" not in repr(logged.warning.call_args)


def test_validation_error_log_attributes_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logged = Mock()
    monkeypatch.setattr(api_app, "logger", logged)
    app = FastAPI()
    app.add_exception_handler(
        RequestValidationError, api_app.validation_exception_handler
    )

    async def validate(params: FormValidateRequest) -> None:
        return None

    app.add_api_route("/validate", validate, methods=["POST"])
    with TestClient(app, client=("10.0.0.5", 50000)) as client:
        response = client.post(
            "/validate",
            json={},
            headers={
                "X-Forwarded-For": "203.0.113.7",
                "User-Agent": "curl/8.23.0",
                "CF-Ray": "8f1a2b3c4d5e6f70-SJC",
            },
        )

    assert response.status_code == 422
    logged.warning.assert_called_once()
    kwargs = logged.warning.call_args.kwargs
    assert kwargs["client_ip"] == "203.0.113.7"
    assert kwargs["user_agent"] == "curl/8.23.0"
    assert kwargs["cf_ray"] == "8f1a2b3c4d5e6f70-SJC"
