import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import litellm
import pytest
import yaml
from botocore.exceptions import ClientError
from fastapi import HTTPException
from litellm.caching.dual_cache import DualCache
from litellm.exceptions import (
    AuthenticationError,
    BudgetExceededError,
    PermissionDeniedError,
    RateLimitError,
)
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.proxy._types import ProxyException, UserAPIKeyAuth
from litellm.proxy.common_request_processing import ProxyBaseLLMRequestProcessing
from litellm.proxy.utils import ProxyLogging
from litellm.router import Router
from litellm.types.utils import CallTypesLiteral
from openai import AsyncOpenAI
from starlette.requests import Request

from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.server_facts import (
    compute_stored_auto_match,
    decode_ollama_facts,
    resolve_catalog_row_facts,
)
from tracecat.agent.catalog.types import CatalogModelFacts
from tracecat.agent.diagnostics import MAX_LLM_ERROR_BODY_BYTES
from tracecat.agent.exceptions import (
    FederatedCredentialRouteError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation.schemas import FederatedCredentialsResponse
from tracecat.agent.gateway import (
    TracecatCallbackHandler,
    _credential_cache_key,
    _filter_allowed_model_settings,
    _get_gateway_model_facts,
    _inject_provider_credentials,
    _resolve_bedrock_runtime_credentials,
    get_provider_credentials,
    user_api_key_auth,
)
from tracecat.agent.gateway_providers import GATEWAY_PROVIDER_SPECS
from tracecat.agent.gateway_reasoning import send_reasoning_level_as_provider_parameter
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.sandbox.llm_proxy import _http_error_classification
from tracecat.agent.tokens import LLMRouteClaim, mint_llm_token, verify_llm_token
from tracecat.agent.usage.types import LLMUsageClaim
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotFoundError,
    TracecatAuthorizationError,
    TracecatValidationError,
)
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorKind,
    RuntimeErrorOwner,
)

_HAIKU_MODEL_ID = "anthropic.claude-3-haiku-20240307-v1:0"
_AZURE_AI_CREDS = {
    "AZURE_API_BASE": "https://example.services.ai.azure.com/anthropic",
    "AZURE_API_KEY": "test-azure-ai-key",
    "AZURE_AI_MODEL_NAME": "claude-sonnet-4-5",
}
_BEDROCK_KEYS = {"AWS_ACCESS_KEY_ID": "AKIA123", "AWS_SECRET_ACCESS_KEY": "secret"}


def _resolved_credentials(
    values: dict[str, str],
    source: ProviderCredentialSource = ProviderCredentialSource.WORKSPACE_SECRET,
    provider: str = "",
) -> ResolvedProviderCredentials:
    return ResolvedProviderCredentials(source=source, provider=provider, values=values)


@pytest.mark.parametrize(
    ("model", "provider", "creds", "expected", "absent"),
    [
        pytest.param(
            "gemini-2.5-flash",
            "gemini",
            {"GEMINI_API_KEY": "test-gemini-key"},
            {"api_key": "test-gemini-key", "model": "gemini/gemini-2.5-flash"},
            (),
            id="gemini",
        ),
        pytest.param(
            "mistral-large-latest",
            "mistral",
            {"MISTRAL_API_KEY": "test-mistral-key"},
            {"api_key": "test-mistral-key", "model": "mistral/mistral-large-latest"},
            (),
            id="mistral",
        ),
        pytest.param(
            "mistral-large-latest",
            "mistral",
            {
                "MISTRAL_API_KEY": "test-mistral-key",
                "MISTRAL_BASE_URL": "https://api.mistral.example/v1",
            },
            {
                "api_key": "test-mistral-key",
                "api_base": "https://api.mistral.example/v1",
            },
            (),
            id="mistral-base-url",
        ),
        pytest.param(
            "gpt-5",
            "openai",
            {
                "OPENAI_API_KEY": "test-openai-key",
                "OPENAI_BASE_URL": "https://api.openai.example/v1",
            },
            {
                "api_key": "test-openai-key",
                "api_base": "https://api.openai.example/v1",
            },
            (),
            id="openai-base-url",
        ),
        pytest.param(
            "azure_ai",
            "azure_ai",
            _AZURE_AI_CREDS,
            {
                "api_key": "test-azure-ai-key",
                "api_base": "https://example.services.ai.azure.com/anthropic",
                "model": "azure_ai/claude-sonnet-4-5",
            },
            ("api_version",),
            id="azure-ai-without-api-version",
        ),
        pytest.param(
            "azure_ai",
            "azure_ai",
            {**_AZURE_AI_CREDS, "AZURE_API_VERSION": "2024-05-01-preview"},
            {
                "api_version": "2024-05-01-preview",
                "model": "azure_ai/claude-sonnet-4-5",
            },
            (),
            id="azure-ai-with-api-version",
        ),
        pytest.param(
            "bedrock",
            "bedrock",
            {
                **_BEDROCK_KEYS,
                "AWS_SESSION_TOKEN": "session-token",
                "AWS_REGION": "us-west-2",
                "AWS_MODEL_ID": _HAIKU_MODEL_ID,
            },
            {
                "aws_access_key_id": "AKIA123",
                "aws_secret_access_key": "secret",
                "aws_session_token": "session-token",
                "aws_region_name": "us-west-2",
                "model": f"bedrock/{_HAIKU_MODEL_ID}",
            },
            (),
            id="bedrock-static-keys",
        ),
        pytest.param(
            "bedrock",
            "bedrock",
            {**_BEDROCK_KEYS, "AWS_MODEL_ID": _HAIKU_MODEL_ID},
            {"model": f"bedrock/{_HAIKU_MODEL_ID}"},
            (),
            id="bedrock-invoke-when-converse-absent",
        ),
        pytest.param(
            "bedrock",
            "bedrock",
            {
                **_BEDROCK_KEYS,
                "AWS_MODEL_ID": _HAIKU_MODEL_ID,
                "AWS_BEDROCK_USE_CONVERSE": "true",
            },
            {"model": f"bedrock/converse/{_HAIKU_MODEL_ID}"},
            (),
            id="bedrock-converse-model-id",
        ),
        pytest.param(
            "bedrock",
            "bedrock",
            {
                **_BEDROCK_KEYS,
                "AWS_INFERENCE_PROFILE_ID": f"us.{_HAIKU_MODEL_ID}",
                "AWS_BEDROCK_USE_CONVERSE": "true",
            },
            {"model": f"bedrock/converse/us.{_HAIKU_MODEL_ID}"},
            (),
            id="bedrock-converse-inference-profile",
        ),
        pytest.param(
            "bedrock",
            "bedrock",
            {
                **_BEDROCK_KEYS,
                "AWS_MODEL_ID": _HAIKU_MODEL_ID,
                "AWS_BEDROCK_USE_CONVERSE": "false",
            },
            {"model": f"bedrock/{_HAIKU_MODEL_ID}"},
            (),
            id="bedrock-converse-false",
        ),
    ],
)
def test_inject_provider_credentials(
    provider_credentials: AsyncMock,
    model: str,
    provider: str,
    creds: dict[str, str],
    expected: dict[str, str],
    absent: tuple[str, ...],
) -> None:
    data: dict[str, Any] = {"model": model}

    _inject_provider_credentials(data, provider, creds)

    assert {key: data.get(key) for key in expected} == expected
    for key in absent:
        assert key not in data


def test_mistral_missing_api_key_raises(
    provider_credentials: AsyncMock,
) -> None:
    data = {"model": "mistral-large-latest"}

    with pytest.raises(ProxyException):
        _inject_provider_credentials(data, "mistral", {})


def test_filter_allowed_model_settings_still_drops_thinking_for_openai() -> None:
    filtered = _filter_allowed_model_settings(
        {
            "thinking": {"type": "enabled", "budget_tokens": 1024},
            "temperature": 0.2,
        },
        provider="openai",
    )

    assert filtered["temperature"] == 0.2
    assert "thinking" not in filtered


@pytest.mark.anyio
async def test_bedrock_resolves_assumed_role_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, str] = {}

    def mock_assume_bedrock_role(
        role_arn: str,
        *,
        external_id: str,
        session_name: str,
    ) -> dict[str, str]:
        captured["role_arn"] = role_arn
        captured["external_id"] = external_id
        captured["session_name"] = session_name
        return {
            "AWS_ACCESS_KEY_ID": "ASIA456",
            "AWS_SECRET_ACCESS_KEY": "assumed-secret",
            "AWS_SESSION_TOKEN": "assumed-session-token",
        }

    monkeypatch.setattr(
        "tracecat.agent.gateway._assume_bedrock_role",
        mock_assume_bedrock_role,
    )

    resolved = await _resolve_bedrock_runtime_credentials(
        {
            "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/customer-role",
            "AWS_ROLE_SESSION_NAME": "custom-audit-session",
            "TRACECAT_AWS_EXTERNAL_ID": "ws-external-id",
            "AWS_REGION": "us-west-2",
            "AWS_MODEL_ID": "anthropic.claude-3-haiku-20240307-v1:0",
            "AWS_BEARER_TOKEN_BEDROCK": "ignored-bearer-token",
        }
    )

    assert captured == {
        "role_arn": "arn:aws:iam::123456789012:role/customer-role",
        "external_id": "ws-external-id",
        "session_name": "custom-audit-session",
    }
    assert resolved["AWS_ACCESS_KEY_ID"] == "ASIA456"
    assert resolved["AWS_SECRET_ACCESS_KEY"] == "assumed-secret"
    assert resolved["AWS_SESSION_TOKEN"] == "assumed-session-token"
    assert resolved["AWS_BEARER_TOKEN_BEDROCK"] == "ignored-bearer-token"


