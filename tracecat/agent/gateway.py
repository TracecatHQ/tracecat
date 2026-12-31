"""Custom authentication for the managed LiteLLM service."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, TypedDict, cast
from urllib.parse import parse_qsl, urlencode

import boto3
import httpx
import orjson
from aiocache import Cache
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from fastapi import HTTPException, Request
from litellm.caching.dual_cache import DualCache
from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BadGatewayError,
    ContextWindowExceededError,
    InternalServerError,
    MidStreamFallbackError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
)
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.core_helpers import (
    get_litellm_metadata_from_kwargs,
    get_metadata_variable_name_from_kwargs,
)
from litellm.litellm_core_utils.litellm_logging import Logging
from litellm.proxy._types import LitellmUserRoles, ProxyException, UserAPIKeyAuth
from litellm.types.router import RouterRateLimitError
from litellm.types.utils import CallTypesLiteral
from openai import RateLimitError as OpenAIRateLimitError

if TYPE_CHECKING:
    from types_boto3_sts.client import STSClient

from tracecat import config as app_config
from tracecat.agent.catalog.cloud_matching import is_cloud_catalog_provider
from tracecat.agent.catalog.model_lookup import load_selected_model_facts
from tracecat.agent.catalog.reasoning import keep_only_output_config_effort
from tracecat.agent.catalog.types import CatalogModelFacts, ModelSelection
from tracecat.agent.common.exceptions import (
    AgentBudgetExceededError,
    AgentBudgetUnavailableError,
)
from tracecat.agent.config import PROVIDER_KEY_CHECKS
from tracecat.agent.diagnostics import parse_bounded_error_body
from tracecat.agent.exceptions import (
    FederatedCredentialRouteError,
    ProviderFederationSettingsError,
    ProviderTokenExchangeError,
)
from tracecat.agent.federation.client import fetch_federated_credentials
from tracecat.agent.federation.credentials import (
    ensure_federated_base_url,
    parse_federation_settings,
    stored_auth_method,
)
from tracecat.agent.gateway_drain import (
    GATEWAY_IDENTITY_HEADER,
    gateway_identity,
    install_drain_logging,
)
from tracecat.agent.gateway_outbound import (
    OutboundLLMHTTPHandler,
    install_outbound_http_policy,
)
from tracecat.agent.gateway_providers import (
    CUSTOM_MODEL_PROVIDER_SLUG,
    GATEWAY_PROVIDER_SPECS,
    is_builtin_gateway_provider,
    resolve_gateway_provider_config,
    strip_openai_version_suffix,
)
from tracecat.agent.gateway_reasoning import send_reasoning_level_as_provider_parameter
from tracecat.agent.litellm_compat import apply_patch
from tracecat.agent.llm_routing import (
    get_litellm_route_model,
    strip_provider_model_prefix,
)
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.resolution import provider_credentials_role
from tracecat.agent.provider_key.types import CredentialChecks
from tracecat.agent.tokens import verify_llm_token
from tracecat.agent.usage.budget import (
    RESERVATION_TTL_SECONDS,
    BudgetCall,
    BudgetHold,
    hold_llm_call,
    requested_max_output,
)
from tracecat.agent.usage.parsers import usage_from_chat_completions
from tracecat.agent.usage.service import record_llm_usage
from tracecat.agent.usage.types import (
    LLMCallTarget,
    LLMUsage,
    LLMUsageClaim,
    LLMUsageRoute,
)
from tracecat.auth.types import Role
from tracecat.concurrency import KeyedSingleFlight
from tracecat.contexts import ctx_role
from tracecat.db.engine import get_async_session_context_manager
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers import OrganizationID, WorkspaceID
from tracecat.logger import logger
from tracecat.outbound import OutboundRequestDenied
from tracecat.temporal.error_chain import iter_error_chain

apply_patch()
install_outbound_http_policy()
install_drain_logging()

_UNAUTHENTICATED_HEALTH_ROUTES = frozenset(
    {
        "/health",
        "/health/liveliness",
        "/health/liveness",
        "/health/readiness",
    }
)


class LLMRouteMetadata(TypedDict):
    """Serialized LLMRouteClaim entry stored in UserAPIKeyAuth.metadata."""

    model: str
    provider: str
    catalog_id: str | None
    base_url: str | None
    model_settings: dict[str, Any]
    use_workspace_credentials: bool
    # AgentPresetVersionRef in JSON form.
    agent_preset: dict[str, Any] | None
    preset_id: str | None


_USAGE_ROUTE_METADATA_KEY = "tracecat_usage_route"


def _attach_usage_route(data: dict[str, Any], usage_route: LLMUsageRoute) -> None:
    # LiteLLM seeds litellm_metadata for /v1/messages and /v1/responses, apart
    # from the provider-forwarded ``metadata`` body field.
    key = get_metadata_variable_name_from_kwargs(data)
    request_metadata = data.setdefault(key, {})
    if isinstance(request_metadata, dict):
        request_metadata[_USAGE_ROUTE_METADATA_KEY] = usage_route


class LLMTokenAuthMetadata(TypedDict):
    """Metadata payload attached to a verified LLM-token UserAPIKeyAuth."""

    workspace_id: str
    organization_id: str
    session_id: str
    use_workspace_credentials: bool
    model: str
    provider: str
    catalog_id: str | None
    base_url: str | None
    model_settings: dict[str, Any]
    preset_id: str | None
    routes: dict[str, LLMRouteMetadata]
    # LLMUsageClaim in JSON form.
    usage: dict[str, Any]


def _strip_non_anthropic_beta_request_metadata(request: Request) -> None:
    """Remove Anthropic beta request metadata for non-Anthropic providers."""
    raw_headers = request.scope.get("headers", ())
    filtered_headers = [
        (name, value)
        for name, value in raw_headers
        if name.lower() != b"anthropic-beta"
    ]
    if len(filtered_headers) != len(raw_headers):
        request.scope["headers"] = filtered_headers
        request.__dict__.pop("_headers", None)

    raw_query = request.scope.get("query_string", b"")
    if not raw_query:
        return

    params = parse_qsl(raw_query.decode("latin-1"), keep_blank_values=True)
    filtered_params = [(key, value) for key, value in params if key != "beta"]
    if filtered_params != params:
        request.scope["query_string"] = urlencode(filtered_params, doseq=True).encode(
            "latin-1"
        )
        request.__dict__.pop("_query_params", None)
        request.__dict__.pop("_url", None)


def _strip_non_anthropic_beta_payload_fields(
    data: dict, call_type: CallTypesLiteral
) -> None:
    """Remove Anthropic/Claude SDK-only request fields for non-Anthropic providers.

    A Messages request keeps ``output_config.effort``, which LiteLLM sends to
    Claude on other clouds.
    """
    data.pop("anthropic_beta", None)
    data.pop("context_management", None)
    data.pop("output_format", None)
    if call_type == "anthropic_messages":
        keep_only_output_config_effort(data)
    else:
        data.pop("output_config", None)


async def _request_model(request: Request) -> str | None:
    """Return the incoming LiteLLM request model when it is available."""
    try:
        body = await request.json()
    except (RuntimeError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    model = body.get("model")
    return model if isinstance(model, str) else None


_credential_cache: Any = Cache(
    Cache.MEMORY,
    ttl=app_config.TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS,
)
_FEDERATED_CACHE_EXPIRY_MARGIN_SECONDS = 10
_inflight_credential_fetches: KeyedSingleFlight[str, ResolvedProviderCredentials] = (
    KeyedSingleFlight()
)


def _credential_cache_ttl(
    expires_in: int | None, elapsed_seconds: float
) -> float | None:
    """Bound cache TTL by the provider token's remaining lifetime minus a margin."""
    configured_ttl = app_config.TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS
    if expires_in is None:
        return configured_ttl
    remaining = math.floor(
        expires_in - elapsed_seconds - _FEDERATED_CACHE_EXPIRY_MARGIN_SECONDS
    )
    if remaining <= 0:
        return None
    return min(configured_ttl, float(remaining))


