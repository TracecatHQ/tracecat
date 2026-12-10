import uuid
from ipaddress import ip_network

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from tracecat import config
from tracecat.auth.types import Role
from tracecat.contexts import (
    ctx_request_audit,
    ctx_request_service_account_id,
    ctx_request_user_id,
    ctx_role,
)
from tracecat.middleware.request import (
    RequestLogContext,
    RequestLoggingMiddleware,
    build_request_log_context,
)


def _read_audit_context() -> dict[str, str | None]:
    audit = ctx_request_audit.get()
    return {
        "client_ip": audit.client_ip if audit is not None else None,
        "user_agent": audit.user_agent if audit is not None else None,
    }


def test_request_context_values_are_normalized() -> None:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_context() -> dict[str, str | None]:
        return _read_audit_context()

    app.add_api_route("/", read_context)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app, client=("10.0.0.5", 50000)) as client:
        response = client.get(
            "/",
            headers={
                "X-Forwarded-For": "198.51.100.20",
                "User-Agent": (
                    "TracecatClient/1.0 session=synthetic-opaque-value "
                    "Authorization: Bearer synthetic-token"
                ),
            },
        )

    assert response.json() == {
        "client_ip": "198.51.100.20",
        "user_agent": "tracecat/1.0",
    }


@pytest.mark.parametrize(
    ("peer", "forwarded_for", "expected"),
    [
        # Trusted peer: rightmost untrusted hop wins; the client-sent
        # leftmost entry is ignored.
        ("10.0.0.5", "6.6.6.6, 203.0.113.7", "203.0.113.7"),
        # Untrusted peer talking directly: its spoofed header is ignored.
        ("203.0.113.10", "6.6.6.6", "203.0.113.10"),
        # Fully trusted chain (internal traffic): leftmost hop attributed.
        ("10.0.0.5", "10.0.8.4", "10.0.8.4"),
    ],
)
def test_client_ip_resolution_walks_trusted_proxies(
    peer: str, forwarded_for: str, expected: str
) -> None:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_client_ip() -> dict[str, str | None]:
        return {"client_ip": _read_audit_context()["client_ip"]}

    app.add_api_route("/", read_client_ip)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app, client=(peer, 50000)) as client:
        response = client.get("/", headers={"X-Forwarded-For": forwarded_for})

    assert response.json() == {"client_ip": expected}


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        (
            "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
            "edge/131.0.0.0",
        ),
        (
            "Mozilla/5.0 AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "chrome/131.0.0.0",
        ),
        ("Mozilla/5.0 Firefox/133.0", "firefox/133.0"),
        (
            "Mozilla/5.0 Version/18.0 Safari/605.1.15",
            "safari/18.0",
        ),
        (
            "mozilla/5.0 version/18.0 safari/605.1.15",
            "safari/18.0",
        ),
        ("Mozilla/5.0 SyntheticBrowser/1.0", "browser/other"),
    ],
)
def test_request_context_identifies_browser(user_agent: str, expected: str) -> None:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_user_agent() -> dict[str, str | None]:
        return {"user_agent": _read_audit_context()["user_agent"]}

    app.add_api_route("/", read_user_agent)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app) as client:
        response = client.get("/", headers={"User-Agent": user_agent})

    assert response.json() == {"user_agent": expected}


def test_request_context_reduces_unknown_user_agent() -> None:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_user_agent() -> dict[str, str | None]:
        return {"user_agent": _read_audit_context()["user_agent"]}

    app.add_api_route("/", read_user_agent)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app) as client:
        response = client.get(
            "/",
            headers={"User-Agent": "UnknownClient session=synthetic-opaque-value"},
        )

    assert response.json() == {"user_agent": "other"}