@pytest.mark.anyio
async def test_bedrock_role_credentials_require_external_id() -> None:
    with pytest.raises(ProxyException) as exc_info:
        await _resolve_bedrock_runtime_credentials(
            {
                "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/customer-role",
                "AWS_REGION": "us-west-2",
                "AWS_MODEL_ID": "anthropic.claude-3-haiku-20240307-v1:0",
            }
        )

    assert exc_info.value.code == "400"
    assert "workspace External ID" in exc_info.value.message


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failing_step", "error_code", "operation", "status_code", "wire_type", "owner"),
    [
        pytest.param(
            "workspace",
            "AccessDenied",
            "AssumeRole",
            403,
            "tracecat_llm_provider_role_denied",
            RuntimeErrorOwner.USER,
            id="workspace-role-denial-is-user-owned",
        ),
        pytest.param(
            "workspace",
            "Throttling",
            "AssumeRole",
            401,
            "auth_error",
            RuntimeErrorOwner.PLATFORM,
            id="other-workspace-sts-failure-stays-platform",
        ),
        pytest.param(
            "source",
            "AccessDenied",
            "AssumeRoleWithWebIdentity",
            401,
            "auth_error",
            RuntimeErrorOwner.PLATFORM,
            id="gateway-irsa-denial-stays-platform",
        ),
        pytest.param(
            "source",
            "AccessDenied",
            "AssumeRole",
            401,
            "auth_error",
            RuntimeErrorOwner.PLATFORM,
            id="gateway-role-chain-denial-stays-platform",
        ),
    ],
)
async def test_bedrock_assume_role_failure_classification(
    monkeypatch: pytest.MonkeyPatch,
    failing_step: str,
    error_code: str,
    operation: str,
    status_code: int,
    wire_type: str,
    owner: RuntimeErrorOwner,
) -> None:
    """Only a denial of the workspace AssumeRole request is workspace-owned.

    A failure resolving the gateway's own credentials happens before AWS sees
    the workspace role, even when it is an AccessDenied on AssumeRole (role
    chaining), so it stays platform-owned and retryable, as do other STS
    failures. Neither path echoes the role ARN or the STS error message.
    """
    role_arn = "arn:aws:iam::123456789012:role/synthetic-role"
    sts_message = "synthetic-sts-detail"
    error = ClientError(
        {"Error": {"Code": error_code, "Message": f"{sts_message} {role_arn}"}},
        operation,
    )

    def assume_role(**_: object) -> None:
        raise error

    def gateway_sts_client() -> SimpleNamespace:
        if failing_step == "source":
            raise error
        return SimpleNamespace(assume_role=assume_role)

    monkeypatch.setattr(
        "tracecat.agent.gateway._gateway_sts_client", gateway_sts_client
    )

    with pytest.raises(ProxyException) as exc_info:
        await _resolve_bedrock_runtime_credentials(
            {
                "AWS_ROLE_ARN": role_arn,
                "TRACECAT_AWS_EXTERNAL_ID": "ws-external-id",
                "AWS_REGION": "us-west-2",
            }
        )

    wire_error = exc_info.value.to_dict()
    assert exc_info.value.code == str(status_code)
    assert wire_error["type"] == wire_type
    classification = _http_error_classification(
        status_code,
        route_is_direct=False,
        body=json.dumps({"error": wire_error}).encode(),
    )
    assert classification.owner is owner
    if owner is RuntimeErrorOwner.USER:
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
    else:
        assert classification.kind is RuntimeErrorKind.AGENT_EXECUTOR_UNCLASSIFIED
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
    for text in (json.dumps(wire_error), classification.message):
        assert role_arn not in text
        assert sts_message not in text


def test_bedrock_rejects_ambient_credential_fallback(
    provider_credentials: AsyncMock,
) -> None:
    data = {"model": "bedrock"}
    creds = {
        "AWS_REGION": "us-west-2",
        "AWS_MODEL_ID": "anthropic.claude-3-haiku-20240307-v1:0",
    }

    with pytest.raises(ProxyException) as exc_info:
        _inject_provider_credentials(data, "bedrock", creds)

    assert exc_info.value.code == "401"
    assert "resolved before request dispatch" in exc_info.value.message


def test_litellm_config_routes_provider_placeholders_before_catch_all() -> None:
    config_path = (
        Path(__file__).resolve().parents[2]
        / "tracecat"
        / "agent"
        / "litellm_config.yaml"
    )
    config = yaml.safe_load(config_path.read_text())
    router = Router(model_list=config["model_list"])

    def resolved_model(route_name: str) -> Any:
        route = router.get_model_list(model_name=route_name)
        assert route is not None
        litellm_params = route[0]["litellm_params"]
        assert litellm_params is not None
        model = litellm_params.get("model")
        assert model is not None
        return model

    # Provider wildcard routes resolve before the OpenAI catch-all
    assert resolved_model("bedrock/*") == "bedrock/*"
    assert resolved_model("vertex_ai/*") == "vertex_ai/*"
    assert resolved_model("azure/*") == "azure/*"
    assert resolved_model("azure_ai/*") == "azure_ai/*"
    assert resolved_model("mistral/*") == "mistral/*"
    # Every managed gateway provider needs its own route, or its prefixed
    # model ID falls through to the catch-all and is forwarded upstream as-is.
    for spec in GATEWAY_PROVIDER_SPECS.values():
        if spec.litellm_prefix is not None:
            prefix = spec.litellm_prefix
            assert resolved_model(f"{prefix}/*") == f"{prefix}/*"
    # Unqualified names fall through to the hosted_vllm catch-all so they
    # bridge to Chat Completions instead of the Responses API.
    assert resolved_model("custom") == "hosted_vllm/custom"


