import uuid
from ipaddress import ip_network

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from tracecat import config
from tracecat.contexts import ctx_request_audit, ctx_request_user_id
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


def test_request_log_context_redacts_credentials_and_bounds_user_agent() -> None:
    user_agent = (
        "UnknownClient (+ops@example.com) Authorization: Bearer synthetic-token\x01 "
        + "x" * 600
    )
    with TestClient(_log_context_app()) as client:
        response = client.get(
            "/",
            headers={
                "User-Agent": user_agent,
                "Authorization": "Bearer synthetic-session-token",
                "Cookie": "session=synthetic-cookie",
                "x-tracecat-service-key": "synthetic-service-key",
                "X-Amzn-Trace-Id": "Root=not-a-trace-id",
                "CF-Ray": "not a ray id",
            },
        )

    context = response.json()
    assert "synthetic-token" not in response.text
    assert "synthetic-session-token" not in response.text
    assert "synthetic-cookie" not in response.text
    assert "synthetic-service-key" not in response.text
    assert context["user_agent_raw"].startswith("UnknownClient (+ops@example.com)")
    assert "\x01" not in context["user_agent_raw"]
    assert len(context["user_agent_raw"]) <= 1024
    assert context["aws_trace_id"] is None
    assert context["cf_ray"] is None
    assert context["credentials"] == ["bearer", "cookie", "service_key"]


def test_request_log_context_names_the_session_user_before_a_role() -> None:
    user_id = uuid.uuid4()
    app = FastAPI()

    async def read_log_context(request: Request) -> RequestLogContext:
        ctx_request_user_id.set(user_id)
        return build_request_log_context(request)

    app.add_api_route("/", read_log_context)
    with TestClient(app) as client:
        response = client.get("/")

    assert response.json()["user_id"] == str(user_id)


def test_request_log_context_redacts_opaque_basic_and_bearer_tokens() -> None:
    with TestClient(_log_context_app()) as client:
        response = client.get(
            "/",
            headers={
                "User-Agent": "Scanner Basic sk-abc123 Bearer synthetic-opaque-token",
            },
        )

    user_agent_raw = response.json()["user_agent_raw"]
    assert "sk-abc123" not in user_agent_raw
    assert "synthetic-opaque-token" not in user_agent_raw
    assert user_agent_raw == "Scanner Basic [REDACTED] Bearer [REDACTED]"


def test_request_log_context_caps_user_agent_raw_at_1024_chars() -> None:
    with TestClient(_log_context_app()) as client:
        response = client.get(
            "/",
            headers={"User-Agent": "a" * 1100},
        )

    user_agent_raw = response.json()["user_agent_raw"]
    assert len(user_agent_raw) == 1024
    assert user_agent_raw == "a" * 1024
