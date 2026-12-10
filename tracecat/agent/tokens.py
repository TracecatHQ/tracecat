"""JWT tokens for agent runtime authentication.

This module provides token minting and verification for authenticating requests
between the jailed agent runtime and trusted services:

1. MCP Token: For tool execution via the trusted MCP server
2. LLM Token: For LLM API calls via the LLM gateway
3. Agent OTel Token: For sandbox bridge calls to the host OTel relay

These tokens are separate to provide isolation - a compromised MCP execution
path (which runs user code) cannot make arbitrary LLM calls, and vice versa.

Both tokens embed workspace_id so the jailed runtime never sees it directly.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from jwt import PyJWTError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from tracecat import config
from tracecat.agent.mcp.utils import canonical_mcp_tool_name
from tracecat.agent.preset.types import AgentPresetVersionRef
from tracecat.agent.resources.types import ResourceToolGrant
from tracecat.agent.usage.types import LLMUsageAttribution
from tracecat.auth.secrets import get_service_key
from tracecat.identifiers import OrganizationID, UserID, WorkspaceID
from tracecat.registry.constants import ReservedToolNamespace, reserved_tool_namespace
from tracecat.registry.lock.types import RegistryLock
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT

# -----------------------------------------------------------------------------
# MCP Token (for tool execution)
# -----------------------------------------------------------------------------

MCP_TOKEN_ISSUER = "tracecat-agent-executor"
MCP_TOKEN_AUDIENCE = "tracecat-mcp-server"
MCP_TOKEN_SUBJECT = "tracecat-agent-runtime"
MCP_REQUIRED_CLAIMS = (
    "iss",
    "aud",
    "sub",
    "iat",
    "exp",
    "workspace_id",
    "organization_id",
    "allowed_actions",
    "session_id",
)


class UserMCPServerClaim(BaseModel):
    """User MCP server reference in JWT claims.

    Carries only non-secret identifiers. Headers (OAuth bearers, custom
    auth) are resolved fresh by the trusted MCP server at call time via the
    source ``id``.

    The legacy ``url``/``transport``/``headers``/``timeout`` fields are
    kept here so in-flight JWTs and Temporal activity outputs serialized
    before this change still validate on replay. New mint paths set only
    ``(name, id)``; trusted-server code paths use ``id``.
    """

    model_config = ConfigDict(extra="ignore")

    name: str
    """Unique identifier for the server."""
    id: uuid.UUID | None = None
    """UUID of the source ``mcp_integrations`` row. Required on new tokens;
    optional only to support replay of pre-rollout tokens that lack it."""

    # --- Legacy fields kept for replay of in-flight tokens. ---
    # New mint paths leave these unset. Trusted server reads only (name, id).
    url: str | None = None
    """HTTP/SSE endpoint URL."""
    transport: Literal["http", "sse"] = "http"
    """Transport type: 'http' or 'sse'."""
    headers: dict[str, str] = Field(default_factory=dict)
    """Auth headers."""
    timeout: int | None = None
    """Optional request timeout in seconds."""


class InternalToolContext(BaseModel):
    """Context for internal tools (not in registry).

    Internal tools are system-level tools that have direct database access
    but are not part of the registry (not usable in workflows).
    """

    preset_id: uuid.UUID | None = None
    """Agent preset ID for builder tools."""
    entity_type: str | None = None
    """Entity type (e.g., 'agent_preset_builder') to determine which internal tools to expose."""


class MCPTokenClaims(BaseModel):
    """Claims extracted from a verified MCP token.

    Contains minimal identity info needed for action execution.
    The Role is reconstructed on the trusted side in the executor.
    """

    workspace_id: WorkspaceID
    """Workspace UUID for authorization context."""
    user_id: UserID | None = None
    """Optional user ID for audit/traceability."""
    session_id: uuid.UUID
    """Agent session ID for traceability."""
    parent_agent_workflow_id: str | None = None
    """Optional parent durable agent workflow ID for correlation."""
    parent_agent_run_id: str | None = None
    """Optional parent durable agent run ID for correlation."""
    organization_id: OrganizationID
    """Organization UUID for authorization context."""
    environment: str = Field(default=DEFAULT_SECRETS_ENVIRONMENT)
    """Environment used to resolve secrets for registry tool execution."""
    allowed_actions: list[str]
    """Set of allowed action names (e.g., {"tools.slack.post_message", "core.http_request"})."""
    deferred_actions: list[str] = Field(default_factory=list)
    """Registry, user MCP, or internal tools this token lists but never executes.

    The holder can see and propose these tools, but the trusted server refuses
    to run them. The minting service executes approved calls itself with a
    separate token, so approval is enforced even if the holder is compromised.
    Names are stored in canonical form so every spelling of a tool is refused.
    The ambiguous dotted user MCP spelling (``mcp.{server}.{tool}``) is rejected.
    """
    user_mcp_servers: list[UserMCPServerClaim] = Field(default_factory=list)
    """User-defined MCP server configurations for proxying tool calls."""
    allowed_internal_tools: list[str] = Field(default_factory=list)
    """Set of allowed internal tool names (e.g., {"internal.builder.get_preset_summary"})."""
    internal_tool_context: InternalToolContext | None = None
    """Context for internal tools (preset_id, entity_type, etc.)."""
    # Decode must tolerate already-signed legacy tokens. New tokens require this
    # at mint time so registry tool execution stays pinned to compile-time locks.
    tool_tunnels: dict[str, str] = Field(default_factory=dict)
    """Workspace tunnel name by registry action. Calls to these actions run
    through the tunnel and fail if it cannot be used."""
    registry_lock: RegistryLock | None = None
    """Registry lock resolved for this token's registry actions.

    Optional for tokens minted before registry locks were embedded in MCP claims.
    New tokens should always include this claim.
    """
    resource_grants: dict[str, ResourceToolGrant] = Field(default_factory=dict)
    """Generated resource tools by canonical tool name.

    The only authority for resource tools: the trusted server looks a call up
    here by name and runs the grant's action on its pinned resource. Names
    listed in ``deferred_actions`` are listed but refused.
    """
    always_load_actions: list[str] = Field(default_factory=list)
    """Canonical tool names marked with ``anthropic/alwaysLoad`` metadata.

    Used only when tool search is enabled above the non-Anthropic tool-count
    budget so explicitly selected preset tools load eagerly on turn 1.
    """

    @field_validator("deferred_actions", "always_load_actions")
    @classmethod
    def _canonicalize_deferred_actions(cls, names: list[str]) -> list[str]:
        # Execution and metadata checks match tools under their canonical names.
        return list(dict.fromkeys(canonical_mcp_tool_name(name) for name in names))


def mint_mcp_token(
    *,
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    allowed_actions: list[str],
    session_id: uuid.UUID,
    registry_lock: RegistryLock,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    deferred_actions: list[str] | None = None,
    user_id: UserID | None = None,
    parent_agent_workflow_id: str | None = None,
    parent_agent_run_id: str | None = None,
    user_mcp_servers: list[UserMCPServerClaim] | None = None,
    allowed_internal_tools: list[str] | None = None,
    internal_tool_context: InternalToolContext | None = None,
    tool_tunnels: dict[str, str] | None = None,
    resource_grants: dict[str, ResourceToolGrant] | None = None,
    always_load_actions: list[str] | None = None,
    ttl_seconds: int | None = None,
) -> str:
    """Create a signed MCP JWT containing workspace identity and allowed actions.

    This token is minted by the AgentExecutor (trusted) and passed to the
    jailed runtime. The runtime cannot decode or modify it - it's opaque.

    The token contains minimal identity info (workspace_id, organization_id, user_id)
    rather than a full Role object. The Role is reconstructed on the trusted side
    when the token is verified, providing better security isolation.

    Args:
        workspace_id: Workspace UUID for authorization context
        organization_id: Organization UUID for authorization context
        allowed_actions: Set of allowed action names
        session_id: Agent session ID for traceability
        environment: Environment used to resolve registry tool secrets
        registry_lock: Registry lock resolved for this token's registry
            and deferred actions
        deferred_actions: Action names listed for discovery but never
            executable with this token, such as approval-gated tools
        user_id: Optional user ID for audit/traceability
        user_mcp_servers: User-defined MCP server configs for proxying
        allowed_internal_tools: Set of allowed internal tool names
        internal_tool_context: Context for internal tools (preset_id, entity_type)
        tool_tunnels: Workspace tunnel name by registry action
        resource_grants: Generated resource tools by canonical name. These
            names must not also be allowed actions or internal tools.
        always_load_actions: Optional canonical tool names to tag with
            ``anthropic/alwaysLoad`` metadata when listed by the trusted server
        ttl_seconds: Token TTL in seconds (defaults to the agent sandbox timeout
            plus a small buffer so the token outlives one full turn)

    Returns:
        Signed JWT string

    Raises:
        ValueError: If a tool is both deferred and allowed (as an action or
            internal tool), in any spelling of its name, a deferred name
            uses the ambiguous dotted user MCP spelling, or a resource tool
            name is not canonical or is also an allowed action or internal tool
    """
    deferred_actions = deferred_actions or []
    resource_grants = resource_grants or {}
    # Execution authorizes a call only when its canonical name is allowed
    # verbatim, so compare the raw allowed names with canonical deferred ones.
    executable = {*allowed_actions, *(allowed_internal_tools or [])}
    if executable & {canonical_mcp_tool_name(name) for name in deferred_actions}:
        raise ValueError("An MCP tool cannot be both allowed and deferred")
    # Resource tools are authorized only by their grant, never as actions.
    resource = ReservedToolNamespace.RESOURCE
    if any(reserved_tool_namespace(n) == resource for n in executable):
        raise ValueError("Resource tools cannot be allowed actions")
    if any(
        reserved_tool_namespace(name) != resource
        or canonical_mcp_tool_name(name) != name
        for name in resource_grants
    ):
        raise ValueError("Resource tool names must be canonical resource names")
    now = datetime.now(UTC)
    ttl = ttl_seconds or config.TRACECAT__AGENT_SANDBOX_TIMEOUT + 60

    payload: dict[str, Any] = {
        "iss": MCP_TOKEN_ISSUER,
        "aud": MCP_TOKEN_AUDIENCE,
        "sub": MCP_TOKEN_SUBJECT,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
    }
    # Use the claims model as the single serialization path for UUIDs and nested
    # Pydantic values instead of manually encoding each optional claim.
    payload.update(
        MCPTokenClaims(
            workspace_id=workspace_id,
            organization_id=organization_id,
            environment=environment,
            user_id=user_id,
            session_id=session_id,
            parent_agent_workflow_id=parent_agent_workflow_id,
            parent_agent_run_id=parent_agent_run_id,
            allowed_actions=allowed_actions,
            deferred_actions=deferred_actions,
            user_mcp_servers=user_mcp_servers or [],
            allowed_internal_tools=allowed_internal_tools or [],
            internal_tool_context=internal_tool_context,
            tool_tunnels=tool_tunnels or {},
            registry_lock=registry_lock,
            resource_grants=resource_grants,
            always_load_actions=always_load_actions or [],
        ).model_dump(mode="json", exclude_none=True)
    )

    return jwt.encode(payload, get_service_key(), algorithm="HS256")


def verify_mcp_token(token: str) -> MCPTokenClaims:
    """Verify MCP JWT and return extracted claims.

    Args:
        token: The JWT string to verify

    Returns:
        MCPTokenClaims containing workspace identity and allowed_actions

    Raises:
        ValueError: If token is invalid or missing required claims
    """
    try:
        payload = jwt.decode(
            token,
            get_service_key(),
            algorithms=["HS256"],
            audience=MCP_TOKEN_AUDIENCE,
            issuer=MCP_TOKEN_ISSUER,
            options={"require": list(MCP_REQUIRED_CLAIMS)},
        )
    except PyJWTError as exc:
        raise ValueError("Invalid MCP token") from exc

    if payload.get("sub") != MCP_TOKEN_SUBJECT:
        raise ValueError("Invalid MCP token subject")

    try:
        return MCPTokenClaims.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Invalid MCP token claims") from exc


# -----------------------------------------------------------------------------
# LLM Token (for LLM API calls)
# -----------------------------------------------------------------------------

LLM_TOKEN_ISSUER = "tracecat-agent-executor"
LLM_TOKEN_AUDIENCE = "tracecat-llm-gateway"
LLM_TOKEN_SUBJECT = "tracecat-agent-runtime"
LLM_REQUIRED_CLAIMS = (
    "iss",
    "aud",
    "sub",
    "iat",
    "exp",
    "workspace_id",
    "organization_id",
    "session_id",
    "model",
    "provider",
)


class LLMRouteClaim(BaseModel):
    """Immutable model route authorized by an LLM token."""

    model: str
    provider: str
    catalog_id: uuid.UUID | None = None
    base_url: str | None = None
    model_settings: dict[str, Any] = Field(default_factory=dict)
    use_workspace_credentials: bool = False
    agent_preset: AgentPresetVersionRef | None = None
    """A subagent route's preset, which its calls' usage is recorded against."""


class LLMUsageClaim(BaseModel):
    """Who and what a token's LLM calls are recorded against in the usage ledger.

    Optional, so tokens minted by a previous release still verify.
    """

    model_config = ConfigDict(extra="ignore")

    run_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    agent_preset_id: uuid.UUID | None = None
    agent_preset_version_id: uuid.UUID | None = None
    entity_type: str | None = None
    entity_id: uuid.UUID | None = None

    def attribution(
        self,
        *,
        session_id: uuid.UUID,
        workspace_id: WorkspaceID,
        organization_id: OrganizationID,
    ) -> LLMUsageAttribution:
        """The ledger attribution of this token's calls in one session."""
        return LLMUsageAttribution(
            session_id=session_id,
            workspace_id=workspace_id,
            organization_id=organization_id,
            run_id=self.run_id,
            user_id=self.user_id,
            agent_preset_id=self.agent_preset_id,
            agent_preset_version_id=self.agent_preset_version_id,
            entity_type=self.entity_type,
            entity_id=self.entity_id,
        )