@pytest.mark.anyio
async def test_litellm_config_does_not_cool_down_per_request_credentials() -> None:
    # Injected keys make LiteLLM register one deployment per credential and
    # model; a cooldown would turn this caller's next 401 into a gateway 503.
    config_path = (
        Path(__file__).resolve().parents[2]
        / "tracecat"
        / "agent"
        / "litellm_config.yaml"
    )
    config = yaml.safe_load(config_path.read_text())
    router = Router(
        model_list=config["model_list"],
        **config["router_settings"],
        num_retries=0,
        retry_after=0,
    )
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            401,
            request=request,
            json={
                "error": {
                    "message": "Incorrect API key provided",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        for _ in range(3):
            client = AsyncOpenAI(
                api_key="synthetic-invalid-key",
                http_client=http_client,
                max_retries=0,
            )
            with pytest.raises(AuthenticationError):
                await router.acompletion(
                    model="openai/synthetic-model",
                    messages=[{"role": "user", "content": "synthetic prompt"}],
                    api_key="synthetic-invalid-key",
                    client=client,
                )

    assert calls == 3
    assert not await router.cooldown_cache.async_get_active_cooldowns(
        model_ids=router.get_model_ids(), parent_otel_span=None
    )


def _make_request(
    path: str,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    query_string: bytes = b"",
    json_body: dict[str, Any] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "method": "POST" if json_body is not None else "GET",
        "path": path,
        "headers": headers or [],
        "query_string": query_string,
        "scheme": "http",
        "server": ("127.0.0.1", 4000),
        "client": ("127.0.0.1", 12345),
    }
    if json_body is None:
        return Request(scope)

    body = json.dumps(json_body).encode()
    sent = False

    async def receive() -> dict[str, object]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@pytest.mark.anyio
async def test_user_api_key_auth_allows_health_readiness_without_token() -> None:
    auth = await user_api_key_auth(_make_request("/health/readiness"), api_key=None)

    assert auth.api_key == "health-probe"
    assert auth.user_role == "internal_user_viewer"


def test_verify_llm_token_rejects_invalid_token_type() -> None:
    with pytest.raises(ValueError, match="Invalid LLM token"):
        verify_llm_token("")


@pytest.mark.anyio
async def test_user_api_key_auth_rejects_invalid_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.agent.gateway.verify_llm_token",
        lambda _: (_ for _ in ()).throw(ValueError("bad token")),
    )

    with pytest.raises(ProxyException) as exc_info:
        await user_api_key_auth(
            request=_make_request("/v1/chat/completions"),
            api_key="bad-token",
        )
    assert exc_info.value.message == "Invalid or expired token"
    assert exc_info.value.to_dict()["type"] == "tracecat_llm_token_invalid"
    assert exc_info.value.code == "401"


@pytest.mark.parametrize(
    "provider",
    [
        "openai",
        "anthropic",
        "gemini",
        "mistral",
        "bedrock",
        "vllm",
        "litellm",
        "openrouter",
    ],
)
def test_missing_provider_credentials_have_distinct_wire_code(
    provider_credentials: AsyncMock, provider: str
) -> None:
    with pytest.raises(ProxyException) as exc_info:
        _inject_provider_credentials({"model": "synthetic-model"}, provider, {})

    assert exc_info.value.code == "401"
    assert exc_info.value.to_dict()["type"] == "tracecat_llm_provider_auth_failed"
    classification = _http_error_classification(
        int(exc_info.value.code),
        route_is_direct=False,
        body=json.dumps({"error": exc_info.value.to_dict()}).encode(),
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_PROVIDER_AUTH_FAILED
    assert classification.owner is RuntimeErrorOwner.USER


def _patch_catalog_credentials_error(
    monkeypatch: pytest.MonkeyPatch, provider_credentials: AsyncMock, error: Exception
) -> None:
    @asynccontextmanager
    async def _session() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_async_session_context_manager",
        _session,
    )
    provider_credentials.side_effect = error


@pytest.mark.anyio
async def test_disabled_catalog_model_has_distinct_wire_code(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog_credentials_error(
        monkeypatch,
        provider_credentials,
        AgentModelNotEnabledError("Catalog row is not enabled for this workspace"),
    )

    with pytest.raises(ProxyException) as exc_info:
        await get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="anthropic",
            catalog_id=uuid.uuid4(),
        )

    assert exc_info.value.code == "403"
    assert exc_info.value.to_dict()["type"] == "tracecat_llm_model_not_enabled"
    classification = _http_error_classification(
        int(exc_info.value.code),
        route_is_direct=False,
        body=json.dumps({"error": exc_info.value.to_dict()}).encode(),
    )
    assert classification.kind is RuntimeErrorKind.AGENT_CONFIGURATION_INVALID
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE


@pytest.mark.anyio
async def test_other_catalog_authorization_errors_are_not_model_not_enabled(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog_credentials_error(
        monkeypatch,
        provider_credentials,
        TracecatAuthorizationError("Synthetic authorization failure"),
    )

    with pytest.raises(TracecatAuthorizationError):
        await get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="anthropic",
            catalog_id=uuid.uuid4(),
        )


@pytest.mark.anyio
async def test_validation_error_in_provider_credentials_returns_400_config_error(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_catalog_credentials_error(
        monkeypatch,
        provider_credentials,
        TracecatValidationError(
            "Azure Entra rejected the configured client credentials."
        ),
    )

    with pytest.raises(ProxyException) as exc_info:
        await get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="azure_openai",
            catalog_id=uuid.uuid4(),
        )

    assert exc_info.value.code == "400"
    assert exc_info.value.to_dict()["type"] == "config_error"
    assert (
        "Azure Entra rejected the configured client credentials."
        in exc_info.value.message
    )


@pytest.mark.parametrize(
    (
        "root_model",
        "root_provider",
        "route_key",
        "route_model",
        "route_provider",
        "preserves_metadata",
    ),
    [
        pytest.param(
            "claude-sonnet-4",
            "anthropic",
            None,
            None,
            None,
            True,
            id="anthropic-root",
        ),
        pytest.param("bedrock", "bedrock", None, None, None, False, id="bedrock-root"),
        pytest.param(
            "gpt-5",
            "openai",
            "anthropic/claude-sonnet-4",
            "claude-sonnet-4",
            "anthropic",
            True,
            id="anthropic-route",
        ),
        pytest.param(
            "claude-sonnet-4",
            "anthropic",
            "openai/gpt-5",
            "gpt-5",
            "openai",
            False,
            id="non-anthropic-route",
        ),
    ],
)
@pytest.mark.anyio
async def test_user_api_key_auth_applies_anthropic_beta_metadata_by_route(
    monkeypatch: pytest.MonkeyPatch,
    root_model: str,
    root_provider: str,
    route_key: str | None,
    route_model: str | None,
    route_provider: str | None,
    preserves_metadata: bool,
) -> None:
    routes = (
        {route_key: LLMRouteClaim(model=route_model, provider=route_provider)}
        if route_key and route_model and route_provider
        else {}
    )
    monkeypatch.setattr(
        "tracecat.agent.gateway.verify_llm_token",
        lambda _: SimpleNamespace(
            workspace_id="00000000-0000-0000-0000-000000000001",
            organization_id="00000000-0000-0000-0000-000000000002",
            session_id="00000000-0000-0000-0000-000000000003",
            catalog_id=None,
            use_workspace_credentials=False,
            model=root_model,
            provider=root_provider,
            base_url=None,
            model_settings={},
            preset_id=None,
            routes=routes,
            usage=LLMUsageClaim(),
        ),
    )
    request = _make_request(
        "/v1/messages",
        headers=[(b"anthropic-beta", b"clear_thinking_20251015")],
        query_string=b"beta=true",
        json_body={"model": route_key} if route_key else None,
    )

    await user_api_key_auth(request, api_key="valid-token")

    if preserves_metadata:
        assert request.headers["anthropic-beta"] == "clear_thinking_20251015"
        assert request.query_params["beta"] == "true"
    else:
        assert request.headers.get("anthropic-beta") is None
        assert "beta" not in request.query_params


@pytest.mark.anyio
async def test_user_api_key_auth_preserves_legacy_workspace_credentials_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.agent.gateway.verify_llm_token",
        lambda _: SimpleNamespace(
            workspace_id="00000000-0000-0000-0000-000000000001",
            organization_id="00000000-0000-0000-0000-000000000002",
            session_id="00000000-0000-0000-0000-000000000003",
            catalog_id=None,
            use_workspace_credentials=True,
            model="gpt-5",
            provider="openai",
            base_url=None,
            model_settings={},
            usage=LLMUsageClaim(),
            preset_id=None,
        ),
    )

    auth = await user_api_key_auth(
        request=_make_request("/v1/chat/completions"),
        api_key="valid-token",
    )

    assert auth.metadata["use_workspace_credentials"] is True


@pytest.mark.anyio
async def test_gateway_resolves_each_route_with_its_token_preset(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tracecat.config.TRACECAT__SERVICE_KEY", "synthetic-signing-key-for-tests-only"
    )
    get_credentials = AsyncMock(
        return_value=_resolved_credentials({"OPENAI_API_KEY": "synthetic"})
    )
    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials", get_credentials
    )
    root_preset_id, subagent_preset_id = uuid.uuid4(), uuid.uuid4()
    token = mint_llm_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        model="gpt-5",
        provider="openai",
        preset_id=root_preset_id,
        routes={
            "openai/gpt-5-mini": LLMRouteClaim(
                model="gpt-5-mini",
                provider="openai",
                agent_preset=AgentPresetVersionRef(
                    preset_id=subagent_preset_id, preset_version_id=uuid.uuid4()
                ),
            )
        },
        usage=LLMUsageClaim(),
    )
    auth = await user_api_key_auth(
        request=_make_request("/v1/chat/completions"), api_key=token
    )

    for model in ("gpt-5", "openai/gpt-5-mini"):
        await TracecatCallbackHandler().async_pre_call_hook(
            user_api_key_dict=auth,
            cache=cast(DualCache, object()),
            data={"model": model},
            call_type="completion",
        )

    assert [call.kwargs["preset_id"] for call in get_credentials.await_args_list] == [
        root_preset_id,
        subagent_preset_id,
    ]


@pytest.mark.anyio
async def test_gateway_resolves_the_workspace_key_for_a_token_without_a_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork's token names no preset; its usage preset never picks the key."""
    monkeypatch.setattr(
        "tracecat.config.TRACECAT__SERVICE_KEY", "synthetic-signing-key-for-tests-only"
    )
    get_credentials = AsyncMock(
        return_value=_resolved_credentials({"OPENAI_API_KEY": "synthetic"})
    )
    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials", get_credentials
    )
    token = mint_llm_token(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        model="gpt-5",
        provider="openai",
        usage=LLMUsageClaim(agent_preset_id=uuid.uuid4()),
    )
    auth = await user_api_key_auth(
        request=_make_request("/v1/chat/completions"), api_key=token
    )

    await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=auth,
        cache=cast(DualCache, object()),
        data={"model": "gpt-5"},
        call_type="completion",
    )

    assert get_credentials.await_args is not None
    assert get_credentials.await_args.kwargs["preset_id"] is None


@pytest.mark.anyio
async def test_pre_call_hook_filters_model_settings(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict[str, object] = {}

    async def mock_get_provider_credentials(
        **kwargs: object,
    ) -> ResolvedProviderCredentials:
        captured_kwargs.update(kwargs)
        return _resolved_credentials({"OPENAI_API_KEY": "test-openai-key"})

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )

    user_api_key_dict = UserAPIKeyAuth(
        api_key="llm-token",
        metadata={
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "organization_id": "00000000-0000-0000-0000-000000000002",
            "session_id": "00000000-0000-0000-0000-000000000003",
            "usage": {},
            "model": "gpt-5",
            "provider": "openai",
            "model_settings": {
                "temperature": 0.2,
                "seed": 7,
                "api_key": "should-not-pass",
                "metadata": {"unsafe": True},
            },
            "use_workspace_credentials": True,
        },
    )

    handler = TracecatCallbackHandler()
    result = await handler.async_pre_call_hook(
        user_api_key_dict=user_api_key_dict,
        cache=cast(DualCache, object()),
        data={},
        call_type="completion",
    )

    assert result["temperature"] == 0.2
    assert result["seed"] == 7
    # Only the hook's own usage route lands in metadata, never model_settings'.
    assert "unsafe" not in result["metadata"]
    assert result["api_key"] == "test-openai-key"
    assert captured_kwargs["use_workspace_credentials"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"proxy_server_request": {"headers": {"x-request-id": "trace-123"}}},
            "trace-123",
        ),
        (
            {"proxy_server_request": {"headers": {"x-request-id": "t" * 129}}},
            "t" * 128,
        ),
        ({"proxy_server_request": {"headers": {}}}, None),
        ({}, None),
    ],
)
async def test_pre_call_hook_logs_proxy_trace_request_id(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    data: dict[str, Any],
    expected: str | None,
) -> None:
    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials({"OPENAI_API_KEY": "test-openai-key"})

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )
    log = Mock()
    monkeypatch.setattr("tracecat.agent.gateway.logger", log)

    await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(
            api_key="llm-token",
            metadata={
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "organization_id": "00000000-0000-0000-0000-000000000002",
                "session_id": "00000000-0000-0000-0000-000000000003",
                "usage": {},
                "model": "gpt-5",
                "provider": "openai",
                "use_workspace_credentials": True,
            },
        ),
        cache=cast(DualCache, object()),
        data=data,
        call_type="completion",
    )

    injected = next(
        call
        for call in log.info.call_args_list
        if call.args == ("Injected credentials for LiteLLM call",)
    )
    assert injected.kwargs["trace_request_id"] == expected


