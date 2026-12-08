from collections.abc import Mapping
from typing import Any, cast

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError

from tracecat.agent.otel_config import (
    AgentOtelConfig,
    resolve_agent_otel_config,
    secret_otel_headers,
    validate_otel_header_items,
)


def test_resolve_org_agent_otel_config_keeps_endpoint_host_side() -> None:
    resolved = resolve_agent_otel_config(
        org_config=AgentOtelConfig(
            enabled=True,
            endpoint=HttpUrl("https://collector.example.com"),
        ),
        org_headers={"Authorization": "Bearer token"},
    )

    assert resolved.enabled is True
    assert resolved.sandbox_env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
    # The shim is the endpoint's single writer; the resolver never emits one.
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in resolved.sandbox_env
    # Tenant headers stay host-side; the sandbox gets only a receiver JWT later.
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in resolved.sandbox_env
    assert resolved.sandbox_env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
    assert (
        resolved.collector_env["OTEL_EXPORTER_OTLP_ENDPOINT"]
        == "https://collector.example.com/"
    )
    assert resolved.headers["Authorization"].get_secret_value() == "Bearer token"


def test_disabled_org_config_resolves_to_empty_envs() -> None:
    resolved = resolve_agent_otel_config(
        org_config=None,
        org_headers={"Authorization": "Bearer org"},
    )

    assert resolved.enabled is False
    assert resolved.sandbox_env == {}
    assert resolved.collector_env == {}
    assert resolved.headers == {}