async def _resolve_federated_overlay(
    *,
    role: Role,
    provider: str,
    catalog_id: uuid.UUID | None,
    preset_id: uuid.UUID | None,
    creds: dict[str, str],
) -> tuple[dict[str, str], float | None]:
    """Exchange federated credentials via the API and return merged creds plus TTL."""
    default_ttl: float = app_config.TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS
    if parse_federation_settings(provider, creds) is None:
        return creds, default_ttl
    # Delegate assertion minting and token exchange to the API's internal route,
    # which resolves the same organization credentials or bound key.
    exchange_started = time.monotonic()
    exchanged = await fetch_federated_credentials(
        role=role, provider=provider, catalog_id=catalog_id, preset_id=preset_id
    )
    cache_ttl = _credential_cache_ttl(
        exchanged.expires_in, time.monotonic() - exchange_started
    )
    return creds | exchanged.credentials, cache_ttl


_model_facts_cache: Any = Cache(
    Cache.MEMORY,
    ttl=app_config.TRACECAT__LLM_GATEWAY_CREDENTIAL_CACHE_TTL_SECONDS,
)


async def _get_gateway_model_facts(
    *,
    organization_id: OrganizationID,
    catalog_id: uuid.UUID | None,
    provider: str,
    model: str,
) -> CatalogModelFacts:
    """Resolve one model's facts via the same loader run start uses, TTL-cached."""
    catalog_model_name = strip_provider_model_prefix(model, provider)
    cache_key = (
        f"{organization_id}:{catalog_id}"
        if catalog_id is not None
        else f"{organization_id}:{provider}:{catalog_model_name}"
    )
    cached = await _model_facts_cache.get(key=cache_key)
    if isinstance(cached, CatalogModelFacts):
        return cached
    [facts] = await load_selected_model_facts(
        organization_id=organization_id,
        selections=[ModelSelection(catalog_id, provider, catalog_model_name)],
    )
    await _model_facts_cache.set(cache_key, facts)
    return facts


_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY = "TRACECAT_AWS_EXTERNAL_ID"
_DEFAULT_AWS_ROLE_SESSION_NAME = "tracecat-session"


def _credential_cache_key(
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    provider: str,
    catalog_id: uuid.UUID | None,
    preset_id: uuid.UUID | None,
) -> str:
    # When a catalog_id is set the credentials belong to that specific
    # catalog row (cloud or custom provider in v2). Without it, legacy action
    # executions resolve the provider's credentials without a catalog row.
    if catalog_id is not None:
        scope = str(catalog_id)
    else:
        scope = "workspace"
    # Presets in one workspace can have different bound keys.
    preset_scope = str(preset_id) if preset_id is not None else "-"
    return f"creds:{workspace_id}:{organization_id}:{preset_scope}:{provider}:{scope}"


def _metadata_uuid(
    source: LLMRouteMetadata | LLMTokenAuthMetadata, key: str
) -> uuid.UUID | None:
    """Parse an optional UUID from LLM token metadata."""
    if not (raw := source.get(key)):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ProxyException(
            message=f"Invalid {key} in LLM token metadata",
            type="config_error",
            param=None,
            code=400,
        ) from None