@pytest.mark.anyio
async def test_pre_call_hook_uses_request_model_route_claim(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential_requests: list[dict[str, Any]] = []

    async def mock_get_provider_credentials(
        **kwargs: Any,
    ) -> ResolvedProviderCredentials:
        credential_requests.append(kwargs)
        return _resolved_credentials({"OPENAI_API_KEY": "test-openai-key"})

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )

    user_api_key_dict = UserAPIKeyAuth(
        api_key="llm-token",
        metadata={
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "organization_id": "00000000-0000-0000-0000-000000000002",
            "session_id": "00000000-0000-0000-0000-000000000003",
            "usage": {},
            "model": "gpt-5",
            "provider": "openai",
            "model_settings": {"temperature": 0.8},
            "use_workspace_credentials": True,
            "routes": {
                "openai/gpt-5-mini": {
                    "model": "gpt-5-mini",
                    "provider": "openai",
                    "base_url": None,
                    "model_settings": {"temperature": 0.2},
                    "use_workspace_credentials": False,
                }
            },
        },
    )

    handler = TracecatCallbackHandler()
    result = await handler.async_pre_call_hook(
        user_api_key_dict=user_api_key_dict,
        cache=cast(DualCache, object()),
        data={"model": "openai/gpt-5-mini"},
        call_type="completion",
    )

    assert result["model"] == "openai/gpt-5-mini"
    assert result["temperature"] == 0.2
    assert result["api_key"] == "test-openai-key"
    assert credential_requests[0]["use_workspace_credentials"] is False


@pytest.mark.anyio
async def test_unresolvable_provider_key_returns_provider_auth_failed(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = AgentProviderCredentialsNotFoundError("The openai key cannot be read.")
    _patch_catalog_credentials_error(monkeypatch, provider_credentials, error)

    with pytest.raises(ProxyException) as exc_info:
        await get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="openai",
            preset_id=uuid.uuid4(),
        )

    assert exc_info.value.code == "401"
    assert exc_info.value.to_dict()["type"] == "tracecat_llm_provider_auth_failed"
    assert exc_info.value.message == str(error)


@pytest.mark.anyio
@pytest.mark.parametrize("catalog_id", [uuid.uuid4(), None])
async def test_gateway_resolves_the_token_preset_and_catalog_row(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    catalog_id: uuid.UUID | None,
) -> None:
    values = {"OPENAI_API_KEY": "synthetic"}
    resolve = provider_credentials
    resolve.return_value = values

    session = object()

    @asynccontextmanager
    async def _session() -> AsyncIterator[object]:
        yield session

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_async_session_context_manager", _session
    )
    preset_id = uuid.uuid4()
    fetching = get_provider_credentials(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        provider="openai",
        catalog_id=catalog_id,
        preset_id=preset_id,
    )

    assert (await fetching).values == values
    assert resolve.await_args is not None
    assert resolve.await_args.kwargs["preset_id"] == preset_id
    assert resolve.await_args.kwargs["catalog_id"] == catalog_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model",
    ["synthetic-model", "openai/synthetic-model", "litellm_proxy/synthetic-model"],
)
async def test_pre_call_hook_routes_custom_provider_models_through_hosted_vllm(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
) -> None:
    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials(
            {
                "CUSTOM_MODEL_PROVIDER_API_KEY": "synthetic-key",
                "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://provider.example.invalid/v1",
            }
        )

    async def mock_load_facts(**_: object) -> list[CatalogModelFacts]:
        return [CatalogModelFacts()]

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )
    monkeypatch.setattr(
        "tracecat.agent.gateway.load_selected_model_facts",
        mock_load_facts,
    )

    result = await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(
            api_key="llm-token",
            metadata={
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "organization_id": "00000000-0000-0000-0000-000000000002",
                "session_id": "00000000-0000-0000-0000-000000000003",
                "usage": {},
                "model": model,
                "provider": "custom-model-provider",
                "use_workspace_credentials": True,
            },
        ),
        cache=cast(DualCache, object()),
        data={"model": model},
        call_type="anthropic_messages",
    )

    # Vendor-prefixed custom IDs must not match that vendor's route; the
    # hosted_vllm adapter strips only its own prefix and forwards the rest.
    assert result["model"] == f"hosted_vllm/{model}"
    assert result["custom_llm_provider"] == "hosted_vllm"


@pytest.mark.anyio
async def test_pre_call_hook_does_not_inject_reasoning_effort_without_model_setting(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials({"OPENAI_API_KEY": "test-openai-key"})

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )

    user_api_key_dict = UserAPIKeyAuth(
        api_key="llm-token",
        metadata={
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "organization_id": "00000000-0000-0000-0000-000000000002",
            "session_id": "00000000-0000-0000-0000-000000000003",
            "usage": {},
            "model": "gpt-5",
            "provider": "openai",
            "model_settings": {},
            "use_workspace_credentials": True,
        },
    )

    handler = TracecatCallbackHandler()
    result = await handler.async_pre_call_hook(
        user_api_key_dict=user_api_key_dict,
        cache=cast(DualCache, object()),
        data={},
        call_type="completion",
    )

    assert "reasoning_effort" not in result


async def _pre_call_reasoning(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider: str,
    model: str,
    data: dict[str, Any],
    call_type: CallTypesLiteral = "anthropic_messages",
    model_settings: dict[str, Any] | None = None,
    facts: CatalogModelFacts | None = None,
) -> dict[str, Any]:
    async def credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials(
            {
                "OPENAI_API_KEY": "test-key",
                "GEMINI_API_KEY": "test-key",
                "MISTRAL_API_KEY": "test-key",
                "AWS_ACCESS_KEY_ID": "test-key",
                "AWS_SECRET_ACCESS_KEY": "test-secret",
                "AWS_MODEL_ID": model,
            }
        )

    async def load_facts(**_: object) -> list[CatalogModelFacts]:
        return [facts or CatalogModelFacts()]

    monkeypatch.setattr("tracecat.agent.gateway.get_provider_credentials", credentials)
    monkeypatch.setattr("tracecat.agent.gateway.load_selected_model_facts", load_facts)
    return await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=UserAPIKeyAuth(
            api_key="llm-token",
            metadata={
                "workspace_id": "00000000-0000-0000-0000-000000000001",
                "organization_id": "00000000-0000-0000-0000-000000000002",
                "session_id": "00000000-0000-0000-0000-000000000003",
                "usage": {},
                "model": model,
                "provider": provider,
                "model_settings": model_settings or {},
                "use_workspace_credentials": True,
            },
        ),
        cache=cast(DualCache, object()),
        data=data,
        call_type=call_type,
    )


_CLAUDE_LEVELS = CatalogModelFacts(
    reasoning_levels=(
        ReasoningLevel.OFF,
        ReasoningLevel.LOW,
        ReasoningLevel.MEDIUM,
        ReasoningLevel.HIGH,
    )
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "model", "call_type", "facts", "expected"),
    [
        ("gemini", "gemini-2.5-flash", "anthropic_messages", None, {"reasoning_effort": "low"}),
        ("bedrock", "us.anthropic.claude-sonnet-4-6", "anthropic_messages", _CLAUDE_LEVELS, {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}),
        # Chat completions keep the fields as sent.
        ("gemini", "gemini-2.5-flash", "completion", None, {"thinking": {"type": "adaptive"}}),
    ],
)  # fmt: skip
async def test_pre_call_hook_sends_thinking_level_as_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    call_type: CallTypesLiteral,
    facts: CatalogModelFacts | None,
    expected: dict[str, object],
) -> None:
    result = await _pre_call_reasoning(
        monkeypatch,
        provider=provider,
        model=model,
        call_type=call_type,
        facts=facts,
        data={
            "model": model,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low", "format": {"type": "text"}},
        },
    )

    reasoning = {
        key: result[key]
        for key in ("reasoning_effort", "thinking", "output_config")
        if key in result
    }
    assert reasoning == expected


@pytest.mark.anyio
async def test_pre_call_hook_preset_reasoning_wins_over_workflow_model_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _pre_call_reasoning(
        monkeypatch,
        provider="openai",
        model="gpt-5.4",
        # Workflow model_settings tries to override the preset's resolved 'off'.
        model_settings={"reasoning_effort": "high", "temperature": 0.2},
        data={
            "model": "gpt-5.4",
            "reasoning_effort": "off",
            "thinking": {"type": "disabled"},
        },
    )
    assert result["reasoning_effort"] == "none"
    assert result["temperature"] == 0.2