@pytest.mark.parametrize(
    "payload",
    [
        {"enabled": True, "env": {"OTEL_LOGS_EXPORTER": "console"}},
        {"protocol": "grpc"},
        {"logs_exporters": ["otlp"]},
    ],
)
def test_agent_otel_config_rejects_extra_fields(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AgentOtelConfig.model_validate(payload)


@pytest.mark.parametrize("interval", [0, -1])
def test_agent_otel_config_rejects_non_positive_interval(interval: int) -> None:
    with pytest.raises(ValidationError):
        AgentOtelConfig(metric_export_interval_ms=interval)


def test_agent_otel_config_rejects_empty_resource_attribute() -> None:
    with pytest.raises(ValidationError, match="cannot be empty"):
        AgentOtelConfig(resource_attributes={"service.name": "  "})


# Fragments are never sent over HTTP, and a bare delimiter parses as an empty
# query/fragment; the relay would append the OTLP signal path after either and
# deliver to the wrong URL.
@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        (
            "https://user:password@collector.example.com",
            "must not embed credentials",
        ),
        (
            "https://collector.example.com/v1?api-key=secret",
            "must not include a query string",
        ),
        ("https://collector.example.com/base#fragment", "must not include a fragment"),
        ("https://collector.example.com/base?", "must not include a query string"),
        ("https://collector.example.com/base#", "must not include a fragment"),
    ],
)
def test_agent_otel_config_rejects_unsafe_endpoint(endpoint: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        AgentOtelConfig.model_validate({"enabled": True, "endpoint": endpoint})


@pytest.mark.parametrize(
    ("kwargs", "requires_endpoint"),
    [
        ({"enabled": True}, True),
        ({"enabled": True, "metrics_enabled": False}, True),
        (
            {
                "enabled": True,
                "metrics_enabled": False,
                "logs_enabled": False,
                "traces_enabled": True,
            },
            True,
        ),
        ({"enabled": False}, False),
        ({"enabled": True, "metrics_enabled": False, "logs_enabled": False}, False),
    ],
)
def test_agent_otel_config_endpoint_requirement(
    kwargs: dict[str, Any], requires_endpoint: bool
) -> None:
    if requires_endpoint:
        with pytest.raises(ValidationError, match="no endpoint is configured"):
            AgentOtelConfig(**kwargs)
    else:
        otel_config = AgentOtelConfig(**kwargs)
        assert otel_config.enabled is kwargs["enabled"]
        if kwargs["enabled"]:
            env = otel_config.to_env()
            assert env["OTEL_METRICS_EXPORTER"] == "none"
            assert env["OTEL_LOGS_EXPORTER"] == "none"


@pytest.mark.parametrize("traces_enabled", [True, False])
def test_traces_beta_flag_follows_traces_enabled(traces_enabled: bool) -> None:
    env = AgentOtelConfig(
        enabled=True,
        endpoint=HttpUrl("https://collector.example.com"),
        traces_enabled=traces_enabled,
    ).to_env()

    assert env["OTEL_TRACES_EXPORTER"] == ("otlp" if traces_enabled else "none")
    if traces_enabled:
        assert env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
    else:
        assert "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA" not in env


def test_agent_otel_config_serializes_typed_fields_to_env() -> None:
    otel_config = AgentOtelConfig(
        enabled=True,
        endpoint=HttpUrl("https://collector.example.com:4318"),
        logs_enabled=False,
        metrics_temporality="cumulative",
        metric_export_interval_ms=10_000,
        logs_export_interval_ms=5_000,
        metrics_include_session_id=False,
        metrics_include_version=True,
        metrics_include_account_uuid=False,
        log_user_prompts=True,
        log_tool_details=False,
        log_tool_content=True,
        resource_attributes={"service.name": "tracecat agent", "key,1": "value=1"},
    )

    assert otel_config.to_env() == {
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://collector.example.com:4318/",
        "OTEL_METRICS_EXPORTER": "otlp",
        "OTEL_LOGS_EXPORTER": "none",
        "OTEL_TRACES_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "cumulative",
        "OTEL_METRIC_EXPORT_INTERVAL": "10000",
        "OTEL_LOGS_EXPORT_INTERVAL": "5000",
        "OTEL_METRICS_INCLUDE_SESSION_ID": "0",
        "OTEL_METRICS_INCLUDE_VERSION": "1",
        "OTEL_METRICS_INCLUDE_ACCOUNT_UUID": "0",
        "OTEL_LOG_USER_PROMPTS": "1",
        "OTEL_LOG_TOOL_DETAILS": "0",
        "OTEL_LOG_TOOL_CONTENT": "1",
        "OTEL_RESOURCE_ATTRIBUTES": "key%2C1=value%3D1,service.name=tracecat%20agent",
    }


def test_unset_agent_otel_fields_are_omitted_from_env() -> None:
    env = AgentOtelConfig(
        enabled=True, endpoint=HttpUrl("https://collector.example.com")
    ).to_env()

    assert env == {
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://collector.example.com/",
        "OTEL_METRICS_EXPORTER": "otlp",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_TRACES_EXPORTER": "none",
    }


def test_secret_otel_headers_wraps_values() -> None:
    assert secret_otel_headers(None) == {}
    headers = secret_otel_headers(
        {"x-api-key": "secret", "Authorization": SecretStr("Bearer token")}
    )

    assert headers["x-api-key"].get_secret_value() == "secret"
    assert headers["Authorization"].get_secret_value() == "Bearer token"


@pytest.mark.parametrize(
    "headers",
    [
        {"Bad Header": "x"},
        {"Authorization\n": "x"},
        {"Auth\u00e9": "x"},
        {"Authorization": "bad\nvalue"},
        {"Authorization": "  edge  "},
        {"Authorization": "bad\x01value"},
        # Non-ASCII: httpx ASCII-encodes header values at request build time.
        {"Authorization": "café"},
    ],
)
def test_validate_otel_header_items_rejects_unsendable(
    headers: dict[str, str],
) -> None:
    with pytest.raises(ValueError):
        validate_otel_header_items(headers)


def test_validate_otel_header_items_accepts_token_names() -> None:
    validate_otel_header_items(
        {"Authorization": "Bearer token", "X-Api-Key": "k", "x_custom": "v"}
    )
    assert secret_otel_headers({}) == {}


_VALUE_ERROR = "must have a non-empty string value"
_NAME_ERROR = "header names must be valid HTTP header names"


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        pytest.param({"x-api-key": ""}, _VALUE_ERROR, id="empty-value"),
        pytest.param({"x-api-key": "   "}, _VALUE_ERROR, id="blank-value"),
        pytest.param(
            {"x-api-key": SecretStr("   ")}, _VALUE_ERROR, id="blank-secret-value"
        ),
        pytest.param({"x-api-key": 1}, _VALUE_ERROR, id="non-string-value"),
        pytest.param({"  ": "secret"}, _NAME_ERROR, id="blank-name"),
        # Non-string keys can only arrive from untyped deserialized input.
        pytest.param({1: "secret"}, _NAME_ERROR, id="non-string-name"),
    ],
)
def test_validate_otel_header_items_rejects_malformed_headers(
    headers: dict[Any, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate_otel_header_items(cast(Mapping[str, Any], headers))
    with pytest.raises(ValueError, match=message):
        secret_otel_headers(cast(Mapping[str, Any], headers))