def _metadata_bool(value: Any) -> bool:
    """Parse a bool-like metadata value from LiteLLM user metadata."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _get_aws_role_session_name(credentials: dict[str, str]) -> str:
    """Get the AWS role session name, falling back to a stable default."""
    if session_name := credentials.get("AWS_ROLE_SESSION_NAME"):
        if session_name := session_name.strip():
            return session_name
    return _DEFAULT_AWS_ROLE_SESSION_NAME


class _BedrockRoleDeniedError(Exception):
    """STS denied the workspace ``AssumeRole`` request itself."""


def _gateway_sts_client() -> STSClient:
    """Build an STS client on the gateway's own AWS credentials, resolved now.

    Freezing them up front means a failure refreshing them (IRSA, role
    chaining) raises here, before the workspace request, so it stays a platform
    error instead of reading as a workspace role denial.
    """
    session = boto3.Session()
    if (source := session.get_credentials()) is None:
        raise NoCredentialsError()
    frozen = source.get_frozen_credentials()
    return boto3.Session(
        aws_access_key_id=frozen.access_key,
        aws_secret_access_key=frozen.secret_key,
        aws_session_token=frozen.token,
        region_name=session.region_name,
    ).client("sts")


def _assume_bedrock_role(
    role_arn: str,
    *,
    external_id: str,
    session_name: str,
) -> dict[str, str]:
    """Assume the configured AWS role and return temporary Bedrock credentials.

    Raises:
        _BedrockRoleDeniedError: STS returned ``AccessDenied`` for the
            workspace role.
    """
    sts_client = _gateway_sts_client()
    try:
        response = sts_client.assume_role(
            RoleArn=role_arn,
            RoleSessionName=session_name,
            ExternalId=external_id,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "AccessDenied":
            raise _BedrockRoleDeniedError() from exc
        raise
    session_credentials = response["Credentials"]
    return {
        "AWS_ACCESS_KEY_ID": session_credentials["AccessKeyId"],
        "AWS_SECRET_ACCESS_KEY": session_credentials["SecretAccessKey"],
        "AWS_SESSION_TOKEN": session_credentials["SessionToken"],
    }


async def _resolve_bedrock_runtime_credentials(
    credentials: dict[str, str],
) -> dict[str, str]:
    """Resolve Bedrock credentials into an explicit LiteLLM-compatible auth shape.

    This mirrors the precedence used by the direct boto3 Bedrock path:
    ``AWS_ROLE_ARN`` first, then static credentials, then bearer token.
    """
    if role_arn := credentials.get("AWS_ROLE_ARN"):
        if not (
            external_id := credentials.get(_AWS_ASSUME_ROLE_EXTERNAL_ID_SECRET_KEY)
        ):
            raise ProxyException(
                message="Bedrock role credentials require a Tracecat-provided workspace External ID.",
                type="config_error",
                param=None,
                code=400,
            )

        try:
            assumed_credentials = await asyncio.to_thread(
                _assume_bedrock_role,
                role_arn,
                external_id=external_id,
                session_name=_get_aws_role_session_name(credentials),
            )
        except _BedrockRoleDeniedError as exc:
            # Usually the workspace-owned trust policy must change before a
            # retry can succeed, but an IAM or SCP deny on Tracecat's own
            # principal returns the same code, so keep a platform-visible log.
            logger.warning("Bedrock AssumeRole denied by STS")
            raise ProxyException(
                message=(
                    "AWS denied assuming the configured Bedrock role. Check "
                    "that the role trust policy allows Tracecat and the "
                    "workspace External ID."
                ),
                type="tracecat_llm_provider_role_denied",
                param=None,
                code=403,
            ) from exc
        except (BotoCoreError, ClientError, KeyError) as exc:
            raise ProxyException(
                message="Failed to assume configured AWS role for Bedrock.",
                # This broad SDK failure may be transport or service failure,
                # so it does not establish that provider credentials are invalid.
                type="auth_error",
                param=None,
                code=401,
            ) from exc

        return credentials | assumed_credentials

    access_key = credentials.get("AWS_ACCESS_KEY_ID")
    secret_key = credentials.get("AWS_SECRET_ACCESS_KEY")
    session_token = credentials.get("AWS_SESSION_TOKEN")
    if access_key and secret_key:
        return credentials
    if access_key or secret_key or session_token:
        raise ProxyException(
            message="Bedrock static credentials require AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY.",
            type="tracecat_llm_provider_auth_failed",
            param=None,
            code=401,
        )

    if credentials.get("AWS_BEARER_TOKEN_BEDROCK"):
        return credentials

    raise ProxyException(
        message="Bedrock requires one of AWS_ROLE_ARN, AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, or AWS_BEARER_TOKEN_BEDROCK.",
        type="tracecat_llm_provider_auth_failed",
        param=None,
        code=401,
    )


async def _load_and_cache_provider_credentials(
    *,
    cache_key: str,
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    provider: str,
    catalog_id: uuid.UUID | None,
    preset_id: uuid.UUID | None,
) -> ResolvedProviderCredentials:
    role = provider_credentials_role(
        workspace_id=workspace_id, organization_id=organization_id
    )
    try:
        # Bind ctx_role before opening the session so RLS ENFORCE mode initializes
        # PostgreSQL tenant variables from this role (matching BaseOrgService.with_session).
        role_token = ctx_role.set(role)
        try:
            async with get_async_session_context_manager() as session:
                resolved = await resolution.resolve_provider_credentials(
                    session,
                    role=role,
                    provider=provider,
                    preset_id=preset_id,
                    catalog_id=catalog_id,
                    checks=CredentialChecks(),
                )
        finally:
            ctx_role.reset(role_token)
        creds, cache_ttl = await _resolve_federated_overlay(
            role=role,
            provider=provider,
            catalog_id=catalog_id,
            preset_id=preset_id,
            creds=resolved.values,
        )
    except AgentModelNotEnabledError as exc:
        raise ProxyException(
            message="The selected model is not enabled for this workspace.",
            type="tracecat_llm_model_not_enabled",
            param=None,
            code=403,
        ) from exc
    except AgentProviderCredentialsNotFoundError as exc:
        # Missing, unusable, or disallowed credentials never try another key.
        raise ProxyException(
            message=str(exc),
            type="tracecat_llm_provider_auth_failed",
            param=None,
            code=401,
        ) from exc
    except FederatedCredentialRouteError as exc:
        raise ProxyException(
            message=str(exc),
            type="tracecat_llm_deployment_unavailable",
            param=None,
            code=503,
        ) from exc
    except ProviderTokenExchangeError as exc:
        code, error_type = (
            (503, "tracecat_llm_provider_unavailable")
            if exc.retryable
            else (401, "tracecat_llm_provider_auth_failed")
        )
        raise ProxyException(
            message=str(exc), type=error_type, param=None, code=code
        ) from exc
    except (TracecatValidationError, ValueError) as exc:
        raise ProxyException(
            message=str(exc),
            type="config_error",
            param=None,
            code=400,
        ) from exc

    if provider == "bedrock":
        creds = await _resolve_bedrock_runtime_credentials(creds)

    resolved = replace(resolved, values=creds)
    if cache_ttl is not None and cache_ttl > 0:
        await _credential_cache.set(key=cache_key, value=resolved, ttl=cache_ttl)
    return resolved


async def get_provider_credentials(
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    provider: str,
    catalog_id: uuid.UUID | None = None,
    use_workspace_credentials: bool = False,
    preset_id: uuid.UUID | None = None,
) -> ResolvedProviderCredentials:
    """Fetch provider credentials, with a process-local TTL cache and single-flight coalescing.

    Credentials resolve as ``provider_key.resolution.resolve_provider_credentials``
    does; workload identity settings are exchanged for a token through the API.
    """
    del use_workspace_credentials  # Kept for old token metadata/callers.
    cache_key = _credential_cache_key(
        workspace_id,
        organization_id,
        provider,
        catalog_id,
        preset_id,
    )

    cached = await _credential_cache.get(key=cache_key)
    if cached is not None:
        return cached

    return await _inflight_credential_fetches.run(
        cache_key,
        lambda: _load_and_cache_provider_credentials(
            cache_key=cache_key,
            workspace_id=workspace_id,
            organization_id=organization_id,
            provider=provider,
            catalog_id=catalog_id,
            preset_id=preset_id,
        ),
    )


async def user_api_key_auth(request: Request, api_key: str | None) -> UserAPIKeyAuth:
    """Validate the JWT token presented to LiteLLM."""
    if request.url.path in _UNAUTHENTICATED_HEALTH_ROUTES:
        logger.debug(
            "Allowing unauthenticated LiteLLM health probe", path=request.url.path
        )
        return UserAPIKeyAuth(
            api_key="health-probe",
            user_role=LitellmUserRoles.INTERNAL_USER_VIEW_ONLY,
        )

    try:
        claims = verify_llm_token(api_key or "")
    except ValueError as exc:
        logger.warning("LLM token validation failed")
        raise ProxyException(
            message="Invalid or expired token",
            type="tracecat_llm_token_invalid",
            param=None,
            code=401,
        ) from exc

    incoming_model = await _request_model(request)
    selected_route = (
        getattr(claims, "routes", {}).get(incoming_model)
        if incoming_model is not None
        else None
    )
    selected_provider = selected_route.provider if selected_route else claims.provider
    if selected_provider != "anthropic":
        _strip_non_anthropic_beta_request_metadata(request)

    metadata: LLMTokenAuthMetadata = {
        "workspace_id": str(claims.workspace_id),
        "organization_id": str(claims.organization_id),
        "session_id": str(claims.session_id),
        "use_workspace_credentials": claims.use_workspace_credentials,
        "model": claims.model,
        "provider": claims.provider,
        "catalog_id": str(claims.catalog_id) if claims.catalog_id else None,
        "base_url": claims.base_url,
        "model_settings": claims.model_settings,
        "preset_id": str(claims.preset_id) if claims.preset_id else None,
        "routes": {
            key: cast(LLMRouteMetadata, route.model_dump(mode="json"))
            for key, route in getattr(claims, "routes", {}).items()
        },
        "usage": claims.usage.model_dump(mode="json"),
    }
    return UserAPIKeyAuth(
        api_key="llm-token",
        metadata=cast(dict[str, Any], metadata),
    )


class _ProviderAuthHTTPException(HTTPException):
    """Retain auth origin through LiteLLM's HTTPException serialization."""

    type = "tracecat_llm_provider_auth_failed"