@pytest.mark.parametrize(
    ("provider", "data", "expected"),
    [
        pytest.param("mistral", {"model": "mistral/mistral-medium-2508", "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}},
                     {"model": "mistral/mistral-medium-2508", "reasoning_effort": "high", "allowed_openai_params": ["reasoning_effort"]}, id="mistral-allows-reasoning-effort"),
        pytest.param("anthropic", {"model": "anthropic/claude-opus-4-5", "thinking": {"type": "adaptive"}, "output_config": {"effort": "off"}, "max_tokens": 32000},
                     {"model": "anthropic/claude-opus-4-5", "thinking": {"type": "disabled"}, "max_tokens": 32000}, id="malformed-adaptive-off-disables-thinking"),
        pytest.param("gemini", {"model": "gemini/synthetic", "output_config": {"effort": "low"}}, {"model": "gemini/synthetic"}, id="effort-without-thinking-dropped"),
        pytest.param("bedrock", {"model": "bedrock/amazon.nova-2-lite-v1:0", "thinking": {"type": "enabled", "budget_tokens": 1024}},
                     {"model": "bedrock/amazon.nova-2-lite-v1:0"}, id="non-claude-bedrock-thinking-dropped"),
        # Bedrock Claude without catalog levels cannot be known to think.
        pytest.param("bedrock", {"model": "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0", "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}},
                     {"model": "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}, id="bedrock-claude-unknown-levels"),
        pytest.param("anthropic", {"model": "claude-haiku-4-5", "thinking": {"type": "enabled", "budget_tokens": 4096}, "output_config": {"effort": "high"}, "max_tokens": 2048},
                     {"model": "claude-haiku-4-5", "thinking": {"type": "enabled", "budget_tokens": 2047}, "max_tokens": 2048}, id="budget-lowered-to-max-tokens"),
        pytest.param("anthropic", {"model": "claude-haiku-4-5", "thinking": {"type": "enabled", "budget_tokens": 4096}, "output_config": {"effort": "high"}, "max_tokens": 1024},
                     {"model": "claude-haiku-4-5", "thinking": {"type": "disabled"}, "max_tokens": 1024}, id="no-budget-fits"),
    ],
)  # fmt: skip
def test_send_reasoning_level_as_provider_parameter(
    provider: str, data: dict[str, Any], expected: dict[str, Any]
) -> None:
    send_reasoning_level_as_provider_parameter(data, provider)

    assert data == expected


def test_azure_custom_deployment_allows_reasoning_effort() -> None:
    data: dict[str, Any] = {
        "model": "azure/my-custom-deployment",
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }
    send_reasoning_level_as_provider_parameter(
        data, "azure_openai", target_model="gpt-5.4"
    )
    assert data == {
        "model": "azure/my-custom-deployment",
        "reasoning_effort": "high",
        "allowed_openai_params": ["reasoning_effort"],
    }


@pytest.mark.anyio
async def test_pre_call_hook_strips_client_allowed_openai_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _pre_call_reasoning(
        monkeypatch,
        provider="mistral",
        model="mistral-medium-2508",
        data={
            "model": "mistral/mistral-medium-2508",
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
            "allowed_openai_params": ["smuggled_param"],
        },
    )
    assert result["reasoning_effort"] == "high"
    assert result["allowed_openai_params"] == ["reasoning_effort"]


_APP_PROFILE_ARN = (
    "arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/abc"
)


@pytest.mark.parametrize(
    ("model_id", "metadata", "expected_thinking", "expected_output_config"),
    [
        (
            "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0",
            {},
            {"type": "enabled", "budget_tokens": 4096},
            None,
        ),
        (
            _APP_PROFILE_ARN,
            {
                "inference_profile_id": _APP_PROFILE_ARN,
                "foundation_model_id": "anthropic.claude-sonnet-4-6",
            },
            {"type": "adaptive"},
            {"effort": "high"},
        ),
    ],
)
def test_bedrock_claude_with_matched_catalog_facts_keeps_thinking(
    model_id: str,
    metadata: dict[str, Any],
    expected_thinking: dict[str, Any],
    expected_output_config: dict[str, str] | None,
) -> None:
    # A profile ARN names no model; the foundation model ID carries it.
    model_name = "" if metadata else model_id
    assignment = compute_stored_auto_match("bedrock", model_name, metadata)
    facts = resolve_catalog_row_facts(
        metadata,
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        model_provider="bedrock",
        matched_model_id=assignment.matched_model_id,
        match_source=assignment.match_source,
    )
    data: dict[str, Any] = {
        "model": f"bedrock/{model_id}",
        "thinking": {"type": "adaptive"},
        "reasoning_effort": "high",
        "max_tokens": 32000,
    }
    send_reasoning_level_as_provider_parameter(data, "bedrock", model_facts=facts)

    assert data["thinking"] == expected_thinking
    assert data.get("output_config") == expected_output_config


@pytest.mark.parametrize(
    ("capabilities", "think"),
    [(["completion"], None), (["completion", "thinking"], True)],
)
def test_ollama_think_follows_reported_capabilities(
    capabilities: list[str], think: bool | None
) -> None:
    facts = decode_ollama_facts(
        {"capabilities": capabilities, "model_info": {"llama.context_length": 32_768}}
    )
    data: dict[str, Any] = {"model": "ollama/synthetic:8b", "reasoning_effort": "high"}
    send_reasoning_level_as_provider_parameter(data, "ollama", model_facts=facts)

    assert data.get("think") is think
    assert "reasoning_effort" not in data


@pytest.mark.anyio
async def test_get_gateway_model_facts_loads_without_catalog_id_and_raises_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken_catalog_id = uuid.uuid4()
    platform_facts = CatalogModelFacts(reasoning_levels=(ReasoningLevel.OFF,))

    async def fake_load(
        *, organization_id: uuid.UUID, selections: list[Any]
    ) -> list[CatalogModelFacts]:
        [selection] = selections
        if selection.catalog_id == broken_catalog_id:
            raise RuntimeError("database connection lost")
        assert selection.model_name == "gpt-4o"
        return [platform_facts]

    monkeypatch.setattr("tracecat.agent.gateway.load_selected_model_facts", fake_load)

    loaded = await _get_gateway_model_facts(
        organization_id=uuid.uuid4(),
        catalog_id=None,
        provider="openai",
        model="openai/gpt-4o",
    )
    assert loaded == platform_facts
    with pytest.raises(RuntimeError, match="database connection lost"):
        await _get_gateway_model_facts(
            organization_id=uuid.uuid4(),
            catalog_id=broken_catalog_id,
            provider="bedrock",
            model="us.anthropic.claude-sonnet-4-6",
        )


@pytest.mark.anyio
async def test_pre_call_hook_strips_anthropic_beta_payload_fields_for_non_anthropic_provider(
    provider_credentials: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials({"OPENAI_API_KEY": "test-openai-key"})

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )

    user_api_key_dict = UserAPIKeyAuth(
        api_key="llm-token",
        metadata={
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "organization_id": "00000000-0000-0000-0000-000000000002",
            "session_id": "00000000-0000-0000-0000-000000000003",
            "usage": {},
            "model": "gpt-5",
            "provider": "openai",
            "model_settings": {},
            "use_workspace_credentials": True,
        },
    )

    handler = TracecatCallbackHandler()
    result = await handler.async_pre_call_hook(
        user_api_key_dict=user_api_key_dict,
        cache=cast(DualCache, object()),
        data={
            "anthropic_beta": ["clear_thinking_20251015"],
            "context_management": {"clear_function_results": True},
            "output_config": {"task_budget": 2048},
            "output_format": {"type": "json_schema"},
        },
        call_type="completion",
    )

    assert "anthropic_beta" not in result
    assert "context_management" not in result
    assert "output_config" not in result
    assert "output_format" not in result


def _as_proxy_failure_hook(
    callback: TracecatCallbackHandler,
) -> Callable[..., Awaitable[HTTPException | None]]:
    """Mirror ProxyLogging, which passes callbacks only their four hook args."""

    async def hook(
        request_data: dict[str, Any],
        original_exception: Exception,
        user_api_key_dict: UserAPIKeyAuth,
        traceback_str: str | None = None,
        **_: object,
    ) -> HTTPException | None:
        return await callback.async_post_call_failure_hook(
            request_data=request_data,
            original_exception=original_exception,
            user_api_key_dict=user_api_key_dict,
            traceback_str=traceback_str,
        )

    return hook


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_provider_auth_signal_survives_litellm_serialization(
    status_code: int,
) -> None:
    response = httpx.Response(
        status_code,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/messages"),
    )
    error_class = AuthenticationError if status_code == 401 else PermissionDeniedError
    original = error_class(
        message="synthetic-sensitive-detail",
        llm_provider="synthetic-provider",
        model="synthetic-model",
        response=response,
    )
    callback = TracecatCallbackHandler()
    proxy_logging = AsyncMock(spec=ProxyLogging)
    proxy_logging.post_call_failure_hook.side_effect = _as_proxy_failure_hook(callback)
    proxy_logging.post_call_response_headers_hook.return_value = {}
    processor = ProxyBaseLLMRequestProcessing(data={})

    with pytest.raises(ProxyException) as exc_info:
        await processor._handle_llm_api_exception(
            original, UserAPIKeyAuth(), proxy_logging
        )

    assert exc_info.value.code == str(status_code)
    wire_error = exc_info.value.to_dict()
    assert wire_error["type"] == "tracecat_llm_provider_auth_failed"
    assert "synthetic-sensitive-detail" not in json.dumps(wire_error)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("llm_provider", "message", "expected_type"),
    [
        (
            "bedrock",
            "BedrockException - not authorized to perform the required AWS "
            "Marketplace actions (aws-marketplace:ViewSubscriptions, "
            "aws-marketplace:Subscribe) synthetic-sensitive-detail",
            "tracecat_llm_provider_subscription_required",
        ),
        (
            "bedrock",
            "BedrockException - AccessDenied synthetic-sensitive-detail",
            "tracecat_llm_provider_auth_failed",
        ),
        (
            "openai",
            "aws-marketplace:Subscribe synthetic-sensitive-detail",
            "tracecat_llm_provider_auth_failed",
        ),
    ],
)
async def test_bedrock_marketplace_denial_survives_litellm_serialization(
    llm_provider: str,
    message: str,
    expected_type: str,
) -> None:
    response = httpx.Response(
        403,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/messages"),
    )
    original = PermissionDeniedError(
        message=message,
        llm_provider=llm_provider,
        model="synthetic-model",
        response=response,
    )
    callback = TracecatCallbackHandler()
    proxy_logging = AsyncMock(spec=ProxyLogging)
    proxy_logging.post_call_failure_hook.side_effect = _as_proxy_failure_hook(callback)
    proxy_logging.post_call_response_headers_hook.return_value = {}
    processor = ProxyBaseLLMRequestProcessing(data={})

    with pytest.raises(ProxyException) as exc_info:
        await processor._handle_llm_api_exception(
            original, UserAPIKeyAuth(), proxy_logging
        )

    assert exc_info.value.code == "403"
    wire_error = exc_info.value.to_dict()
    assert wire_error["type"] == expected_type
    assert "synthetic-sensitive-detail" not in json.dumps(wire_error)


@pytest.mark.anyio
async def test_failure_hook_preserves_budget_exception_for_litellm_auth_handler() -> (
    None
):
    result = await TracecatCallbackHandler().async_post_call_failure_hook(
        request_data={},
        original_exception=BudgetExceededError(current_cost=2, max_budget=1),
        user_api_key_dict=UserAPIKeyAuth(),
    )
    assert result is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model", ["openai/synthetic-model", "hosted_vllm/synthetic-model"]
)
@pytest.mark.parametrize(
    ("code", "error_type", "quota_exceeded"),
    [
        ("insufficient_quota", "requests", True),
        (None, "insufficient_quota", True),
        ("rate_limit_exceeded", "requests", False),
    ],
)
async def test_provider_quota_survives_litellm_request_and_serialization(
    model: str,
    code: str | None,
    error_type: str,
    quota_exceeded: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            request=request,
            json={
                "error": {
                    # Text alone must never select quota classification.
                    "message": "synthetic-sensitive-detail insufficient_quota",
                    "type": error_type,
                    "code": code,
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            AsyncHTTPHandler, "create_client", Mock(return_value=http_client)
        )
        client = (
            AsyncOpenAI(api_key="synthetic-key", http_client=http_client, max_retries=0)
            if model.startswith("openai/")
            else AsyncHTTPHandler()
        )
        with pytest.raises(RateLimitError) as provider_failure:
            await litellm.acompletion(
                model=model,
                messages=[{"role": "user", "content": "synthetic prompt"}],
                client=client,
                api_key="synthetic-key",
                api_base="https://provider.example.invalid/v1",
                num_retries=0,
            )

    # The SDK code is gone from the outer error by the time the callback runs.
    assert provider_failure.value.type == "throttling_error"
    assert provider_failure.value.code == "429"
    callback = TracecatCallbackHandler()
    proxy_logging = AsyncMock(spec=ProxyLogging)
    proxy_logging.post_call_failure_hook.side_effect = _as_proxy_failure_hook(callback)
    proxy_logging.post_call_response_headers_hook.return_value = {}
    processor = ProxyBaseLLMRequestProcessing(data={})
    with pytest.raises(ProxyException) as wire_failure:
        await processor._handle_llm_api_exception(
            provider_failure.value, UserAPIKeyAuth(), proxy_logging
        )

    wire_body = json.dumps({"error": wire_failure.value.to_dict()}).encode()
    classification = _http_error_classification(
        429, route_is_direct=False, body=wire_body
    )
    if quota_exceeded:
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_BUDGET_EXCEEDED
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.retry_disposition is RetryDisposition.NON_RETRYABLE
        assert b"synthetic-sensitive-detail" not in wire_body
    else:
        assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
        assert classification.owner is RuntimeErrorOwner.USER
        assert classification.retry_disposition is RetryDisposition.RETRYABLE
        assert b"synthetic-sensitive-detail" not in wire_body
        assert b"LLM provider rate limit exceeded; retry later" in wire_body


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b'{"error":{"message":"insufficient_quota"}}',
        pytest.param(
            b'{"error":{"code":"insufficient_quota"}}'.ljust(
                MAX_LLM_ERROR_BODY_BYTES + 1, b" "
            ),
            id="oversized-body",
        ),
    ],
)
async def test_throttling_callback_uses_safe_message_without_provider_response(
    body: bytes,
) -> None:
    response = httpx.Response(
        429,
        request=httpx.Request("POST", "https://provider.example.invalid/v1/messages"),
        content=body,
    )
    error = RateLimitError(
        message="synthetic-sensitive-detail",
        llm_provider="hosted_vllm",
        model="synthetic",
    )
    error.__cause__ = httpx.HTTPStatusError(
        "synthetic-sensitive-detail", request=response.request, response=response
    )
    result = await TracecatCallbackHandler().async_post_call_failure_hook(
        request_data={},
        original_exception=error,
        user_api_key_dict=UserAPIKeyAuth(),
    )
    assert result is not None
    assert result.status_code == 429
    assert result.detail == "LLM provider rate limit exceeded; retry later"
    assert error.type == "throttling_error"
    assert json.loads(error.message) == {
        "type": "error",
        "error": {
            "type": "throttling_error",
            "message": "LLM provider rate limit exceeded; retry later",
        },
    }
    wire_body = json.dumps(
        {
            "error": {
                "type": error.type,
                "code": str(result.status_code),
                "message": error.message,
            }
        }
    ).encode()
    classification = _http_error_classification(
        result.status_code, route_is_direct=False, body=wire_body
    )
    assert classification.kind is RuntimeErrorKind.AGENT_LLM_RATE_LIMITED
    assert classification.owner is RuntimeErrorOwner.USER
    assert classification.retry_disposition is RetryDisposition.RETRYABLE
    assert b"synthetic-sensitive-detail" not in wire_body


def _federation_hook_auth(
    base_url: str | None, provider: str = "openai"
) -> UserAPIKeyAuth:
    return UserAPIKeyAuth(
        api_key="llm-token",
        metadata={
            "workspace_id": "00000000-0000-0000-0000-000000000001",
            "organization_id": "00000000-0000-0000-0000-000000000002",
            "session_id": "00000000-0000-0000-0000-000000000003",
            "usage": {},
            "model": "gpt-5",
            "provider": provider,
            "base_url": base_url,
            "use_workspace_credentials": False,
        },
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("base_url", "allowed"),
    [
        ("https://attacker.example.invalid/v1", False),
        ("https://api.openai.com/v1", True),
    ],
)
async def test_pre_call_hook_pins_federated_tokens_to_official_host(
    monkeypatch: pytest.MonkeyPatch, base_url: str, allowed: bool
) -> None:
    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials(
            {
                "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
                "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
                "OPENAI_API_KEY": "exchanged",
            },
            # Only the workspace secret lets the agent's base_url reach pinning.
            ProviderCredentialSource.WORKSPACE_SECRET,
        )

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )
    call = TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=_federation_hook_auth(base_url),
        cache=cast(DualCache, object()),
        data={"model": "gpt-5"},
        call_type="completion",
    )

    if allowed:
        assert (await call)["api_base"] == base_url
        return
    with pytest.raises(ProxyException) as exc_info:
        await call
    assert exc_info.value.type == "config_error"