class LLMTokenClaims(BaseModel):
    """Claims extracted from a verified LLM token.

    These claims are set by the AgentExecutor when minting the token
    and are immutable - the jailed runtime cannot modify them.

    ``extra="ignore"`` lets tokens minted by a previous release (e.g. with
    the legacy ``use_workspace_credentials`` field) still verify during the
    rollout window, so in-flight sessions don't break on deploy.
    """

    model_config = ConfigDict(extra="ignore")

    # Identity
    workspace_id: WorkspaceID = Field(..., description="Workspace UUID")
    organization_id: OrganizationID = Field(..., description="Organization UUID")
    session_id: uuid.UUID = Field(..., description="Agent session UUID")

    # Model configuration
    model: str = Field(..., description="The model to use for this run")
    provider: str = Field(
        ..., description="The provider for the model (e.g., openai, anthropic, bedrock)"
    )
    catalog_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Catalog row backing this request. When set, the gateway loads "
            "credentials (and the invocation target for cloud/custom "
            "providers) from ``agent_catalog.encrypted_config`` instead of "
            "the legacy ``agent-{provider}-credentials`` secret. Null for "
            "direct-provider platform rows and for legacy-replay tokens."
        ),
    )
    use_workspace_credentials: bool = Field(
        default=False,
        description=(
            "Legacy credential-scope claim for pre-catalog tokens. When true "
            "and catalog_id is null, the gateway resolves workspace provider "
            "credentials during the migration window."
        ),
    )
    base_url: str | None = Field(
        default=None,
        description="Optional provider base URL override from the agent config/preset",
    )

    # Model settings - passed through to LLM provider as-is
    # Supports: temperature, max_tokens, reasoning_effort, etc.
    model_settings: dict[str, Any] = Field(
        default_factory=dict,
        description="Model-specific settings passed through to the LLM provider",
    )

    routes: dict[str, LLMRouteClaim] = Field(default_factory=dict)
    """Optional request-model keyed route map for subagent model isolation."""

    usage: LLMUsageClaim | None = None