class _ProviderSubscriptionHTTPException(HTTPException):
    """Retain Bedrock Marketplace subscription denials through serialization."""

    type = "tracecat_llm_provider_subscription_required"


def _is_bedrock_marketplace_denial(exc: PermissionDeniedError) -> bool:
    # Bedrock reports missing or in-progress Marketplace model subscriptions as
    # AccessDenied naming the aws-marketplace actions it needs.
    return str(exc.llm_provider).startswith("bedrock") and "aws-marketplace:" in str(
        exc
    )


class _ProviderQuotaHTTPException(HTTPException):
    """Retain structured provider quota evidence through gateway serialization."""

    type = "budget_exceeded"


class _ProviderRateLimitHTTPException(HTTPException):
    """Retain generic provider throttling through gateway serialization."""

    type = "throttling_error"


class _GatewayUnavailableHTTPException(HTTPException):
    """Distinguish router availability failures from upstream throttling."""

    type = "tracecat_llm_deployment_unavailable"


class _ContextWindowExceededHTTPException(HTTPException):
    """Type a prompt the provider rejected as larger than the model's context window."""

    type = "tracecat_llm_context_window_exceeded"


class _ProviderUnavailableHTTPException(HTTPException):
    """Attribute an upstream provider 5xx or connection failure to the provider."""

    type = "tracecat_llm_provider_unavailable"


def _response_has_provider_quota_code(response: httpx.Response) -> bool:
    if response.status_code != 429:
        return False
    try:
        body = response.content
    except httpx.ResponseNotRead:
        return False
    # Do not add an unbounded parse of a provider-controlled response.
    match parse_bounded_error_body(body):
        case {"error": {"code": "insufficient_quota"}} | {
            "error": {"type": "insufficient_quota"}
        }:
            return True
    return False


def _is_outbound_request_denied(error: BaseException) -> bool:
    # LiteLLM wraps our egress denial (a 403) in PermissionDeniedError.
    return any(isinstance(e, OutboundRequestDenied) for e in iter_error_chain(error))


def _is_provider_quota_exceeded(error: BaseException) -> bool:
    # LiteLLM replaces the provider's code and response body, but retains the
    # original SDK exception in the chain. Inspect only typed codes, never text.
    for current in iter_error_chain(error):
        if isinstance(current, OpenAIRateLimitError) and (
            current.code == "insufficient_quota" or current.type == "insufficient_quota"
        ):
            return True
        if isinstance(
            current, httpx.HTTPStatusError
        ) and _response_has_provider_quota_code(current.response):
            return True
    return False


def _provider_rate_limit(error: Exception) -> Exception | None:
    """Return the provider throttling error, unwrapping a mid-stream fallback.

    LiteLLM raises ``MidStreamFallbackError`` (a ``ServiceUnavailableError``)
    when a stream fails before content, but the wrapper copies the wrapped
    provider error's ``status_code``. A 429 there is provider throttling.
    """
    if isinstance(error, RateLimitError):
        return error
    if isinstance(error, MidStreamFallbackError) and error.status_code == 429:
        return error.original_exception or error
    return None


def _anthropic_error_message(
    error_type: str, message: str, retry_after: int | None = None
) -> str:
    """Preserve gateway error codes through LiteLLM's Anthropic serializer.

    LiteLLM's ``/v1/messages`` error path drops upstream response headers, so a
    provider's wait hint reaches the LLM socket proxy as ``error.retry_after``.
    """
    error: dict[str, str | int] = {"type": error_type, "message": message}
    if retry_after is not None:
        error["retry_after"] = retry_after
    return orjson.dumps({"type": "error", "error": error}).decode()


def _trace_request_id(data: dict[str, Any]) -> str | None:
    """Return the LLM socket proxy's ``X-Request-ID`` for log correlation."""
    match data.get("proxy_server_request"):
        case {"headers": {"x-request-id": str() as trace_request_id}}:
            # The LLM socket proxy only forwards IDs up to 128 characters, so
            # this cap bounds the log field without breaking the exact join.
            return trace_request_id[:128]
        case _:
            return None


# Bounds a provider-supplied wait hint; the LLM socket proxy applies its own cap.
_MAX_RETRY_AFTER_SECONDS = 300


def _numeric_seconds(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) else None


def _retry_after_seconds(rate_limit: Exception) -> int | None:
    """Whole seconds from the provider's numeric wait headers; never other text."""
    # LiteLLM exception types share no typed response interface, and some
    # (e.g. a wrapped stream APIError) carry no response at all.
    headers = getattr(getattr(rate_limit, "response", None), "headers", None)
    if headers is None:
        return None
    if (millis := _numeric_seconds(headers.get("retry-after-ms"))) is not None:
        seconds = millis / 1000
    else:
        seconds = _numeric_seconds(headers.get("retry-after"))
    if seconds is None or seconds <= 0:
        return None
    return min(math.ceil(seconds), _MAX_RETRY_AFTER_SECONDS)


# Prompt content a request sends; the rest of the body adds little.
_PROMPT_KEYS = ("system", "messages", "input", "instructions", "prompt", "tools")
# Managed calls' holds by call_id, until a callback or the request's end settles them.
_gateway_holds: dict[uuid.UUID, BudgetHold] = {}
_settling: set[asyncio.Task[None]] = set()


async def _hold_call_budget(
    metadata: LLMTokenAuthMetadata,
    data: dict[str, Any],
    *,
    credential_id: uuid.UUID | None,
    call_id: uuid.UUID,
    created_at: datetime,
    catalog_id: uuid.UUID | None,
    provider: str,
    model: str,
) -> None:
    """Reserve a managed call; its hold is extended while this request runs."""
    call = BudgetCall.for_attribution(
        LLMUsageClaim.model_validate(metadata["usage"]).attribution(
            session_id=uuid.UUID(metadata["session_id"]),
            workspace_id=WorkspaceID(metadata["workspace_id"]),
            organization_id=OrganizationID(metadata["organization_id"]),
        ),
        credential_id=credential_id,
        call_id=call_id,
        created_at=created_at,
    )
    prompt = {key: data[key] for key in _PROMPT_KEYS if key in data}
    try:
        # The request's task streams the response, so it ends with the call.
        hold = await hold_llm_call(
            call,
            catalog_id=catalog_id,
            model_provider=provider,
            model_name=strip_provider_model_prefix(model, provider),
            input_bytes=len(orjson.dumps(prompt, default=str)),
            max_output_tokens=requested_max_output(data),
        )
    except (AgentBudgetExceededError, AgentBudgetUnavailableError) as exc:
        exceeded = isinstance(exc, AgentBudgetExceededError)
        raise ProxyException(
            message=str(exc),
            type="budget_exceeded" if exceeded else "tracecat_llm_budget_unavailable",
            param=None,
            code=429 if exceeded else 503,
        ) from exc
    if hold is not None and (request_task := asyncio.current_task()) is not None:
        _gateway_holds[call_id] = hold
        request_task.add_done_callback(
            partial(_settle_after_request, call_id, data.get("litellm_logging_obj"))
        )