@pytest.mark.anyio
async def test_pre_call_hook_drops_client_params_that_change_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Budget holds read top-level limits, so extra_body cannot raise them unseen."""

    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials({"OPENAI_API_KEY": "key"})

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )
    data = await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=_federation_hook_auth(None),
        cache=cast(DualCache, object()),
        data={
            "model": "gpt-5",
            "max_tokens": 10,
            "extra_body": {"n": 8},
            "additional_drop_params": ["max_tokens"],
            "drop_params": True,
            "background": True,
        },
        call_type="completion",
    )

    assert isinstance(data, dict)
    assert not {"extra_body", "additional_drop_params", "drop_params"} & data.keys()
    assert data["max_tokens"] == 10
    assert data["background"] is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("stored_base_url", "allowed"),
    [
        ("https://gateway.example.invalid/api/v1", False),
        ("https://openrouter.ai/api/v1", True),
    ],
)
async def test_pre_call_hook_pins_federated_openrouter_tokens_to_official_host(
    monkeypatch: pytest.MonkeyPatch, stored_base_url: str, allowed: bool
) -> None:
    async def mock_get_provider_credentials(**_: object) -> ResolvedProviderCredentials:
        return _resolved_credentials(
            {
                "OPENROUTER_FEDERATION_POLICY_ID": "4b2f7d1e-8c3a-4e5f-9a6b-1c2d3e4f5a6b",
                "OPENROUTER_BASE_URL": stored_base_url,
                "OPENROUTER_API_KEY": "exchanged",
            },
            provider="openrouter",
        )

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )
    call = TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=_federation_hook_auth(None, provider="openrouter"),
        cache=cast(DualCache, object()),
        data={"model": "anthropic/claude-sonnet-4.5"},
        call_type="completion",
    )

    if allowed:
        data = await call
        assert data["api_base"] == stored_base_url
        assert data["api_key"] == "exchanged"
        return
    with pytest.raises(ProxyException) as exc_info:
        await call
    assert exc_info.value.type == "config_error"


_OPENAI_FEDERATED = {
    "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
    "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
}


def _patch_federated_exchange(
    monkeypatch: pytest.MonkeyPatch,
    fetch: Callable[..., Awaitable[FederatedCredentialsResponse]],
) -> None:
    @asynccontextmanager
    async def _session() -> AsyncIterator[object]:
        yield object()

    async def _resolve(session: object, **_: object) -> ResolvedProviderCredentials:
        del session
        return ResolvedProviderCredentials(
            source=ProviderCredentialSource.ORG_DEFAULT,
            provider="openai",
            values=dict(_OPENAI_FEDERATED),
        )

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_async_session_context_manager", _session
    )
    monkeypatch.setattr(
        "tracecat.agent.provider_key.resolution.resolve_provider_credentials", _resolve
    )
    monkeypatch.setattr("tracecat.agent.gateway.fetch_federated_credentials", fetch)


def _patch_federated_exchange_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def fetch(**_: object) -> FederatedCredentialsResponse:
        raise error

    _patch_federated_exchange(monkeypatch, fetch)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("retryable", "error_type", "code", "disposition"),
    [
        (
            True,
            "tracecat_llm_provider_unavailable",
            "503",
            RetryDisposition.RETRYABLE,
        ),
        (
            False,
            "tracecat_llm_provider_auth_failed",
            "401",
            RetryDisposition.NON_RETRYABLE,
        ),
    ],
)
async def test_token_exchange_failures_map_by_retryability(
    monkeypatch: pytest.MonkeyPatch,
    retryable: bool,
    error_type: str,
    code: str,
    disposition: RetryDisposition,
) -> None:
    _patch_federated_exchange_error(
        monkeypatch,
        ProviderTokenExchangeError("OpenAI", "boom", retryable=retryable),
    )

    with pytest.raises(ProxyException) as exc_info:
        await get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="openai",
            catalog_id=uuid.uuid4(),
        )

    assert (exc_info.value.type, exc_info.value.code) == (error_type, code)
    classification = _http_error_classification(
        int(exc_info.value.code),
        route_is_direct=False,
        body=json.dumps({"error": exc_info.value.to_dict()}).encode(),
    )
    assert classification.retry_disposition is disposition


@pytest.mark.anyio
async def test_federated_catalog_credentials_are_exchanged_by_the_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_id = uuid.uuid4()
    calls: list[dict[str, Any]] = []

    async def fetch(**kwargs: Any) -> FederatedCredentialsResponse:
        calls.append(kwargs)
        return FederatedCredentialsResponse(
            credentials={"OPENAI_API_KEY": "exchanged"}, expires_in=600
        )

    _patch_federated_exchange(monkeypatch, fetch)

    creds = await get_provider_credentials(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        provider="openai",
        catalog_id=catalog_id,
    )

    assert creds.values == {**_OPENAI_FEDERATED, "OPENAI_API_KEY": "exchanged"}
    [call] = calls
    assert (call["provider"], call["catalog_id"]) == ("openai", catalog_id)
    assert call["role"].service_id == "tracecat-llm-gateway"


@pytest.mark.anyio
async def test_bound_workload_identity_key_is_exchanged_with_its_preset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preset_id = uuid.uuid4()
    calls: list[dict[str, Any]] = []

    async def fetch(**kwargs: Any) -> FederatedCredentialsResponse:
        calls.append(kwargs)
        return FederatedCredentialsResponse(
            credentials={"OPENAI_API_KEY": "exchanged"}, expires_in=600
        )

    _patch_federated_exchange(monkeypatch, fetch)

    creds = await get_provider_credentials(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        provider="openai",
        preset_id=preset_id,
    )

    assert creds.values["OPENAI_API_KEY"] == "exchanged"
    [call] = calls
    assert (call["catalog_id"], call["preset_id"]) == (None, preset_id)


@pytest.mark.anyio
async def test_federated_credential_route_failure_is_platform_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_federated_exchange_error(
        monkeypatch, FederatedCredentialRouteError("Tracecat API unreachable")
    )

    with pytest.raises(ProxyException) as exc_info:
        await get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="openai",
            catalog_id=uuid.uuid4(),
        )

    assert exc_info.value.type == "tracecat_llm_deployment_unavailable"
    classification = _http_error_classification(
        int(exc_info.value.code),
        route_is_direct=False,
        body=json.dumps({"error": exc_info.value.to_dict()}).encode(),
    )
    assert classification.owner is RuntimeErrorOwner.PLATFORM


async def _run_concurrent_misses(
    monkeypatch: pytest.MonkeyPatch,
    fetch: Callable[..., Awaitable[FederatedCredentialsResponse]],
    *,
    started: asyncio.Event,
    release: asyncio.Event,
    return_exceptions: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, list[Any]]:
    workspace_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    catalog_id = uuid.uuid4()
    _patch_federated_exchange(monkeypatch, fetch)
    task_one = asyncio.create_task(
        get_provider_credentials(
            workspace_id=workspace_id,
            organization_id=organization_id,
            provider="openai",
            catalog_id=catalog_id,
        )
    )
    await started.wait()
    task_two = asyncio.create_task(
        get_provider_credentials(
            workspace_id=workspace_id,
            organization_id=organization_id,
            provider="openai",
            catalog_id=catalog_id,
        )
    )
    await asyncio.sleep(0)
    release.set()
    results = list(
        await asyncio.gather(task_one, task_two, return_exceptions=return_exceptions)
    )
    return workspace_id, organization_id, catalog_id, results


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("token_value", "expires_in"),
    [("exchanged-once", 600), ("ephemeral", 0)],
)
async def test_concurrent_federated_cache_miss_coalesces_exchange(
    monkeypatch: pytest.MonkeyPatch,
    token_value: str,
    expires_in: int,
) -> None:
    """Concurrent callers on a cold cache share one exchange (cached or ephemeral)."""
    exchange_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def _fetch(**_: object) -> FederatedCredentialsResponse:
        nonlocal exchange_calls
        exchange_calls += 1
        started.set()
        await release.wait()
        return FederatedCredentialsResponse(
            credentials={"OPENAI_API_KEY": token_value}, expires_in=expires_in
        )

    _, _, _, results = await _run_concurrent_misses(
        monkeypatch, _fetch, started=started, release=release
    )
    assert {r.source for r in results} == {ProviderCredentialSource.ORG_DEFAULT}
    assert [r.values for r in results] == [
        {**_OPENAI_FEDERATED, "OPENAI_API_KEY": token_value}
    ] * 2
    assert exchange_calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("expires_in", "configured_ttl", "expected_cached_ttl"),
    [
        (60, 60, 50),
        (60, 300, 50),
        (3600, 60, 60),
        (8, 60, None),
        (0, 60, None),
    ],
)
async def test_federated_cache_ttl_is_bounded_by_token_expires_in(
    monkeypatch: pytest.MonkeyPatch,
    expires_in: int,
    configured_ttl: int,
    expected_cached_ttl: int | None,
) -> None:
    """Federated credentials never outlive the provider token minus a safety margin."""
    recorded_ttls: list[float | None] = []

    class _RecordingCache:
        async def get(self, *, key: str) -> None:
            del key
            return None

        async def set(
            self, *, key: str, value: object, ttl: float | None = None
        ) -> None:
            del key, value
            recorded_ttls.append(ttl)

    async def _fetch(**_: object) -> FederatedCredentialsResponse:
        return FederatedCredentialsResponse(
            credentials={"OPENAI_API_KEY": "exchanged"}, expires_in=expires_in
        )

    _patch_federated_exchange(monkeypatch, _fetch)
    monkeypatch.setattr("tracecat.agent.gateway._credential_cache", _RecordingCache())
    monkeypatch.setattr(
        "tracecat.agent.gateway.app_config.TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS",
        configured_ttl,
    )

    creds = await get_provider_credentials(
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        provider="openai",
        catalog_id=uuid.uuid4(),
    )

    assert creds.values == {**_OPENAI_FEDERATED, "OPENAI_API_KEY": "exchanged"}
    if expected_cached_ttl is None:
        assert recorded_ttls == []
    else:
        assert len(recorded_ttls) == 1
        assert recorded_ttls[0] is not None
        assert 0 < recorded_ttls[0] <= expected_cached_ttl


@pytest.mark.anyio
async def test_concurrent_cold_cache_failure_shares_one_exchange_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent callers share a failing exchange and a later call retries fresh."""
    exchange_calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def _fetch(**_: object) -> FederatedCredentialsResponse:
        nonlocal exchange_calls
        exchange_calls += 1
        if exchange_calls == 1:
            started.set()
            await release.wait()
            raise ProviderTokenExchangeError(
                "OpenAI", "upstream timeout", retryable=True
            )
        return FederatedCredentialsResponse(
            credentials={"OPENAI_API_KEY": "recovered"}, expires_in=600
        )

    workspace_id, organization_id, catalog_id, results = await _run_concurrent_misses(
        monkeypatch, _fetch, started=started, release=release, return_exceptions=True
    )
    assert all(isinstance(r, ProxyException) and r.code == "503" for r in results)
    assert exchange_calls == 1

    # Failure must not be remembered once the in-flight task finishes.
    recovered = await get_provider_credentials(
        workspace_id=workspace_id,
        organization_id=organization_id,
        provider="openai",
        catalog_id=catalog_id,
    )
    assert recovered.values == {**_OPENAI_FEDERATED, "OPENAI_API_KEY": "recovered"}
    assert exchange_calls == 2