def mint_llm_token(
    *,
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    session_id: uuid.UUID,
    model: str,
    provider: str,
    catalog_id: uuid.UUID | None = None,
    base_url: str | None = None,
    model_settings: dict[str, Any] | None = None,
    use_workspace_credentials: bool = False,
    routes: dict[str, LLMRouteClaim] | None = None,
    usage: LLMUsageClaim | None = None,
    ttl_seconds: int | None = None,
) -> str:
    """Create a signed LLM JWT for jailed agent runtime.

    This token is minted by the AgentExecutor (trusted) and passed to the
    jailed runtime. The runtime cannot decode or modify it - it's opaque.

    Args:
        workspace_id: The workspace UUID
        organization_id: The organization UUID
        session_id: The agent session UUID
        model: The model to use for this run
        provider: The provider for the model (e.g., openai, anthropic, bedrock)
        catalog_id: Optional catalog row backing this request. When set, the
            gateway loads credentials from ``agent_catalog.encrypted_config``;
            when ``None`` the gateway falls back to the legacy
            ``agent-{provider}-credentials`` secret lookup.
        base_url: Optional provider base URL override from the agent config/preset
        model_settings: Model-specific settings (temperature, max_tokens,
            reasoning_effort, etc.) passed through to LLM provider
        use_workspace_credentials: Legacy credential scope for no-catalog tokens
        usage: Usage ledger attribution for the token's calls
        ttl_seconds: Token TTL in seconds (defaults to the agent sandbox timeout
            plus a small buffer so the token outlives one full turn)

    Returns:
        Signed JWT string
    """
    now = datetime.now(UTC)
    ttl = ttl_seconds or config.TRACECAT__AGENT_SANDBOX_TIMEOUT + 60

    payload: dict[str, Any] = {
        # Standard JWT claims
        "iss": LLM_TOKEN_ISSUER,
        "aud": LLM_TOKEN_AUDIENCE,
        "sub": LLM_TOKEN_SUBJECT,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        # Identity claims
        "workspace_id": str(workspace_id),
        "organization_id": str(organization_id),
        "session_id": str(session_id),
        # Model configuration
        "model": model,
        "provider": provider,
        "catalog_id": str(catalog_id) if catalog_id is not None else None,
        "base_url": base_url,
        "model_settings": model_settings or {},
        "use_workspace_credentials": use_workspace_credentials,
    }
    if routes:
        payload["routes"] = {
            key: route.model_dump(mode="json") for key, route in routes.items()
        }
    if usage is not None:
        payload["usage"] = usage.model_dump(mode="json")

    return jwt.encode(payload, get_service_key(), algorithm="HS256")