async def _settle_gateway_hold(call_id: uuid.UUID, usage: LLMUsage | None) -> None:
    """Release a managed call's hold unless ``usage`` will settle it; once per call."""
    if (hold := _gateway_holds.pop(call_id, None)) is not None:
        hold.keep_for_usage(usage)
        await hold.end()


def _settle_after_request(
    call_id: uuid.UUID, logging_obj: object, request_task: asyncio.Task[Any]
) -> None:
    """Release a disconnected call's hold once no success log can still record it."""
    # LiteLLM logs a disconnect's usage before the request ends, a completed call's later.
    del request_task
    if call_id not in _gateway_holds:
        return
    loop = asyncio.get_running_loop()
    match logging_obj.model_call_details if isinstance(logging_obj, Logging) else None:
        case {"metadata": {"client_disconnected": True}} as details if not details.get(
            "has_dispatched_final_stream_success"
        ):
            task = loop.create_task(_settle_gateway_hold(call_id, None))
            _settling.add(task)
            task.add_done_callback(_settling.discard)
        case _:
            # By then an unsettled hold has lapsed in the database.
            loop.call_later(RESERVATION_TTL_SECONDS, _gateway_holds.pop, call_id, None)


def _usage_route_call_id(metadata: object) -> uuid.UUID | None:
    match (
        metadata.get(_USAGE_ROUTE_METADATA_KEY) if isinstance(metadata, dict) else None
    ):
        case {"call_id": str(call_id)}:
            return uuid.UUID(call_id)
    return None