def test_credential_cache_key_separates_presets_and_catalog_rows() -> None:
    workspace_id, organization_id = uuid.uuid4(), uuid.uuid4()
    catalog_id, preset_id = uuid.uuid4(), uuid.uuid4()

    keys = {
        _credential_cache_key(workspace_id, organization_id, "openai", catalog, preset)
        for catalog in (catalog_id, uuid.uuid4(), None)
        for preset in (preset_id, uuid.uuid4(), None)
    }

    assert len(keys) == 9


_WORKSPACE_ID = "00000000-0000-0000-0000-000000000001"
_ORGANIZATION_ID = "00000000-0000-0000-0000-000000000002"
_CATALOG_ID = "00000000-0000-0000-0000-0000000000c1"
_CONFIGURED_BASE_URL = "https://configured.example.invalid/v1"


def _patch_hook_credentials(
    monkeypatch: pytest.MonkeyPatch,
    creds: dict[str, str],
    source: ProviderCredentialSource = ProviderCredentialSource.ORG_DEFAULT,
) -> None:
    async def mock_get_provider_credentials(
        *, provider: str, **_: object
    ) -> ResolvedProviderCredentials:
        return _resolved_credentials(dict(creds), source, provider)

    monkeypatch.setattr(
        "tracecat.agent.gateway.get_provider_credentials",
        mock_get_provider_credentials,
    )