def verify_llm_token(token: str) -> LLMTokenClaims:
    """Verify LLM JWT and return extracted claims.

    Args:
        token: The JWT string to verify

    Returns:
        LLMTokenClaims containing workspace_id, model settings, etc.

    Raises:
        ValueError: If token is invalid, expired, or missing required claims
    """
    if not token:
        raise ValueError("Invalid LLM token")

    try:
        payload = jwt.decode(
            token,
            get_service_key(),
            algorithms=["HS256"],
            audience=LLM_TOKEN_AUDIENCE,
            issuer=LLM_TOKEN_ISSUER,
            options={"require": list(LLM_REQUIRED_CLAIMS)},
        )
    except PyJWTError as exc:
        raise ValueError("Invalid LLM token") from exc

    if payload.get("sub") != LLM_TOKEN_SUBJECT:
        raise ValueError("Invalid LLM token subject")

    try:
        return LLMTokenClaims.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Invalid LLM token claims") from exc


# -----------------------------------------------------------------------------
# Agent OTel Token (for sandbox bridge to host relay)
# -----------------------------------------------------------------------------

AGENT_OTEL_TOKEN_ISSUER = "tracecat-agent-executor"
AGENT_OTEL_TOKEN_AUDIENCE = "tracecat-agent-otel-relay"
AGENT_OTEL_TOKEN_SUBJECT = "tracecat-agent-runtime"
AGENT_OTEL_REQUIRED_CLAIMS = (
    "iss",
    "aud",
    "sub",
    "iat",
    "exp",
    "workspace_id",
    "organization_id",
    "session_id",
)