class TracecatCallbackHandler(CustomLogger):
    """LiteLLM callback handler that injects provider credentials per request."""

    def __init__(self) -> None:
        super().__init__()
        self._outbound_http_handler: OutboundLLMHTTPHandler | None = None

    async def async_post_call_failure_hook(
        self,
        request_data: dict[str, Any],
        original_exception: Exception,
        user_api_key_dict: UserAPIKeyAuth,
        traceback_str: str | None = None,
    ) -> HTTPException | None:
        """Release the call's budget hold, then label typed failures without copying details."""
        del traceback_str, user_api_key_dict
        # A failed managed call records no usage, so its hold goes now.
        if call_id := _usage_route_call_id(
            request_data.get(get_metadata_variable_name_from_kwargs(request_data))
        ):
            await _settle_gateway_hold(call_id, None)
        if isinstance(original_exception, ProxyException):
            if original_exception.type in {
                "tracecat_llm_token_invalid",
                "tracecat_llm_provider_auth_failed",
                "tracecat_llm_model_not_enabled",
                "tracecat_llm_provider_subscription_required",
                "tracecat_llm_provider_role_denied",
                "budget_exceeded",
                "tracecat_llm_budget_unavailable",
            }:
                original_exception.message = _anthropic_error_message(
                    original_exception.type, original_exception.message
                )
            return None
        retry_after: int | None = None
        if isinstance(original_exception, RouterRateLimitError):
            # LiteLLM otherwise serializes this ValueError as a 429. Its
            # deployment-scoped cooldown state is shared across credentials;
            # even a cached 401 cannot establish this caller's auth failure.
            replacement = _GatewayUnavailableHTTPException(
                status_code=503,
                detail="The LLM gateway has no available deployment; retry later",
            )
        elif isinstance(
            original_exception, PermissionDeniedError
        ) and _is_bedrock_marketplace_denial(original_exception):
            replacement = _ProviderSubscriptionHTTPException(
                status_code=original_exception.status_code,
                detail=(
                    "AWS Bedrock model access is not active; subscribe to the "
                    "model or grant the required AWS Marketplace permissions"
                ),
            )
        elif isinstance(
            original_exception, AuthenticationError | PermissionDeniedError
        ) and not _is_outbound_request_denied(original_exception):
            replacement = _ProviderAuthHTTPException(
                status_code=original_exception.status_code,
                detail="The LLM provider rejected authentication or access",
            )
        elif (rate_limit := _provider_rate_limit(original_exception)) is not None:
            if _is_provider_quota_exceeded(rate_limit):
                replacement = _ProviderQuotaHTTPException(
                    status_code=429,
                    detail="LLM provider quota exhausted; check billing or usage limits",
                )
            else:
                replacement = _ProviderRateLimitHTTPException(
                    status_code=429,
                    detail="LLM provider rate limit exceeded; retry later",
                )
                retry_after = _retry_after_seconds(rate_limit)
        elif isinstance(
            original_exception,
            APIConnectionError
            | BadGatewayError
            | InternalServerError
            | ServiceUnavailableError
            | httpx.NetworkError
            | httpx.RemoteProtocolError,
        ):
            # When a pre-first-chunk Anthropic stream fallback also fails, the
            # router re-raises the wrapped transport error (e.g. httpx.ReadError)
            # instead of a LiteLLM exception.
            # Includes MidStreamFallbackError wrapping a provider 5xx or a
            # dropped connection; wrapped throttling was handled above.
            status_code = getattr(original_exception, "status_code", None)
            replacement = _ProviderUnavailableHTTPException(
                status_code=(
                    status_code
                    if isinstance(status_code, int) and status_code >= 500
                    else 502
                ),
                detail="The LLM provider is temporarily unavailable; retry later",
            )
        elif isinstance(original_exception, ContextWindowExceededError):
            replacement = _ContextWindowExceededHTTPException(
                status_code=400,
                # Runtimes detect overflow by these phrases; keep both.
                detail="Prompt is too long: the request exceeds the model's context window",
            )
        else:
            return None

        # /v1/messages ignores the replacement and normalizes the original
        # message into an Anthropic envelope. Supply that envelope explicitly
        # so its status-based mapping cannot erase auth origin or quota codes.
        # RouterRateLimitError lacks these wire attributes; attach them for
        # LiteLLM's duck-typed endpoint serializer.
        original_exception.__dict__.update(
            type=replacement.type,
            message=_anthropic_error_message(
                replacement.type, str(replacement.detail), retry_after
            ),
            status_code=replacement.status_code,
        )
        return replacement

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict,
        call_type: CallTypesLiteral,
    ):
        del cache
        # LiteLLM types UserAPIKeyAuth.metadata as dict[str, Any]; gateway auth populates LLMTokenAuthMetadata.
        metadata = cast(LLMTokenAuthMetadata, user_api_key_dict.metadata)

        workspace_id = WorkspaceID(metadata["workspace_id"])
        organization_id = OrganizationID(metadata["organization_id"])

        incoming_model = data.get("model")
        routes = metadata.get("routes", {})
        selected_route = (
            routes.get(incoming_model) if isinstance(incoming_model, str) else None
        )
        # Per-model route overrides win; otherwise fall back to top-level metadata.
        # Both TypedDicts share these route keys with identical value types.
        source: LLMRouteMetadata | LLMTokenAuthMetadata = selected_route or metadata
        model = source.get("model")
        provider = source.get("provider")
        catalog_id = _metadata_uuid(source, "catalog_id")
        preset_id = _metadata_uuid(source, "preset_id")
        use_workspace_credentials = (
            False
            if catalog_id is not None
            else _metadata_bool(source.get("use_workspace_credentials"))
        )
        base_url = source.get("base_url")
        model_settings_source = source.get("model_settings", {})
        if not model or not provider:
            raise ProxyException(
                message="Model not specified. Please select a model in the chat settings.",
                type="config_error",
                param=None,
                code=400,
            )
        data["model"] = model

        resolved = await get_provider_credentials(
            workspace_id=workspace_id,
            organization_id=organization_id,
            provider=provider,
            catalog_id=catalog_id,
            use_workspace_credentials=use_workspace_credentials,
            preset_id=preset_id,
        )
        creds = resolved.values
        # The upstream endpoint comes only from the credentials or signed token.
        data.pop("api_base", None)
        data.pop("base_url", None)
        _inject_provider_credentials(data, provider, creds)

        # Built-in gateway providers resolve api_base from their own
        # credentials (Ollama needs the host root, not the /v1 base).
        if base_url and provider in {
            "openai",
            "anthropic",
            CUSTOM_MODEL_PROVIDER_SLUG,
        }:
            # Only the workspace secret takes the agent's base_url. Otherwise the
            # custom provider ignores it: run setup copies its URL, which may be stale.
            if resolved.source is ProviderCredentialSource.WORKSPACE_SECRET:
                data["api_base"] = base_url
            elif (
                provider != CUSTOM_MODEL_PROVIDER_SLUG
                and not _matches_credentials_base_url(
                    provider, base_url, data.get("api_base")
                )
            ):
                raise ProxyException(
                    message=(
                        "This model's credentials only connect to the base URL "
                        "configured with them. Clear the agent's base URL or set "
                        "it to the configured one."
                    ),
                    type="config_error",
                    param="base_url",
                    code=400,
                )

        # Enforce official-host pinning once on the final outbound api_base
        # (covers both stored org base URLs and runtime preset overrides).
        # Post-exchange creds already contain the merged short-lived token, so
        # parse_federation_settings would reject them as a static+WIF conflict.
        if stored_auth_method(provider, creds) == "workload_identity":
            try:
                ensure_federated_base_url(provider, data.get("api_base"))
            except ProviderFederationSettingsError as exc:
                raise ProxyException(
                    message=str(exc), type="config_error", param=None, code=400
                ) from exc

        if provider != "anthropic":
            _strip_non_anthropic_beta_payload_fields(data, call_type)

        model_settings = _filter_allowed_model_settings(
            model_settings_source,
            provider=provider,
        )
        if call_type == "anthropic_messages":
            # Agent reasoning level (clamped at run start) wins over raw workflow model_settings.
            model_settings.pop("reasoning_effort", None)
        data.update(model_settings)
        if call_type == "anthropic_messages":
            # Clients must not widen the params LiteLLM forwards.
            data.pop("allowed_openai_params", None)
            model_facts = await _get_gateway_model_facts(
                organization_id=organization_id,
                catalog_id=catalog_id,
                provider=provider,
                model=model,
            )
            target_model = (
                model_facts.target_model_name
                if is_cloud_catalog_provider(provider) and model_facts.target_model_name
                else (
                    creds.get("AWS_FOUNDATION_MODEL_ID")
                    or creds.get("AWS_INFERENCE_PROFILE_ID")
                    or creds.get("AWS_MODEL_ID")
                    or creds.get("AZURE_MODEL_ID")
                )
            )
            send_reasoning_level_as_provider_parameter(
                data,
                provider,
                target_model=target_model,
                model_facts=model_facts,
            )

        if provider == CUSTOM_MODEL_PROVIDER_SLUG:
            # Custom providers expose the OpenAI-compatible protocol. Make the
            # adapter explicit even for model IDs containing a vendor prefix,
            # so LiteLLM cannot select another SDK and bypass this transport.
            data["custom_llm_provider"] = "hosted_vllm"
            # Route through the hosted_vllm/* deployment so a literal ID such
            # as ``openrouter/...`` cannot match another provider's route;
            # LiteLLM strips only this prefix before forwarding upstream.
            data["model"] = f"hosted_vllm/{data['model']}"

            if self._outbound_http_handler is None:
                self._outbound_http_handler = OutboundLLMHTTPHandler()
            data["client"] = self._outbound_http_handler

        if provider == "azure_openai" and "gateway.ai.cloudflare.com" in data.get(
            "api_base", ""
        ):
            # Match LiteLLM's special-case dispatch, including URLs containing
            # this string outside the hostname; it skips the shared factory.
            if self._outbound_http_handler is None:
                self._outbound_http_handler = OutboundLLMHTTPHandler()
            data["client"] = self._outbound_http_handler.azure_cloudflare_client(data)

        # Strip after model_settings merge so they can't be re-added. Messages
        # requests keep the agent's thinking level, which Bedrock Claude reads.
        if provider == "bedrock" and call_type != "anthropic_messages":
            _strip_bedrock_unsupported_params(data)

        call_id = uuid.uuid4()
        created_at = datetime.now(UTC)
        # Last step before the provider call, so no later check strands the hold.
        await _hold_call_budget(
            metadata,
            data,
            credential_id=resolved.key_id,
            call_id=call_id,
            created_at=created_at,
            catalog_id=catalog_id,
            provider=provider,
            model=model,
        )
        _attach_usage_route(
            data,
            LLMUsageRoute(
                provider=provider,
                catalog_id=str(catalog_id) if catalog_id else None,
                model_name=model,
                # A subagent's route: its calls count against its own preset.
                agent_preset=selected_route.get("agent_preset")
                if selected_route
                else None,
                credential_id=(str(resolved.key_id) if resolved.key_id else None),
                call_id=str(call_id),
                created_at=created_at.isoformat(),
            ),
        )

        logger.info(
            "Injected credentials for LiteLLM call",
            workspace_id=str(workspace_id),
            provider=provider,
            model=model,
            trace_request_id=_trace_request_id(data),
        )
        return data

    async def async_log_success_event(
        self,
        kwargs: dict[str, Any],
        response_obj: object,
        start_time: object,
        end_time: object,
    ) -> None:
        """Record a completed managed call as one usage ledger row.

        LiteLLM fires this once per call, after a stream completes, with usage
        in the Chat Completions shape for every endpoint. Direct passthrough
        calls never reach the gateway; the socket proxy records them.
        """
        del response_obj, start_time, end_time
        # The verified LLM token's metadata names the session and its tenant.
        logging_metadata = get_litellm_metadata_from_kwargs(kwargs)
        match (
            logging_metadata.get("user_api_key_metadata"),
            logging_metadata.get(_USAGE_ROUTE_METADATA_KEY),
            kwargs.get("standard_logging_object"),
        ):
            case (
                {
                    "session_id": str(session_id),
                    "workspace_id": str(workspace_id),
                    "organization_id": str(organization_id),
                } as token_metadata,
                {
                    "provider": str(provider),
                    "catalog_id": str() | None as catalog_id,
                    "model_name": str(model_name),
                    "credential_id": str() | None as credential_id,
                    "call_id": str(raw_call_id),
                    "created_at": str(raw_created_at),
                } as usage_route,
                {"metadata": {"usage_object": dict() as usage_object}},
            ):
                pass
            case _:
                # No usage is recorded, so the hold goes now.
                if call_id := _usage_route_call_id(logging_metadata):
                    await _settle_gateway_hold(call_id, None)
                return
        usage = usage_from_chat_completions(usage_object)
        await _settle_gateway_hold(uuid.UUID(raw_call_id), usage)
        claim = LLMUsageClaim.model_validate(token_metadata["usage"])
        agent_preset = usage_route.get("agent_preset")
        # The token verifier and the pre-call hook stringified these UUIDs.
        await record_llm_usage(
            claim.attribution(
                session_id=uuid.UUID(session_id),
                workspace_id=WorkspaceID(workspace_id),
                organization_id=OrganizationID(organization_id),
            ),
            service_id="tracecat-llm-gateway",
            target=LLMCallTarget(
                model_provider=provider,
                model_name=model_name,
                catalog_id=uuid.UUID(catalog_id) if catalog_id else None,
                subagent_preset=AgentPresetVersionRef.model_validate(agent_preset)
                if agent_preset
                else None,
                credential_id=uuid.UUID(credential_id) if credential_id else None,
            ),
            usage=usage,
            call_id=uuid.UUID(raw_call_id),
            created_at=datetime.fromisoformat(raw_created_at),
        )

    async def async_post_call_response_headers_hook(
        self,
        data: dict,
        user_api_key_dict: UserAPIKeyAuth,
        response: object,
        request_headers: dict[str, str] | None = None,
        litellm_call_info: dict[str, object] | None = None,
    ) -> dict[str, str] | None:
        """Tag every LLM response with the gateway worker that served it."""
        del data, user_api_key_dict, response, request_headers, litellm_call_info
        return {GATEWAY_IDENTITY_HEADER: gateway_identity()}