def test_client_ip_resolution_honors_custom_trusted_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A narrowed trust list stops private-range peers from speaking for clients."""
    monkeypatch.setattr(
        config,
        "TRACECAT__AUDIT_TRUSTED_PROXY_CIDRS",
        (ip_network("198.51.100.0/24"),),
    )
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_client_ip() -> dict[str, str | None]:
        return {"client_ip": _read_audit_context()["client_ip"]}

    app.add_api_route("/", read_client_ip)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app, client=("198.51.100.7", 50000)) as client:
        trusted = client.get("/", headers={"X-Forwarded-For": "203.0.113.9"})
    with TestClient(app, client=("10.0.0.5", 50000)) as client:
        untrusted = client.get("/", headers={"X-Forwarded-For": "203.0.113.9"})

    assert trusted.json() == {"client_ip": "203.0.113.9"}
    assert untrusted.json() == {"client_ip": "10.0.0.5"}


def test_invalid_forwarded_ip_falls_back_to_socket_peer() -> None:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_client_ip() -> dict[str, str | None]:
        return {"client_ip": _read_audit_context()["client_ip"]}

    app.add_api_route("/", read_client_ip)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app, client=("203.0.113.10", 50000)) as client:
        response = client.get("/", headers={"X-Forwarded-For": "not-an-ip"})

    assert response.json() == {"client_ip": "203.0.113.10"}


def test_no_forwarded_header_and_invalid_socket_peer_yields_none() -> None:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_client_ip() -> dict[str, str | None]:
        return {"client_ip": _read_audit_context()["client_ip"]}

    app.add_api_route("/", read_client_ip)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    with TestClient(app, client=("not-an-ip", 50000)) as client:
        response = client.get("/")

    assert response.json() == {"client_ip": None}


def _log_context_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)

    async def read_log_context(request: Request) -> RequestLogContext:
        return build_request_log_context(request)

    app.add_api_route("/", read_log_context)
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    return app


def test_request_log_context_attributes_an_unauthenticated_probe() -> None:
    with TestClient(_log_context_app(), client=("10.0.2.118", 50000)) as client:
        response = client.get(
            "/",
            headers={
                "X-Forwarded-For": "203.0.113.7",
                "User-Agent": "Mozilla/5.0 (synthetic-recon)",
                "X-Amzn-Trace-Id": (
                    "Self=1-67891234-12456789abcdef012345678;"
                    "Root=1-67891233-abcdef012345678912345678"
                ),
                "CF-Ray": "8f1a2b3c4d5e6f70-SJC",
            },
        )

    assert response.json() == {
        "client_ip": "203.0.113.7",
        "user_agent": "browser/other",
        "user_agent_raw": "Mozilla/5.0 (synthetic-recon)",
        "aws_trace_id": "1-67891233-abcdef012345678912345678",
        "cf_ray": "8f1a2b3c4d5e6f70-SJC",
        "credentials": [],
        "user_id": None,
        "service_account_id": None,
    }


def test_request_log_context_scrubs_credentials_keeps_emails_and_caps_user_agent() -> (
    None
):
    user_agent = (
        "UnknownClient (+ops@example.com) "
        "Basic sk-synthetic-opaque-basic "
        "Bearer sk-synthetic-opaque-bearer "
        "password=ops@example.com#synthetic-suffix "
        "api_key=tc_sk_synthetic_key.synthetic-tail "
        "tc_org_sk_synthetic_org_key tc_mcp_pat_synthetic_pat "
        "x-tracecat-service-key: synthetic-ua-service-key "
        "session=synthetic-ua-session "
        "https://example.test/webhooks/wf_synthetic/synthetic-webhook-secret\x01 "
        + "x"
        * 1200
    )
    with TestClient(_log_context_app()) as client:
        response = client.get(
            "/",
            headers={
                "User-Agent": user_agent,
                "Authorization": "  Bearer\tsynthetic-session-token",
                "Cookie": "session=synthetic-cookie",
                "x-tracecat-service-key": "synthetic-service-key",
                "x-tracecat-api-key": "synthetic-webhook-key",
                "X-Amzn-Trace-Id": "Root=not-a-trace-id",
                "CF-Ray": "not a ray id",
            },
        )

    context = response.json()
    assert context["user_agent"] == "other"
    assert context["user_agent_raw"].startswith("UnknownClient (+ops@example.com) ")
    assert len(context["user_agent_raw"]) == 1024
    assert "\x01" not in context["user_agent_raw"]
    for secret in (
        "sk-synthetic-opaque-basic",
        "sk-synthetic-opaque-bearer",
        "synthetic-suffix",
        "tc_sk_synthetic_key",
        "synthetic-tail",
        "tc_org_sk_synthetic_org_key",
        "tc_mcp_pat_synthetic_pat",
        "synthetic-ua-service-key",
        "synthetic-ua-session",
        "synthetic-webhook-secret",
        "synthetic-session-token",
        "synthetic-cookie",
        "synthetic-service-key",
        "synthetic-webhook-key",
    ):
        assert secret not in response.text
    assert context["aws_trace_id"] is None
    assert context["cf_ray"] is None
    assert context["credentials"] == ["bearer", "cookie", "service_key", "api_key"]


@pytest.mark.parametrize(
    ("raw_ua", "leaked_secret"),
    [
        ("Scanner Basic Yjph", "Yjph"),
        ("Scanner Basic ajpr", "ajpr"),
        ("Scanner Basic OnA=", "OnA="),
        ("Scanner Basic sk-abc123", "sk-abc123"),
        ("Scanner Basic [redacted]sk-abc123", "sk-abc123"),
        ("Scanner secret=Basic sk-abc123", "sk-abc123"),
        (
            "Scanner Basic eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.synthetic_sig",
            "synthetic_sig",
        ),
        ('Scanner session="synthetic-dangling-escape\\', "synthetic-dangling-escape"),
        ('Scanner token="synthetic-dangling-token\\', "synthetic-dangling-token"),
        (
            'curl/8.23.0 session="' + "synthetic-long-session-" * 60 + '"',
            "synthetic-long-session-",
        ),
    ],
)
def test_request_log_context_scrubs_edge_case_credentials_in_user_agent(
    raw_ua: str,
    leaked_secret: str,
) -> None:
    with TestClient(_log_context_app()) as client:
        response = client.get("/", headers={"User-Agent": raw_ua})

    context = response.json()
    assert context["user_agent_raw"] is not None
    assert len(context["user_agent_raw"]) <= 1024
    assert leaked_secret not in context["user_agent_raw"]


def test_request_log_context_classifies_auth_schemes_and_ignores_blank_headers() -> (
    None
):
    with TestClient(_log_context_app()) as client:
        basic = client.get("/", headers={"Authorization": "Basic dXNlcjpwYXNz"})
        custom = client.get("/", headers={"Authorization": "Digest username=alice"})
        blank = client.get(
            "/",
            headers={
                "Authorization": "   ",
                "Cookie": "   ",
                "x-tracecat-service-key": "  ",
                "x-tracecat-api-key": "",
            },
        )

    assert basic.json()["credentials"] == ["basic"]
    assert custom.json()["credentials"] == ["authorization"]
    assert blank.json()["credentials"] == []


@pytest.mark.anyio
async def test_request_log_context_names_pre_role_caller_and_middleware_resets_it() -> (
    None
):
    stale_user_id = uuid.uuid4()
    stale_service_account_id = uuid.uuid4()
    request_user_id = uuid.uuid4()
    request_service_account_id = uuid.uuid4()
    app = FastAPI()
    app.state.logger = type("Logger", (), {"debug": lambda *_args, **_kwargs: None})()
    middleware = RequestLoggingMiddleware(app)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "app": app,
        }
    )

    observed_before_set: dict[str, uuid.UUID | None] = {}
    observed_context: RequestLogContext | None = None

    async def call_next(req: Request) -> Response:
        nonlocal observed_context
        observed_before_set["user_id"] = ctx_request_user_id.get()
        observed_before_set["service_account_id"] = ctx_request_service_account_id.get()
        ctx_request_user_id.set(request_user_id)
        ctx_request_service_account_id.set(request_service_account_id)
        observed_context = build_request_log_context(req)
        return Response(status_code=200)

    user_token = ctx_request_user_id.set(stale_user_id)
    sa_token = ctx_request_service_account_id.set(stale_service_account_id)
    try:
        await middleware.dispatch(request, call_next)
        # Dispatch clears pre-role vars before call_next and restores prior
        # context values in finally.
        assert observed_before_set == {"user_id": None, "service_account_id": None}
        assert observed_context is not None
        assert observed_context["user_id"] == str(request_user_id)
        assert observed_context["service_account_id"] == str(request_service_account_id)
        assert ctx_request_user_id.get() == stale_user_id
        assert ctx_request_service_account_id.get() == stale_service_account_id
    finally:
        ctx_request_service_account_id.reset(sa_token)
        ctx_request_user_id.reset(user_token)


def test_request_log_context_prefers_established_role_over_pre_role_caller() -> None:
    stale_user_id = uuid.uuid4()
    service_account_id = uuid.uuid4()
    app = FastAPI()

    async def read_with_role(request: Request) -> RequestLogContext:
        user_token = ctx_request_user_id.set(stale_user_id)
        role_token = ctx_role.set(
            Role(
                type="service_account",
                service_id="tracecat-api",
                organization_id=uuid.uuid4(),
                service_account_id=service_account_id,
            )
        )
        try:
            return build_request_log_context(request)
        finally:
            ctx_role.reset(role_token)
            ctx_request_user_id.reset(user_token)

    app.add_api_route("/", read_with_role)
    with TestClient(app) as client:
        context = client.get("/").json()

    assert context["user_id"] is None
    assert context["service_account_id"] == str(service_account_id)