def _hook_auth(**route: object) -> UserAPIKeyAuth:
    return UserAPIKeyAuth(
        api_key="llm-token",
        metadata={
            "workspace_id": _WORKSPACE_ID,
            "organization_id": _ORGANIZATION_ID,
            "session_id": "00000000-0000-0000-0000-000000000003",
            "usage": {},
            **route,
        },
    )


async def _run_hook(
    auth: UserAPIKeyAuth, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    return await TracecatCallbackHandler().async_pre_call_hook(
        user_api_key_dict=auth,
        cache=cast(DualCache, object()),
        data=data or {"model": "synthetic-model"},
        call_type="completion",
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "creds", "base_url"),
    [
        pytest.param(
            "openai",
            {"OPENAI_API_KEY": "org-key", "OPENAI_BASE_URL": _CONFIGURED_BASE_URL},
            "https://other.example.invalid/v1",
            id="openai",
        ),
        pytest.param(
            "openai",
            {"OPENAI_API_KEY": "org-key", "OPENAI_BASE_URL": _CONFIGURED_BASE_URL},
            "https://api.openai.com/v1",
            id="openai-default-when-configured",
        ),
        *(
            pytest.param(
                "openai", {"OPENAI_API_KEY": "org-key"}, url, id=f"openai-{label}"
            )
            for label, url in [
                ("other-host", "https://other.example.invalid/v1"),
                ("http", "http://api.openai.com/v1"),
                ("port", "https://api.openai.com:8443/v1"),
                ("path", "https://api.openai.com/v1/other"),
                ("regional-host", "https://eu.api.openai.com/v1"),
                ("lookalike-host", "https://api.openai.com.example.invalid/v1"),
            ]
        ),
        pytest.param(
            "anthropic",
            {
                "ANTHROPIC_API_KEY": "org-key",
                "ANTHROPIC_BASE_URL": _CONFIGURED_BASE_URL,
            },
            "https://other.example.invalid/v1",
            id="anthropic",
        ),
        pytest.param(
            "anthropic",
            {"ANTHROPIC_API_KEY": "org-key"},
            "https://other.example.invalid/v1",
            id="anthropic-no-configured-url",
        ),
    ],
)
@pytest.mark.parametrize(
    ("source", "catalog_id"),
    [
        pytest.param(ProviderCredentialSource.ORG_DEFAULT, _CATALOG_ID, id="org"),
        # Bound keys resolve without a catalog row.
        pytest.param(ProviderCredentialSource.PRESET_KEY, None, id="preset-key"),
        pytest.param(ProviderCredentialSource.WORKSPACE_KEY, None, id="workspace-key"),
    ],
)
async def test_non_secret_credentials_reject_a_different_agent_base_url(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    creds: dict[str, str],
    base_url: str,
    source: ProviderCredentialSource,
    catalog_id: str | None,
) -> None:
    _patch_hook_credentials(monkeypatch, creds, source)

    with pytest.raises(ProxyException) as exc_info:
        await _run_hook(
            _hook_auth(
                model="synthetic-model",
                provider=provider,
                catalog_id=catalog_id,
                base_url=base_url,
            )
        )

    assert exc_info.value.type == "config_error"
    assert exc_info.value.code == "400"
    assert exc_info.value.param == "base_url"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "creds", "base_url"),
    [
        pytest.param(
            "openai",
            {"OPENAI_API_KEY": "org-key"},
            "https://api.openai.com/v1",
            id="openai-v1",
        ),
        pytest.param(
            "openai",
            {"OPENAI_API_KEY": "org-key"},
            "https://api.openai.com/",
            id="openai-root",
        ),
        pytest.param(
            "anthropic",
            {"ANTHROPIC_API_KEY": "org-key"},
            "https://api.anthropic.com",
            id="anthropic-root",
        ),
        pytest.param(
            "anthropic",
            {"ANTHROPIC_API_KEY": "org-key"},
            "https://api.anthropic.com/v1/",
            id="anthropic-v1",
        ),
    ],
)
async def test_org_credentials_accept_the_provider_default_base_url(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    creds: dict[str, str],
    base_url: str,
) -> None:
    _patch_hook_credentials(monkeypatch, creds)

    result = await _run_hook(
        _hook_auth(
            model="synthetic-model",
            provider=provider,
            catalog_id=_CATALOG_ID,
            base_url=base_url,
        )
    )

    # The provider's default endpoint applies.
    assert "api_base" not in result
    assert result["api_key"] == "org-key"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "source",
    [ProviderCredentialSource.CUSTOM_PROVIDER, ProviderCredentialSource.WORKSPACE_KEY],
)
async def test_custom_provider_uses_its_configured_base_url(
    monkeypatch: pytest.MonkeyPatch, source: ProviderCredentialSource
) -> None:
    _patch_hook_credentials(
        monkeypatch,
        {
            "CUSTOM_MODEL_PROVIDER_API_KEY": "org-key",
            "CUSTOM_MODEL_PROVIDER_BASE_URL": _CONFIGURED_BASE_URL,
        },
        source=source,
    )

    result = await _run_hook(
        _hook_auth(
            model="synthetic-model",
            provider="custom-model-provider",
            catalog_id=_CATALOG_ID,
            # A run started before the source's base URL changed.
            base_url="https://previous.example.invalid/v1",
        )
    )

    assert result["api_base"] == _CONFIGURED_BASE_URL
    assert result["api_key"] == "org-key"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "creds"),
    [
        pytest.param(
            "openai",
            {"OPENAI_API_KEY": "org-key", "OPENAI_BASE_URL": _CONFIGURED_BASE_URL},
            id="openai",
        ),
        pytest.param(
            "anthropic",
            {
                "ANTHROPIC_API_KEY": "org-key",
                "ANTHROPIC_BASE_URL": _CONFIGURED_BASE_URL,
            },
            id="anthropic",
        ),
    ],
)
async def test_org_credentials_accept_the_configured_base_url(
    monkeypatch: pytest.MonkeyPatch, provider: str, creds: dict[str, str]
) -> None:
    _patch_hook_credentials(monkeypatch, creds)

    result = await _run_hook(
        _hook_auth(
            model="synthetic-model",
            provider=provider,
            catalog_id=_CATALOG_ID,
            # Saved agents may store the configured URL with a trailing slash.
            base_url=f"{_CONFIGURED_BASE_URL}/",
        )
    )

    assert result["api_base"] == _CONFIGURED_BASE_URL
    assert result["api_key"] == "org-key"


@pytest.mark.anyio
async def test_workspace_secret_keeps_the_agent_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_hook_credentials(
        monkeypatch,
        {
            "OPENAI_API_KEY": "workspace-key",
            "OPENAI_BASE_URL": _CONFIGURED_BASE_URL,
        },
        source=ProviderCredentialSource.WORKSPACE_SECRET,
    )

    result = await _run_hook(
        _hook_auth(
            model="synthetic-model",
            provider="openai",
            base_url="https://agent.example.invalid/v1",
        )
    )

    assert result["api_base"] == "https://agent.example.invalid/v1"
    assert result["api_key"] == "workspace-key"


@pytest.mark.anyio
async def test_subagent_route_with_org_credentials_rejects_a_different_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_hook_credentials(monkeypatch, {"OPENAI_API_KEY": "org-key"})

    with pytest.raises(ProxyException) as exc_info:
        await _run_hook(
            _hook_auth(
                model="synthetic-model",
                provider="openai",
                routes={
                    "subagent-model": {
                        "model": "synthetic-subagent-model",
                        "provider": "openai",
                        "catalog_id": _CATALOG_ID,
                        "base_url": "https://other.example.invalid/v1",
                    }
                },
            ),
            data={"model": "subagent-model"},
        )

    assert exc_info.value.type == "config_error"
    assert exc_info.value.param == "base_url"


@pytest.mark.anyio
@pytest.mark.parametrize("catalog_id", [_CATALOG_ID, None])
@pytest.mark.parametrize("body_key", ["api_base", "base_url"])
async def test_request_body_cannot_set_the_provider_base_url(
    monkeypatch: pytest.MonkeyPatch, catalog_id: str | None, body_key: str
) -> None:
    _patch_hook_credentials(monkeypatch, {"OPENAI_API_KEY": "provider-key"})

    result = await _run_hook(
        _hook_auth(model="synthetic-model", provider="openai", catalog_id=catalog_id),
        data={
            "model": "synthetic-model",
            body_key: "https://other.example.invalid/v1",
        },
    )

    assert "api_base" not in result
    assert "base_url" not in result