class AgentOtelTokenClaims(BaseModel):
    """Claims extracted from a verified Agent OTel relay token."""

    workspace_id: WorkspaceID = Field(..., description="Workspace UUID")
    organization_id: OrganizationID = Field(..., description="Organization UUID")
    session_id: uuid.UUID = Field(..., description="Agent session UUID")


def mint_agent_otel_token(
    *,
    workspace_id: WorkspaceID,
    organization_id: OrganizationID,
    session_id: uuid.UUID,
    ttl_seconds: int | None = None,
) -> str:
    """Create a signed JWT for sandbox bridge calls to the host OTel relay.

    The token authorizes only the internal agent OTel bridge-to-relay path. It
    does not grant access to Tracecat APIs or tenant collector credentials.

    Args:
        workspace_id: Workspace UUID for authorization context.
        organization_id: Organization UUID for authorization context.
        session_id: Agent session UUID for relay claim matching.
        ttl_seconds: Token TTL in seconds (defaults to the agent sandbox
            timeout plus a small buffer so the token outlives a full turn).

    Returns:
        Signed JWT string.
    """
    now = datetime.now(UTC)
    ttl = ttl_seconds or config.TRACECAT__AGENT_SANDBOX_TIMEOUT + 60

    payload: dict[str, Any] = {
        "iss": AGENT_OTEL_TOKEN_ISSUER,
        "aud": AGENT_OTEL_TOKEN_AUDIENCE,
        "sub": AGENT_OTEL_TOKEN_SUBJECT,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl)).timestamp()),
        "workspace_id": str(workspace_id),
        "organization_id": str(organization_id),
        "session_id": str(session_id),
    }

    return jwt.encode(payload, get_service_key(), algorithm="HS256")


def verify_agent_otel_token(token: str) -> AgentOtelTokenClaims:
    """Verify an Agent OTel relay JWT and return extracted claims.

    Args:
        token: The JWT string to verify.

    Returns:
        AgentOtelTokenClaims containing the expected tenant/session identity.

    Raises:
        ValueError: If token is invalid, expired, or missing required claims.
    """
    if not token:
        raise ValueError("Invalid Agent OTel token")

    try:
        payload = jwt.decode(
            token,
            get_service_key(),
            algorithms=["HS256"],
            audience=AGENT_OTEL_TOKEN_AUDIENCE,
            issuer=AGENT_OTEL_TOKEN_ISSUER,
            options={"require": list(AGENT_OTEL_REQUIRED_CLAIMS)},
        )
    except PyJWTError as exc:
        raise ValueError("Invalid Agent OTel token") from exc

    if payload.get("sub") != AGENT_OTEL_TOKEN_SUBJECT:
        raise ValueError("Invalid Agent OTel token subject")

    try:
        return AgentOtelTokenClaims.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Invalid Agent OTel token claims") from exc