callback_handler = TracecatCallbackHandler()

# ---------------------------------------------------------------------------
# Model settings filtering
# ---------------------------------------------------------------------------

_DEFAULT_ALLOWED_MODEL_SETTING_KEYS = {
    "temperature",
    "max_tokens",
    "max_completion_tokens",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "reasoning_effort",
    "seed",
    "verbosity",
}

_PROVIDER_ALLOWED_MODEL_SETTING_KEYS: dict[str, frozenset[str]] = {
    "gemini": frozenset(
        {
            "top_k",
            "candidate_count",
            "response_mime_type",
            "response_schema",
            "response_json_schema",
        }
    ),
    "vertex_ai": frozenset(
        {
            "top_k",
            "candidate_count",
            "response_mime_type",
            "response_schema",
            "response_json_schema",
        }
    ),
    "bedrock": frozenset({"top_k"}),
}

_BEDROCK_DENIED_DEFAULT_KEYS = frozenset({"reasoning_effort"})

_TOKEN_LIMIT_KEYS = {"max_tokens", "max_completion_tokens"}


def _allowed_model_setting_keys(provider: str | None) -> set[str]:
    keys = set(_DEFAULT_ALLOWED_MODEL_SETTING_KEYS)
    if provider is not None:
        keys.update(_PROVIDER_ALLOWED_MODEL_SETTING_KEYS.get(provider, ()))
        if provider == "bedrock":
            keys -= _BEDROCK_DENIED_DEFAULT_KEYS
    return keys


def _clamp_max_tokens(payload: dict[str, Any]) -> None:
    """Clamp max_tokens / max_completion_tokens to at least 1 in-place."""
    for key in _TOKEN_LIMIT_KEYS:
        if (val := payload.get(key)) is not None and isinstance(val, (int, float)):
            if val < 1:
                payload[key] = 1


def _filter_allowed_model_settings(
    model_settings: dict[str, Any],
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    """Keep only model settings supported by the selected provider family."""
    allowed_keys = _allowed_model_setting_keys(provider)
    filtered = {
        key: value for key, value in model_settings.items() if key in allowed_keys
    }
    _clamp_max_tokens(filtered)
    return filtered


def _matches_credentials_base_url(
    provider: str, requested: str, configured: str | None
) -> bool:
    """Return whether an agent base URL names the credentials' own endpoint."""
    if configured:
        return requested.rstrip("/") == configured.rstrip("/")
    # Spelling out the provider default is harmless; the default still applies.
    default = PROVIDER_KEY_CHECKS[provider].models_base_url.rstrip("/")
    return requested.rstrip("/") in {default, strip_openai_version_suffix(default)}


def _strip_bedrock_unsupported_params(data: dict) -> None:
    """Strip params that Bedrock doesn't reliably support."""
    data.pop("thinking", None)
    data.pop("reasoning_effort", None)


# LiteLLM's OpenAI-compatible adapters construct an OpenAI client, which
# refuses to start without an API key even when the upstream ignores it.
_UNAUTHENTICATED_UPSTREAM_API_KEY = "sk-no-auth"


def _inject_gateway_provider_credentials(
    data: dict,
    provider: str,
    creds: dict[str, str],
) -> None:
    """Inject credentials for a built-in OpenAI-compatible gateway provider."""
    spec = GATEWAY_PROVIDER_SPECS[provider]
    runtime = resolve_gateway_provider_config(provider, creds)
    if runtime is None or not runtime.base_url:
        raise ProxyException(
            message="Provider credentials incomplete",
            type="tracecat_llm_provider_auth_failed",
            param=None,
            code=401,
        )
    if spec.requires_api_key and not runtime.api_key:
        raise ProxyException(
            message="Provider credentials incomplete",
            type="tracecat_llm_provider_auth_failed",
            param=None,
            code=401,
        )
    data["api_key"] = runtime.api_key or _UNAUTHENTICATED_UPSTREAM_API_KEY
    data["api_base"] = (
        strip_openai_version_suffix(runtime.base_url)
        if spec.litellm_api_base_strips_version
        else runtime.base_url
    )
    data["model"] = get_litellm_route_model(
        model_provider=provider,
        model_name=data.get("model", ""),
    )


def _inject_provider_credentials(
    data: dict,
    provider: str,
    creds: dict[str, str],
) -> None:
    """Inject provider-specific credentials into a LiteLLM request dict."""
    if is_builtin_gateway_provider(provider):
        _inject_gateway_provider_credentials(data, provider, creds)
        return

    match provider:
        case "openai":
            api_key = creds.get("OPENAI_API_KEY")
            if not api_key:
                raise ProxyException(
                    message="Provider credentials incomplete",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            data["api_key"] = api_key
            if not data.get("model", "").startswith("openai/"):
                data["model"] = f"openai/{data['model']}"
            if base_url := creds.get("OPENAI_BASE_URL"):
                data["api_base"] = base_url

        case "anthropic":
            api_key = creds.get("ANTHROPIC_API_KEY")
            if not api_key:
                raise ProxyException(
                    message="Provider credentials incomplete",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            data["api_key"] = api_key
            if not data.get("model", "").startswith("anthropic/"):
                data["model"] = f"anthropic/{data['model']}"
            if base_url := creds.get("ANTHROPIC_BASE_URL"):
                data["api_base"] = base_url

        case "gemini":
            api_key = creds.get("GEMINI_API_KEY")
            if not api_key:
                raise ProxyException(
                    message="Provider credentials incomplete",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            data["api_key"] = api_key
            if not data.get("model", "").startswith("gemini/"):
                data["model"] = f"gemini/{data['model']}"

        case "mistral":
            api_key = creds.get("MISTRAL_API_KEY")
            if not api_key:
                raise ProxyException(
                    message="Provider credentials incomplete",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            data["api_key"] = api_key
            if not data.get("model", "").startswith("mistral/"):
                data["model"] = f"mistral/{data['model']}"
            if base_url := creds.get("MISTRAL_BASE_URL"):
                data["api_base"] = base_url

        case "vertex_ai":
            credentials = creds.get("GOOGLE_API_CREDENTIALS")
            project = creds.get("GOOGLE_CLOUD_PROJECT")
            model_name = creds.get("VERTEX_AI_MODEL")
            if not credentials or not project or not model_name:
                raise ProxyException(
                    message="Vertex AI requires GOOGLE_API_CREDENTIALS, GOOGLE_CLOUD_PROJECT, and VERTEX_AI_MODEL",
                    type="config_error",
                    param=None,
                    code=400,
                )
            data["vertex_credentials"] = credentials
            data["vertex_project"] = project
            data["model"] = f"vertex_ai/{model_name}"
            if location := creds.get("GOOGLE_CLOUD_LOCATION"):
                data["vertex_location"] = location

        case "bedrock":
            access_key = creds.get("AWS_ACCESS_KEY_ID")
            secret_key = creds.get("AWS_SECRET_ACCESS_KEY")
            session_token = creds.get("AWS_SESSION_TOKEN")
            if access_key and secret_key:
                data["aws_access_key_id"] = access_key
                data["aws_secret_access_key"] = secret_key
                if session_token:
                    data["aws_session_token"] = session_token
            elif bearer_token := creds.get("AWS_BEARER_TOKEN_BEDROCK"):
                data["api_key"] = bearer_token
            else:
                raise ProxyException(
                    message="Bedrock credentials must be resolved before request dispatch.",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            if region := creds.get("AWS_REGION"):
                data["aws_region_name"] = region
            bedrock_prefix = (
                "bedrock/converse"
                if creds.get("AWS_BEDROCK_USE_CONVERSE") == "true"
                else "bedrock"
            )
            if inference_profile_id := creds.get("AWS_INFERENCE_PROFILE_ID"):
                data["model"] = f"{bedrock_prefix}/{inference_profile_id}"
                if foundation_id := creds.get("AWS_FOUNDATION_MODEL_ID"):
                    data["base_model"] = foundation_id
            elif model_id := creds.get("AWS_MODEL_ID"):
                data["model"] = f"{bedrock_prefix}/{model_id}"
            else:
                raise ProxyException(
                    message="No Bedrock model configured. Set AWS_INFERENCE_PROFILE_ID or AWS_MODEL_ID in your credentials.",
                    type="config_error",
                    param=None,
                    code=400,
                )

        case "custom-model-provider":
            if api_key := creds.get("CUSTOM_MODEL_PROVIDER_API_KEY"):
                data["api_key"] = api_key
            if base_url := creds.get("CUSTOM_MODEL_PROVIDER_BASE_URL"):
                data["api_base"] = base_url
            if model_name := creds.get("CUSTOM_MODEL_PROVIDER_MODEL_NAME"):
                data["model"] = model_name

        case "azure_openai":
            base = creds.get("AZURE_API_BASE")
            version = creds.get("AZURE_API_VERSION")
            deployment = creds.get("AZURE_DEPLOYMENT_NAME")
            if not base or not version or not deployment:
                raise ProxyException(
                    message="Azure OpenAI requires AZURE_API_BASE, AZURE_API_VERSION, and AZURE_DEPLOYMENT_NAME",
                    type="config_error",
                    param=None,
                    code=400,
                )
            if api_key := creds.get("AZURE_API_KEY"):
                data["api_key"] = api_key
            elif ad_token := creds.get("AZURE_AD_TOKEN"):
                data["azure_ad_token"] = ad_token
            else:
                raise ProxyException(
                    message="Azure OpenAI requires AZURE_API_KEY, AZURE_AD_TOKEN, or Azure Entra client credentials (AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET).",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            data["api_base"] = base
            data["api_version"] = version
            data["model"] = f"azure/{deployment}"
            if (azure_model_id := creds.get("AZURE_MODEL_ID")) and (
                azure_model_id != deployment
            ):
                data["base_model"] = f"azure/{azure_model_id}"

        case "azure_ai":
            base = creds.get("AZURE_API_BASE")
            version = creds.get("AZURE_API_VERSION")
            model_name = creds.get("AZURE_AI_MODEL_NAME")
            if not base or not model_name:
                raise ProxyException(
                    message="Azure AI requires AZURE_API_BASE and AZURE_AI_MODEL_NAME",
                    type="config_error",
                    param=None,
                    code=400,
                )
            if api_key := creds.get("AZURE_API_KEY"):
                data["api_key"] = api_key
            elif ad_token := creds.get("AZURE_AD_TOKEN"):
                data["azure_ad_token"] = ad_token
            else:
                raise ProxyException(
                    message="Azure AI requires AZURE_API_KEY, AZURE_AD_TOKEN, or Azure Entra client credentials (AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET).",
                    type="tracecat_llm_provider_auth_failed",
                    param=None,
                    code=401,
                )
            data["api_base"] = base
            if version:
                data["api_version"] = version
            data["model"] = f"azure_ai/{model_name}"

        case _:
            raise ProxyException(
                message=f"Unsupported provider: {provider}",
                type="config_error",
                param=None,
                code=400,
            )
