"""Service for managing user integrations with external services."""

import asyncio
import random
import re
import secrets
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict, cast
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import httpx
import orjson
import sqlalchemy as sa
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from pydantic import SecretStr
from slugify import slugify
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm.attributes import flag_modified
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import TerminatedError
from temporalio.service import RPCError, RPCStatusCode

from tracecat import config
from tracecat.agent.common.types import MCPHttpServerConfig
from tracecat.agent.mcp.stdio_probe_types import (
    MCP_STDIO_PROBE_TIMEOUT_CAP,
    StdioMCPProbeResult,
    StdioMCPProbeWorkflowInput,
    build_stdio_mcp_probe_workflow_id,
    sanitize_stdio_probe_error,
)
from tracecat.agent.mcp.utils import is_tracecat_registry_server_name
from tracecat.agent.workflows.mcp_probe import StdioMCPProbeWorkflow
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.authz.controls import has_scope, require_scope
from tracecat.contexts import ctx_role, ctx_secret_masks
from tracecat.db.engine import (
    get_async_session_bypass_rls_context_manager,
    get_async_session_context_manager,
)
from tracecat.db.errors import is_unique_violation
from tracecat.db.models import (
    AgentPreset,
    AgentPresetVersionSkill,
    AgentSession,
    MCPIntegration,
    OAuthIntegration,
    OAuthStateDB,
    Skill,
    SkillVersionMcpTool,
    WorkspaceOAuthProvider,
)
from tracecat.dsl.client import get_temporal_client
from tracecat.exceptions import (
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.headers import merge_header_patch
from tracecat.identifiers import UserID
from tracecat.integrations.catalog.loader import (
    get_platform_mcp_catalog_entries,
    get_platform_mcp_catalog_entry_by_provider_id,
    get_platform_mcp_catalog_entry_by_slug,
)
from tracecat.integrations.catalog.resolver import (
    CatalogConnectionError,
    ResolvedCatalogConnection,
    catalog_binding_is_current,
    connect_options,
    resolve_available_catalog_entry,
    resolve_catalog_connection,
)
from tracecat.integrations.catalog.types import PlatformMCPCatalogEntry
from tracecat.integrations.enums import (
    IntegrationStatus,
    MCPAuthType,
    OAuthGrantType,
)
from tracecat.integrations.mcp_headers import (
    require_header_expression_scope,
    resolve_mcp_header_values,
)
from tracecat.integrations.mcp_tunnel import (
    create_mcp_oauth_http_client,
    mcp_oauth_client_transport,
    mcp_oauth_route,
    mcp_oauth_route_pinned,
    mcp_oauth_tunnel,
    mcp_oauth_tunnel_proxy,
    resolve_mcp_tunnel_proxy,
    validate_mcp_tunnel,
)
from tracecat.integrations.mcp_validation import (
    ALLOWED_MCP_COMMANDS,
    MAX_SERVER_NAME_LENGTH,
    MCPConfigurationError,
    MCPConnectionVerificationError,
    MCPValidationError,
    validate_mcp_command_config,
)
from tracecat.integrations.providers import get_provider_class
from tracecat.integrations.providers.base import (
    AuthorizationCodeOAuthProvider,
    BaseOAuthProvider,
    ClientCredentialsOAuthProvider,
    CustomOAuthProviderMixin,
    MCPAuthProvider,
    build_dcr_payload,
    mcp_requested_scopes,
    oauth_authorization_server_metadata_urls,
    validate_oauth_endpoint,
    validate_oauth_endpoint_resolves_public_async,
)
from tracecat.integrations.schemas import (
    CustomOAuthProviderCreate,
    IntegrationOAuthConnect,
    MCPConnectionSpec,
    MCPHeaderPatch,
    MCPHttpIntegrationCreate,
    MCPHttpIntegrationTestConnectionRequest,
    MCPHTTPOAuth2ConnectionSpec,
    MCPIntegrationCreate,
    MCPIntegrationSource,
    MCPIntegrationTestConnectionRequest,
    MCPIntegrationTestConnectionResponse,
    MCPIntegrationUpdate,
    MCPStdioIntegrationCreate,
    MCPStdioIntegrationTestConnectionRequest,
    MCPToolPolicyUpdate,
    MCPToolSummary,
    MCPVerificationStatusRead,
    OAuthTokenState,
    PlatformMCPCatalogState,
    ProviderConfig,
    ProviderKey,
    ProviderMetadata,
    ProviderScopes,
    credential_reauth_required,
    validate_url_credential_values,
)
from tracecat.integrations.types import (
    DCRResponse,
    MCPServerType,
    OAuthServerMetadata,
    TokenResponse,
)
from tracecat.sanitization import sanitize_urls_in_text
from tracecat.secrets.encryption import decrypt_value, encrypt_value, is_set
from tracecat.secrets.masking import SecretMaskCollector
from tracecat.service import BaseWorkspaceService
from tracecat.temporal.fairness import org_priority

MCP_TEST_CONNECTION_TIMEOUT_CAP = 15
"""Maximum seconds an MCP connection verification may take."""

OAUTH_REFRESH_LOCK_NOT_AVAILABLE = "55P03"
OAUTH_REFRESH_RETRY_TIMEOUT_SECONDS = 10.0
OAUTH_REFRESH_RETRY_MIN_SECONDS = 0.025
OAUTH_REFRESH_RETRY_MAX_SECONDS = 0.1


@dataclass(frozen=True)
class PlatformMCPCatalogConnectResult:
    """Result of connecting a platform MCP catalog entry."""

    mcp_integration: MCPIntegration | None = None
    oauth_connect: IntegrationOAuthConnect | None = None
    # True when this request created the MCP row. A failed connect-time
    # verification may delete the row only in that case; pre-existing rows
    # returned by idempotent connects must survive transient failures.
    created: bool = False


@dataclass(frozen=True)
class MCPIntegrationWithState:
    """Workspace MCP row with computed connection state."""

    integration: MCPIntegration
    state: PlatformMCPCatalogState


@dataclass(frozen=True)
class MCPOAuthConnectionState:
    """OAuth credential fields needed to derive an MCP connection state."""

    token_state: OAuthTokenState
    grant_type: OAuthGrantType


class InsecureOAuthEndpointError(ValueError):
    """Raised when OAuth endpoints are not secured with HTTPS."""


class ProviderConfigurationRequiredError(ValueError):
    """Raised when an OAuth provider must be configured before connection."""


class IntegrationConflictError(TracecatConflictError):
    """Raised when a concurrent write already created the integration resource."""


class OAuthRefreshBusyError(RuntimeError):
    """Raised when an OAuth integration stays locked past the retry deadline."""


@dataclass(frozen=True)
class MCPOAuthDiscoveryEndpoints:
    """Discovered OAuth metadata for a generic MCP resource server."""

    authorization_endpoint: str
    token_endpoint: str
    token_methods: list[str]
    registration_endpoint: str | None
    resource: str
    scopes_supported: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MCPOAuthRegistrationResult:
    """Dynamic client registration result for a generic MCP resource server."""

    client_id: str
    client_secret: str | None
    auth_method: str | None
    # RFC 7591 scope echo (AS-registered whitelist); None = no echo / not from DCR.
    registered_scopes: list[str] | None = None


@dataclass(frozen=True)
class MCPOAuthCallbackState:
    """Custom MCP OAuth callback data stored in the short-lived state row."""

    code_verifier: str | None
    token_auth_method: str | None


class _AuthorizeUrlKwargs(TypedDict, total=False):
    scope: str


_CUSTOM_MCP_OAUTH_PROVIDER_PREFIX = "custom_mcp_"
# Some servers reserve their own name, so DCR identifies the client as Tracecat.
_MCP_OAUTH_DCR_CLIENT_NAME = "Tracecat"
_TUNNELED_MCP_OAUTH_PROVIDER_ERROR = (
    "MCP servers behind a tunnel must be authorized through their own OAuth "
    "flow. Reconnect the server instead of reusing an existing OAuth connection."
)
_MCP_TOKEN_AUTH_METHODS: frozenset[str] = frozenset(
    {"client_secret_basic", "client_secret_post", "none"}
)
_CATALOG_PLACEHOLDER_RE = re.compile(
    r"(\{[A-Za-z_][A-Za-z0-9_]*\}|<[A-Za-z_][A-Za-z0-9_-]*>)"
)
# Authorize-request parameters the service owns; catalog-pinned extras
# (``oauth_authorize_params``) may never override them.
_RESERVED_MCP_AUTHORIZE_PARAMS: frozenset[str] = frozenset(
    {
        "client_id",
        "redirect_uri",
        "response_type",
        "state",
        "scope",
        "resource",
        "code_challenge",
        "code_challenge_method",
        # Named parameters of authlib's create_authorization_url(); a pinned
        # code_verifier would replace the S256 challenge computed here.
        "code_verifier",
        "url",
    }
)


class IntegrationService(BaseWorkspaceService):
    """Service for managing user integrations."""

    service_name = "integrations"

    async def _commit_integration(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if not is_unique_violation(
                exc,
                "uq_oauth_integration_workspace_provider_user_flow",
                "uq_oauth_provider_workspace_provider_grant_type",
                "uq_mcp_integration_workspace_slug",
            ):
                raise
            raise IntegrationConflictError(
                "Integration resource already exists"
            ) from exc

    @staticmethod
    def _escape_like_pattern(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")

    @staticmethod
    def _validate_https_endpoint(
        endpoint: str | None, *, field_name: str
    ) -> str | None:
        """Ensure OAuth endpoints use HTTPS before persistence or use."""
        if endpoint is None:
            return None
        parsed = urlparse(endpoint)
        if parsed.scheme.lower() != "https":
            raise InsecureOAuthEndpointError(f"{field_name} must use HTTPS: {endpoint}")
        if not parsed.netloc:
            raise InsecureOAuthEndpointError(
                f"{field_name} must include a hostname: {endpoint}"
            )
        return endpoint

    @staticmethod
    def _normalize_scopes(scopes: list[str] | None) -> list[str]:
        """Normalize scopes by trimming whitespace and removing duplicates."""
        if not scopes:
            return []
        normalized: list[str] = []
        for scope in scopes:
            value = scope.strip()
            if value and value not in normalized:
                normalized.append(value)
        return normalized

    @staticmethod
    def validate_stdio_server_config(
        *,
        command: str | None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Validate stdio server command configuration before persistence."""
        normalized_command = command.strip() if command else ""
        if not normalized_command:
            raise ValueError("stdio_command is required for stdio-type servers")
        try:
            validate_mcp_command_config(
                command=normalized_command,
                args=args,
                env=env,
            )
        except MCPValidationError as exc:
            raise ValueError(str(exc)) from exc

    @staticmethod
    def _normalize_stdio_command(command: str | None) -> str | None:
        """Return the stored form of a stdio command for equality checks."""
        if command is None:
            return None
        stripped = command.strip()
        return stripped or None

    @staticmethod
    def _normalize_stdio_args(args: Sequence[str] | None) -> list[str]:
        """Return the stored-equivalent form of stdio args."""
        return list(args or [])

    @staticmethod
    def _normalize_mcp_timeout(timeout: int | None) -> int:
        """Return the effective MCP timeout; stored null means the UI default."""
        return timeout or 30

    @classmethod
    def _stdio_connection_values_changed(
        cls,
        *,
        existing: MCPIntegration,
        target_command: str | None,
        target_args: Sequence[str] | None,
        target_timeout: int | None,
        stdio_env_was_provided: bool,
    ) -> bool:
        """Whether the persisted stdio process configuration would change."""
        if stdio_env_was_provided:
            return True
        return (
            cls._normalize_stdio_command(existing.stdio_command)
            != cls._normalize_stdio_command(target_command)
            or cls._normalize_stdio_args(existing.stdio_args)
            != cls._normalize_stdio_args(target_args)
            or cls._normalize_mcp_timeout(existing.timeout)
            != cls._normalize_mcp_timeout(target_timeout)
        )

    @staticmethod
    def _exception_chain_contains(
        exc: BaseException, target_type: type[BaseException]
    ) -> bool:
        """Return whether ``exc`` or a nested Temporal cause has ``target_type``."""
        current: BaseException | None = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            if isinstance(current, target_type):
                return True
            seen.add(id(current))
            next_exc = getattr(current, "cause", None) or current.__cause__
            current = next_exc if isinstance(next_exc, BaseException) else None
        return False

    @staticmethod
    def _merge_mcp_tool_summaries(
        discovered_tools: Sequence[MCPToolSummary],
        stored_tools: list[dict[str, Any]] | None,
        *,
        mcp_integration_id: object | None = None,
    ) -> list[MCPToolSummary]:
        """Merge fresh discovery into stored tool policy.

        Discovery owns the tool name, description, and availability status.
        Stored rows own user policy fields (enabled and requires_approval).
        Tools that disappeared remain in the snapshot as disabled-by-status
        entries so the UI can show what changed without silently losing policy.
        """
        stored = (
            MCPToolSummary.validate_stored(
                stored_tools, mcp_integration_id=mcp_integration_id
            )
            or []
        )
        stored_by_name = {tool.name: tool for tool in stored}
        merged: list[MCPToolSummary] = []
        discovered_names: set[str] = set()

        for discovered in discovered_tools:
            previous = stored_by_name.get(discovered.name)
            merged.append(
                MCPToolSummary(
                    name=discovered.name,
                    description=discovered.description,
                    enabled=previous.enabled if previous is not None else True,
                    requires_approval=previous.requires_approval
                    if previous is not None
                    else False,
                    status="available",
                    input_schema=discovered.input_schema,
                )
            )
            discovered_names.add(discovered.name)

        for previous in stored:
            if previous.name not in discovered_names:
                merged.append(previous.model_copy(update={"status": "missing"}))

        return merged

    async def _provider_identifier_taken(
        self, provider_id: str, grant_type: OAuthGrantType
    ) -> bool:
        """Check whether a provider identifier conflicts with existing providers."""
        if get_provider_class(ProviderKey(id=provider_id, grant_type=grant_type)):
            return True

        statement = select(WorkspaceOAuthProvider).where(
            WorkspaceOAuthProvider.workspace_id == self.workspace_id,
            WorkspaceOAuthProvider.provider_id == provider_id,
            WorkspaceOAuthProvider.grant_type == grant_type,
        )
        result = await self.session.execute(statement)
        return result.scalars().first() is not None

    async def _generate_custom_provider_id(
        self,
        *,
        name: str,
        requested_id: str | None,
        grant_type: OAuthGrantType,
        allow_reserved_id: bool = False,
    ) -> str:
        """Generate a unique provider identifier for a custom provider."""
        base_source = requested_id or name
        slug = slugify(base_source, separator="_") or uuid4().hex
        if not slug.startswith("custom_"):
            slug = f"custom_{slug}"
        if not allow_reserved_id and slug.startswith(_CUSTOM_MCP_OAUTH_PROVIDER_PREFIX):
            # The MCP OAuth discovery pipeline owns the ``custom_mcp_`` id
            # namespace (callback, refresh, and delete branch on it), so a
            # regular custom provider must never land in it.
            if requested_id is not None:
                raise ValueError(
                    f"Provider IDs starting with "
                    f"'{_CUSTOM_MCP_OAUTH_PROVIDER_PREFIX}' are reserved"
                )
            slug = f"custom_oauth_{slug.removeprefix('custom_')}"

        candidate = slug
        suffix = 1
        while await self._provider_identifier_taken(candidate, grant_type):
            candidate = f"{slug}_{suffix}"
            suffix += 1
        return candidate

    async def list_custom_providers(self) -> Sequence[WorkspaceOAuthProvider]:
        """List all custom OAuth providers for the current workspace."""
        statement = select(WorkspaceOAuthProvider).where(
            WorkspaceOAuthProvider.workspace_id == self.workspace_id
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def get_custom_provider(
        self, *, provider_key: ProviderKey
    ) -> WorkspaceOAuthProvider | None:
        """Fetch a custom provider definition for the workspace."""
        statement = select(WorkspaceOAuthProvider).where(
            WorkspaceOAuthProvider.workspace_id == self.workspace_id,
            WorkspaceOAuthProvider.provider_id == provider_key.id,
            WorkspaceOAuthProvider.grant_type == provider_key.grant_type,
        )
        result = await self.session.execute(statement)
        return result.scalars().first()

    @staticmethod
    def _build_custom_provider_class(
        provider: WorkspaceOAuthProvider,
    ) -> type[BaseOAuthProvider]:
        """Construct a dynamic provider class for a custom provider definition."""
        base_cls: type[BaseOAuthProvider]
        if provider.grant_type == OAuthGrantType.AUTHORIZATION_CODE:
            base_cls = AuthorizationCodeOAuthProvider
        else:
            base_cls = ClientCredentialsOAuthProvider

        metadata = ProviderMetadata(
            id=provider.provider_id,
            name=provider.name,
            description=provider.description
            or f"Custom provider {provider.provider_id}",
            logo_url=None,
            setup_instructions=None,
            requires_config=True,
            enabled=True,
            api_docs_url=None,
            setup_guide_url=None,
            troubleshooting_url=None,
        )

        provider_scopes = ProviderScopes(default=list(provider.scopes or []))

        attrs = {
            "__module__": __name__,
            "id": provider.provider_id,
            "metadata": metadata,
            "scopes": provider_scopes,
            "default_authorization_endpoint": provider.authorization_endpoint,
            "default_token_endpoint": provider.token_endpoint,
            "authorization_endpoint_help": None,
            "token_endpoint_help": None,
        }

        class_name = f"CustomProvider_{provider.id.hex}"
        return cast(
            type[BaseOAuthProvider],
            type(class_name, (CustomOAuthProviderMixin, base_cls), attrs),
        )

    async def resolve_provider_impl(
        self, *, provider_key: ProviderKey
    ) -> type[BaseOAuthProvider] | None:
        """Resolve a provider implementation from registry or workspace custom providers."""
        provider_impl = get_provider_class(provider_key)
        if provider_impl is not None:
            return provider_impl

        custom_provider = await self.get_custom_provider(provider_key=provider_key)
        if custom_provider is None:
            return None
        return self._build_custom_provider_class(custom_provider)

    @require_scope("integration:create")
    async def create_custom_provider(
        self,
        *,
        params: CustomOAuthProviderCreate,
        allow_reserved_id: bool = False,
    ) -> WorkspaceOAuthProvider:
        """Create a new custom OAuth provider for the workspace."""
        provider_id = await self._generate_custom_provider_id(
            name=params.name,
            requested_id=params.provider_id,
            grant_type=params.grant_type,
            allow_reserved_id=allow_reserved_id,
        )
        authorization_endpoint = self._validate_https_endpoint(
            params.authorization_endpoint, field_name="authorization_endpoint"
        )
        token_endpoint = self._validate_https_endpoint(
            params.token_endpoint, field_name="token_endpoint"
        )
        scopes = self._normalize_scopes(params.scopes)

        provider = WorkspaceOAuthProvider(
            workspace_id=self.workspace_id,
            provider_id=provider_id,
            name=params.name.strip(),
            description=params.description,
            grant_type=params.grant_type,
            authorization_endpoint=authorization_endpoint
            or params.authorization_endpoint,
            token_endpoint=token_endpoint or params.token_endpoint,
            scopes=scopes,
        )

        self.session.add(provider)
        await self._commit_integration()
        await self.session.refresh(provider)

        await self.store_provider_config(
            provider_key=ProviderKey(id=provider_id, grant_type=params.grant_type),
            client_id=params.client_id,
            client_secret=params.client_secret,
            authorization_endpoint=provider.authorization_endpoint,
            token_endpoint=provider.token_endpoint,
            requested_scopes=scopes,
        )

        self.logger.info(
            "Created custom OAuth provider",
            provider_id=provider_id,
            grant_type=params.grant_type,
        )

        return provider

    @require_scope("integration:delete")
    async def delete_custom_provider(self, *, provider_key: ProviderKey) -> bool:
        """Delete a custom OAuth provider definition."""
        custom_provider = await self.get_custom_provider(provider_key=provider_key)
        if custom_provider is None:
            return False

        await self.session.delete(custom_provider)
        await self.session.commit()

        self.logger.info(
            "Deleted custom OAuth provider",
            provider_id=provider_key.id,
            grant_type=provider_key.grant_type,
            workspace_id=self.workspace_id,
        )
        return True

    _encryption_key: str

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._encryption_key = get_db_encryption_key()

    async def get_integration(
        self,
        *,
        provider_key: ProviderKey,
        user_id: UserID | None = None,
    ) -> OAuthIntegration | None:
        """Get a user's integration for a specific provider."""

        statement = select(OAuthIntegration).where(
            OAuthIntegration.workspace_id == self.workspace_id,
            OAuthIntegration.provider_id == provider_key.id,
            OAuthIntegration.grant_type == provider_key.grant_type,
        )
        if user_id is not None:
            statement = statement.where(OAuthIntegration.user_id == user_id)
        result = await self.session.execute(statement)
        return result.scalars().first()

    async def list_integrations(
        self, *, provider_keys: set[ProviderKey] | None = None
    ) -> Sequence[OAuthIntegration]:
        """List all integrations for a workspace, optionally filtered by providers."""
        statement = select(OAuthIntegration).where(
            OAuthIntegration.workspace_id == self.workspace_id
        )
        if provider_keys:
            # Create conditions for each provider (provider_id + grant_type combination)
            provider_conditions = [
                and_(
                    OAuthIntegration.provider_id == provider.id,
                    OAuthIntegration.grant_type == provider.grant_type,
                )
                for provider in provider_keys
            ]
            statement = statement.where(or_(*provider_conditions))
        result = await self.session.execute(statement)
        return result.scalars().all()

    @require_scope("integration:create", "integration:update", require_all=False)
    async def start_authorization_code_connect(
        self,
        *,
        provider_key: ProviderKey,
        provider_impl: type[AuthorizationCodeOAuthProvider],
    ) -> IntegrationOAuthConnect:
        """Initiate an authorization-code OAuth connection for a provider."""
        if self.workspace_id is None or self.role.user_id is None:
            raise ValueError("Workspace and user ID is required")

        integration = await self.get_integration(provider_key=provider_key)
        provider_config = (
            self.get_provider_config(
                integration=integration,
                provider_impl=provider_impl,
                default_scopes=provider_impl.scopes.default,
            )
            if integration
            else None
        )

        if provider_impl.metadata.requires_config:
            if integration is None or provider_config is None:
                raise ProviderConfigurationRequiredError(
                    "Provider is not configured for this workspace"
                )
            provider = await provider_impl.instantiate(config=provider_config)
        else:
            provider = await provider_impl.instantiate(config=provider_config)
            if (integration is None or provider_config is None) and provider.client_id:
                await self.store_provider_config(
                    provider_key=provider_key,
                    client_id=provider.client_id,
                    client_secret=SecretStr(provider.client_secret)
                    if provider.client_secret
                    else None,
                    authorization_endpoint=provider.authorization_endpoint,
                    token_endpoint=provider.token_endpoint,
                    requested_scopes=provider.requested_scopes,
                )

        # Clean up expired state entries globally before creating a new one.
        async with get_async_session_bypass_rls_context_manager() as bypass_session:
            await bypass_session.execute(
                delete(OAuthStateDB).where(OAuthStateDB.expires_at < datetime.now(UTC))
            )
            await bypass_session.commit()

        state_id = uuid.uuid4()
        expires_at = datetime.now(UTC) + timedelta(minutes=10)
        oauth_state = OAuthStateDB(
            state=state_id,
            workspace_id=self.workspace_id,
            user_id=self.role.user_id,
            provider_id=provider_key.id,
            expires_at=expires_at,
        )
        self.session.add(oauth_state)
        await self.session.commit()

        auth_url, code_verifier = await provider.get_authorization_url(str(state_id))
        if code_verifier:
            oauth_state.code_verifier = code_verifier
            await self.session.commit()

        self.logger.info(
            "Generated authorization URL",
            provider=provider.id,
            has_code_verifier=code_verifier is not None,
        )
        return IntegrationOAuthConnect(auth_url=auth_url, provider_id=provider.id)

    # ------------------------------------------------------------------------
    # Generic MCP OAuth (BYO / catalog) with dynamic client registration.
    #
    # Flow, top to bottom: discover endpoints from the server's .well-known
    # metadata -> dynamically register a client (DCR) -> create a custom OAuth
    # provider -> start the authorization redirect -> complete the callback ->
    # refresh tokens. The private helpers above each public method support that
    # pipeline; "custom_mcp_" provider IDs identify integrations it owns.
    # ------------------------------------------------------------------------

    @staticmethod
    def _is_custom_mcp_oauth_provider(provider_id: str) -> bool:
        return provider_id.startswith(_CUSTOM_MCP_OAUTH_PROVIDER_PREFIX)

    @staticmethod
    def _mcp_resource_base_url(server_uri: str) -> str:
        parsed = urlparse(server_uri)
        if parsed.scheme.lower() != "https":
            raise ValueError("MCP OAuth discovery requires an HTTPS server URI")
        if not parsed.netloc:
            raise ValueError("MCP server URI is missing a hostname")
        return f"https://{parsed.netloc}"

    @staticmethod
    def _mcp_resource_uri(server_uri: str) -> str:
        parsed = urlparse(server_uri.strip())
        if parsed.scheme.lower() != "https":
            raise ValueError("MCP OAuth discovery requires an HTTPS server URI")
        if not parsed.hostname:
            raise ValueError("MCP server URI is missing a hostname")
        if parsed.fragment:
            raise ValueError("MCP OAuth resource URI cannot include a fragment")

        host = parsed.hostname.lower()
        # ``urlparse`` strips the brackets from IPv6 literals; restore them so
        # the rebuilt netloc stays a valid authority (e.g. ``[::1]:443``).
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        path = parsed.path if parsed.path else ""
        return urlunparse(("https", netloc, path, "", parsed.query, ""))

    @staticmethod
    def _mcp_oauth_metadata_urls(server_uri: str) -> list[str]:
        parsed = urlparse(server_uri)
        base_url = IntegrationService._mcp_resource_base_url(server_uri)
        urls: list[str] = []
        if parsed.path and parsed.path != "/":
            urls.append(f"{base_url}/.well-known/oauth-protected-resource{parsed.path}")
        urls.append(f"{base_url}/.well-known/oauth-protected-resource")
        urls.append(f"{base_url}/.well-known/oauth-authorization-server")
        return urls

    @classmethod
    def _catalog_pinned_oauth_endpoints(
        cls,
        catalog_spec: MCPConnectionSpec,
        *,
        server_uri: str,
        oauth_resource: str | None,
        allowed_endpoint_hosts: frozenset[str],
    ) -> MCPOAuthDiscoveryEndpoints | None:
        """Use a catalog row's pinned OAuth endpoints instead of discovery.

        Rows pin endpoints precisely when the MCP server does not advertise
        usable RFC 8414 metadata, so discovery would fail. DCR is unavailable
        on this path; such rows supply OAuth client credentials.

        Pinned endpoints belong to the vendor deployment at the row's own
        ``server_uri``. A row that also lets the user supply the URI (a
        self-hosted or regional deployment) falls back to discovery from the
        user's host as soon as that URI differs from the row's default.
        Templated row URIs carry no default and keep their pins.
        """
        if not isinstance(catalog_spec, MCPHTTPOAuth2ConnectionSpec):
            return None
        authorization_endpoint = catalog_spec.oauth_authorization_endpoint
        token_endpoint = catalog_spec.oauth_token_endpoint
        if not authorization_endpoint or not token_endpoint:
            return None
        default_uri = catalog_spec.server_uri
        if (
            default_uri
            and not _CATALOG_PLACEHOLDER_RE.search(default_uri)
            and server_uri != default_uri
        ):
            return None
        return MCPOAuthDiscoveryEndpoints(
            authorization_endpoint=cls._validate_mcp_oauth_endpoint(
                authorization_endpoint, allowed_hosts=allowed_endpoint_hosts
            ),
            token_endpoint=cls._validate_mcp_oauth_endpoint(
                token_endpoint, allowed_hosts=allowed_endpoint_hosts
            ),
            token_methods=[],
            registration_endpoint=None,
            resource=cls._mcp_resource_uri(oauth_resource or server_uri),
        )

    @staticmethod
    def _validate_mcp_oauth_endpoint(
        endpoint: str,
        *,
        base_domain: str | None = None,
        allowed_hosts: frozenset[str] = frozenset(),
    ) -> str:
        """Validate a generic MCP OAuth endpoint discovered from metadata.

        Generic BYO/catalog DCR follows the trust chain from the user-supplied
        MCP server URI to protected-resource or authorization-server metadata.
        Endpoint hosts must match the metadata host that advertised them,
        except for exact hosts of OAuth endpoints pinned on the repo-owned
        catalog row (still SSRF-validated).
        """
        hostname = urlparse(endpoint).hostname
        if not hostname:
            raise InsecureOAuthEndpointError(
                f"oauth_endpoint must include a hostname: {endpoint}"
            )
        allow_private_hosts = mcp_oauth_tunnel_proxy() is not None
        if hostname in allowed_hosts:
            validate_oauth_endpoint(endpoint, allow_private_hosts=allow_private_hosts)
            return endpoint
        validate_oauth_endpoint(
            endpoint, base_domain=base_domain, allow_private_hosts=allow_private_hosts
        )
        return endpoint

    @staticmethod
    def _select_mcp_registration_auth_method(methods: list[str]) -> str | None:
        if "client_secret_post" in methods:
            return "client_secret_post"
        if "client_secret_basic" in methods:
            return "client_secret_basic"
        if "none" in methods:
            return "none"
        return None

    @staticmethod
    def _select_mcp_token_auth_method(
        *, methods: list[str], client_secret: str | None
    ) -> str | None:
        if client_secret:
            for method in ("client_secret_post", "client_secret_basic"):
                if method in methods:
                    return method
            return "client_secret_basic"
        if "none" in methods:
            return "none"
        return None

    @staticmethod
    def _normalize_mcp_token_auth_method(method: str | None) -> str | None:
        if method in _MCP_TOKEN_AUTH_METHODS:
            return method
        return None

    @classmethod
    def _mcp_token_auth_method(
        cls,
        *,
        methods: list[str],
        client_secret: str | None,
        registered_auth_method: str | None = None,
    ) -> str | None:
        return cls._normalize_mcp_token_auth_method(
            registered_auth_method
        ) or cls._select_mcp_token_auth_method(
            methods=methods,
            client_secret=client_secret,
        )

    @classmethod
    def _encode_mcp_oauth_callback_state(
        cls,
        *,
        code_verifier: str,
        token_auth_method: str | None,
    ) -> str:
        token_auth_method = cls._normalize_mcp_token_auth_method(token_auth_method)
        if token_auth_method is None:
            return code_verifier
        return orjson.dumps(
            {
                "code_verifier": code_verifier,
                "token_endpoint_auth_method": token_auth_method,
            }
        ).decode("utf-8")

    @classmethod
    def _decode_mcp_oauth_callback_state(
        cls,
        value: str | None,
    ) -> MCPOAuthCallbackState:
        if not value:
            return MCPOAuthCallbackState(code_verifier=None, token_auth_method=None)
        if not value.lstrip().startswith("{"):
            return MCPOAuthCallbackState(code_verifier=value, token_auth_method=None)
        try:
            parsed = orjson.loads(value)
        except orjson.JSONDecodeError:
            return MCPOAuthCallbackState(code_verifier=value, token_auth_method=None)
        if not isinstance(parsed, dict):
            return MCPOAuthCallbackState(code_verifier=value, token_auth_method=None)

        raw_code_verifier = parsed.get("code_verifier")
        code_verifier = (
            raw_code_verifier
            if isinstance(raw_code_verifier, str) and raw_code_verifier
            else None
        )
        raw_auth_method = parsed.get("token_endpoint_auth_method")
        token_auth_method = cls._normalize_mcp_token_auth_method(
            raw_auth_method if isinstance(raw_auth_method, str) else None
        )
        return MCPOAuthCallbackState(
            code_verifier=code_verifier,
            token_auth_method=token_auth_method,
        )

    @staticmethod
    def _mcp_oauth_redirect_uri() -> str:
        """The single OAuth callback URL all MCP discovery flows redirect to.

        Read from config at call time (not import time) so test/env overrides of
        ``TRACECAT__PUBLIC_APP_URL`` take effect.
        """
        return f"{config.TRACECAT__PUBLIC_APP_URL}/integrations/callback"

    @classmethod
    def _build_mcp_oauth_client(
        cls,
        *,
        client_id: str,
        client_secret: str | None,
        token_auth_method: str | None,
        with_redirect: bool = True,
        with_response_type: bool = False,
    ) -> AsyncOAuth2Client:
        """Construct the authlib client shared by MCP authorize/callback/refresh.

        The three flows differ only in a couple of kwargs: authorization needs a
        ``response_type``, refresh needs no redirect URI, and the token endpoint
        auth method is only set when discovery advertised one.
        """
        client_kwargs: dict[str, Any] = {
            "client_id": client_id,
            "client_secret": client_secret,
        }
        if with_redirect:
            # Authorize/callback are PKCE flows; refresh carries neither.
            client_kwargs["redirect_uri"] = cls._mcp_oauth_redirect_uri()
            client_kwargs["code_challenge_method"] = "S256"
        if with_response_type:
            client_kwargs["response_type"] = "code"
        if token_auth_method:
            client_kwargs["token_endpoint_auth_method"] = token_auth_method
        client_kwargs.update(mcp_oauth_client_transport())
        return AsyncOAuth2Client(**client_kwargs)

    @staticmethod
    async def _validate_mcp_oauth_endpoint_reachable(url: str) -> None:
        if mcp_oauth_tunnel_proxy() is not None:
            # Private hosts are expected; the tunnel's allowed targets decide reach.
            validate_oauth_endpoint(url, allow_private_hosts=True)
            return
        await validate_oauth_endpoint_resolves_public_async(url)

    async def _validate_mcp_tunnel(self, tunnel_id: uuid.UUID, server_uri: str) -> None:
        await validate_mcp_tunnel(
            self.session,
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            tunnel_id=tunnel_id,
            server_uri=server_uri,
        )

    async def _validate_mcp_oauth_connection_route(
        self,
        oauth_integration_id: uuid.UUID | None,
        tunnel_id: uuid.UUID | None,
        *,
        exclude_mcp_integration_id: uuid.UUID | None = None,
    ) -> None:
        """Check an MCP server's OAuth connection can be refreshed on its route.

        Raises:
            ValueError: If a tunneled server reuses an OAuth connection made
                outside the MCP OAuth flow (only that flow routes its token calls
                through the tunnel), or if MCP servers sharing the connection
                would use different tunnels (a refresh can serve only one route).
        """
        if oauth_integration_id is None:
            return
        if tunnel_id is not None:
            oauth_integration = await self.session.get(
                OAuthIntegration, oauth_integration_id
            )
            if oauth_integration is not None and not self._is_custom_mcp_oauth_provider(
                oauth_integration.provider_id
            ):
                raise ValueError(_TUNNELED_MCP_OAUTH_PROVIDER_ERROR)
        other_routes = select(MCPIntegration.id).where(
            MCPIntegration.workspace_id == self.workspace_id,
            MCPIntegration.oauth_integration_id == oauth_integration_id,
            MCPIntegration.tunnel_id.is_distinct_from(tunnel_id),
        )
        if exclude_mcp_integration_id is not None:
            other_routes = other_routes.where(
                MCPIntegration.id != exclude_mcp_integration_id
            )
        if await self.session.scalar(other_routes.limit(1)) is not None:
            raise ValueError(
                "MCP integrations that share an OAuth connection must use the "
                "same tunnel"
            )

    def _mcp_oauth_tunnel(
        self, mcp_integration: MCPIntegration | None
    ) -> AbstractAsyncContextManager[None]:
        return mcp_oauth_tunnel(
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            tunnel_id=mcp_integration.tunnel_id if mcp_integration else None,
            subject=f"mcp_integration:{mcp_integration.id if mcp_integration else ''}",
        )

    async def _fetch_oauth_json(self, url: str) -> OAuthServerMetadata | None:
        await self._validate_mcp_oauth_endpoint_reachable(url)
        async with create_mcp_oauth_http_client() as client:
            response = await client.get(url, timeout=10.0)
        # Some hosts redirect unknown root .well-known paths to their web app.
        if response.status_code == 404 or response.is_redirect:
            return None
        response.raise_for_status()
        return OAuthServerMetadata.from_json(response.json())

    async def _discover_mcp_oauth_endpoints(
        self,
        *,
        server_uri: str,
        oauth_resource: str | None = None,
        allowed_endpoint_hosts: frozenset[str] = frozenset(),
    ) -> MCPOAuthDiscoveryEndpoints:
        resource_uri = self._mcp_resource_uri(oauth_resource or server_uri)
        resource_host = urlparse(resource_uri).hostname
        if resource_host is None:
            raise ValueError("MCP server URI is missing a hostname")

        # Two-tier OAuth discovery (RFC 9728 + RFC 8414): try the server's own
        # .well-known metadata in order. If a document names authorization
        # server(s), probe those issuer URLs before falling back to root
        # .well-known paths (some hosts return 503 on root paths once
        # path-scoped metadata succeeds), and fall through to root fallbacks if
        # none of the advertised issuer URLs yield usable metadata.
        direct_metadata: OAuthServerMetadata | None = None
        direct_metadata_host: str | None = None
        last_http_error: httpx.HTTPStatusError | None = None
        for metadata_url in self._mcp_oauth_metadata_urls(server_uri):
            try:
                metadata = await self._fetch_oauth_json(metadata_url)
            except httpx.HTTPStatusError as exc:
                last_http_error = exc
                continue
            if not metadata:
                continue
            # Metadata may override the canonical resource identifier we send as
            # the OAuth `resource` parameter; re-validate it before trusting it.
            if metadata.resource and oauth_resource is None:
                resource_uri = self._mcp_resource_uri(metadata.resource)
            if metadata.is_complete:
                direct_metadata = metadata
                direct_metadata_host = urlparse(metadata_url).hostname
                break
            for issuer in metadata.authorization_servers:
                for issuer_metadata_url in oauth_authorization_server_metadata_urls(
                    issuer
                ):
                    try:
                        issuer_metadata = await self._fetch_oauth_json(
                            issuer_metadata_url
                        )
                    except httpx.HTTPStatusError as exc:
                        last_http_error = exc
                        continue
                    if issuer_metadata and issuer_metadata.is_complete:
                        direct_metadata = issuer_metadata
                        direct_metadata_host = urlparse(issuer_metadata_url).hostname
                        break
                if direct_metadata is not None:
                    break
            if direct_metadata is not None:
                break

        if direct_metadata is None and last_http_error is not None:
            raise last_http_error

        if direct_metadata is None:
            raise ValueError(f"Could not discover OAuth endpoints from {server_uri}")

        authorization_endpoint = direct_metadata.authorization_endpoint
        token_endpoint = direct_metadata.token_endpoint
        if authorization_endpoint is None or token_endpoint is None:
            raise ValueError(f"OAuth metadata from {server_uri} is missing endpoints")

        token_methods = direct_metadata.token_endpoint_auth_methods_supported
        registration_endpoint = direct_metadata.registration_endpoint

        return MCPOAuthDiscoveryEndpoints(
            authorization_endpoint=self._validate_mcp_oauth_endpoint(
                authorization_endpoint,
                base_domain=direct_metadata_host,
                allowed_hosts=allowed_endpoint_hosts,
            ),
            token_endpoint=self._validate_mcp_oauth_endpoint(
                token_endpoint,
                base_domain=direct_metadata_host,
                allowed_hosts=allowed_endpoint_hosts,
            ),
            token_methods=token_methods,
            registration_endpoint=self._validate_mcp_oauth_endpoint(
                registration_endpoint,
                base_domain=direct_metadata_host,
                allowed_hosts=allowed_endpoint_hosts,
            )
            if registration_endpoint
            else None,
            resource=resource_uri,
            scopes_supported=direct_metadata.scopes_supported,
        )

    async def _resolve_mcp_oauth_endpoints(
        self,
        *,
        server_uri: str,
        provider_config: ProviderConfig,
        oauth_resource: str | None = None,
        allowed_endpoint_hosts: frozenset[str] = frozenset(),
    ) -> MCPOAuthDiscoveryEndpoints:
        """Resolve OAuth endpoints for a custom MCP provider.

        Catalog rows that supply static authorization/token endpoints persist
        them on the ``custom_mcp_*`` provider config. Those providers may not
        advertise MCP OAuth discovery at all, or advertise endpoints on a
        different host, so prefer the stored endpoints and only fall back to
        discovery when the provider config does not carry both. The stored
        endpoints are still validated against SSRF before use.
        """

        if provider_config.authorization_endpoint and provider_config.token_endpoint:
            for endpoint in (
                provider_config.authorization_endpoint,
                provider_config.token_endpoint,
            ):
                validate_oauth_endpoint(
                    endpoint,
                    allow_private_hosts=mcp_oauth_tunnel_proxy() is not None,
                )
            return MCPOAuthDiscoveryEndpoints(
                authorization_endpoint=provider_config.authorization_endpoint,
                token_endpoint=provider_config.token_endpoint,
                # The token auth method is selected from client_secret presence
                # when no discovered methods are available, so an empty list is
                # safe here.
                token_methods=[],
                registration_endpoint=None,
                resource=self._mcp_resource_uri(oauth_resource or server_uri),
            )
        return await self._discover_mcp_oauth_endpoints_for_route(
            server_uri=server_uri,
            oauth_resource=oauth_resource,
            allowed_endpoint_hosts=allowed_endpoint_hosts,
        )

    async def _discover_mcp_oauth_endpoints_for_route(
        self,
        *,
        server_uri: str,
        oauth_resource: str | None = None,
        allowed_endpoint_hosts: frozenset[str] = frozenset(),
    ) -> MCPOAuthDiscoveryEndpoints:
        if oauth_resource is not None and allowed_endpoint_hosts:
            return await self._discover_mcp_oauth_endpoints(
                server_uri=server_uri,
                oauth_resource=oauth_resource,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
        if oauth_resource is not None:
            return await self._discover_mcp_oauth_endpoints(
                server_uri=server_uri,
                oauth_resource=oauth_resource,
            )
        if allowed_endpoint_hosts:
            return await self._discover_mcp_oauth_endpoints(
                server_uri=server_uri,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
        return await self._discover_mcp_oauth_endpoints(server_uri=server_uri)

    async def _discover_mcp_token_methods(
        self,
        *,
        server_uri: str,
        oauth_resource: str | None = None,
        allowed_endpoint_hosts: frozenset[str] = frozenset(),
    ) -> list[str]:
        """Best-effort discovery of supported token endpoint auth methods.

        Used when reconnecting or refreshing a confidential MCP OAuth client
        whose ``token_endpoint_auth_method`` was not persisted yet (e.g. rows
        abandoned in Configuration required before callback completion). Static
        providers without RFC 8414 metadata fall back to ``[]``.
        """
        try:
            discovered = await self._discover_mcp_oauth_endpoints_for_route(
                server_uri=server_uri,
                oauth_resource=oauth_resource,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
        except (httpx.HTTPError, ValueError, InsecureOAuthEndpointError) as exc:
            self.logger.warning(
                "Failed to discover MCP token auth methods for existing client; falling back to default",
                error_type=type(exc).__name__,
            )
            return []
        return discovered.token_methods

    async def _post_mcp_dcr_request(
        self,
        client: httpx.AsyncClient,
        *,
        registration_endpoint: str,
        client_name: str,
        token_auth_method: str | None,
        requested_scopes: list[str],
    ) -> httpx.Response:
        payload = build_dcr_payload(
            client_name=client_name,
            redirect_uris=[self._mcp_oauth_redirect_uri()],
            token_endpoint_auth_method=token_auth_method,
            requested_scopes=requested_scopes,
        )
        return await client.post(
            registration_endpoint,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10.0,
        )

    @staticmethod
    def _is_mcp_dcr_client_metadata_rejection(response: httpx.Response) -> bool:
        if response.status_code != httpx.codes.BAD_REQUEST:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("error") == "invalid_client_metadata"

    async def _perform_mcp_dynamic_registration(
        self,
        *,
        registration_endpoint: str,
        client_name: str,
        token_auth_method: str | None,
        requested_scopes: list[str],
        public_client_supported: bool = False,
    ) -> MCPOAuthRegistrationResult:
        await self._validate_mcp_oauth_endpoint_reachable(registration_endpoint)
        async with create_mcp_oauth_http_client() as client:
            response = await self._post_mcp_dcr_request(
                client,
                registration_endpoint=registration_endpoint,
                client_name=client_name,
                token_auth_method=token_auth_method,
                requested_scopes=requested_scopes,
            )
            # Some servers advertise confidential token auth methods but only
            # register public clients (RFC 7591 invalid_client_metadata).
            if (
                public_client_supported
                and token_auth_method not in (None, "none")
                and self._is_mcp_dcr_client_metadata_rejection(response)
            ):
                self.logger.info(
                    "Retrying custom MCP OAuth registration as a public client",
                    registration_endpoint_host=urlparse(registration_endpoint).hostname,
                    rejected_token_auth_method=token_auth_method,
                )
                token_auth_method = "none"
                response = await self._post_mcp_dcr_request(
                    client,
                    registration_endpoint=registration_endpoint,
                    client_name=client_name,
                    token_auth_method=token_auth_method,
                    requested_scopes=requested_scopes,
                )
        response.raise_for_status()
        try:
            registration_response = DCRResponse.model_validate(response.json())
        except ValueError as exc:
            raise ValueError(
                "Dynamic client registration did not return client_id"
            ) from exc
        auth_method = (
            registration_response.token_endpoint_auth_method or token_auth_method
        )
        # RFC 7591 responses echo the AS-registered metadata; flag when the AS
        # dropped the refresh_token grant we requested. An absent echo (None)
        # means "as requested"; a declared-empty [] means the AS stripped grants.
        grant_types_downgraded = (
            registration_response.grant_types is not None
            and "refresh_token" not in registration_response.grant_types
        )
        # RFC 7591 `scope` echoes the scopes the AS registered (its whitelist);
        # None when the response omits it.
        registered_scopes = registration_response.registered_scopes
        self.logger.info(
            "Registered custom MCP OAuth client",
            registration_endpoint_host=urlparse(registration_endpoint).hostname,
            registered_grant_types=registration_response.grant_types,
            registered_scope=registration_response.scope,
            grant_types_downgraded=grant_types_downgraded,
        )
        return MCPOAuthRegistrationResult(
            client_id=registration_response.client_id,
            client_secret=registration_response.client_secret,
            auth_method=auth_method,
            registered_scopes=registered_scopes,
        )

    async def _generate_custom_mcp_provider_id(self, *, name: str) -> str:
        base = slugify(name, separator="_") or uuid4().hex
        base = f"{_CUSTOM_MCP_OAUTH_PROVIDER_PREFIX}{base}"
        candidate = base
        suffix = 1
        while await self._provider_identifier_taken(
            candidate, OAuthGrantType.AUTHORIZATION_CODE
        ):
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    async def _create_custom_mcp_oauth_provider(
        self,
        *,
        name: str,
        description: str | None,
        endpoints: MCPOAuthDiscoveryEndpoints,
        registration: MCPOAuthRegistrationResult,
        scopes: list[str] | None,
    ) -> OAuthIntegration:
        provider_id = await self._generate_custom_mcp_provider_id(name=name)
        await self.create_custom_provider(
            allow_reserved_id=True,
            params=CustomOAuthProviderCreate(
                provider_id=provider_id,
                name=name,
                description=description,
                grant_type=OAuthGrantType.AUTHORIZATION_CODE,
                authorization_endpoint=endpoints.authorization_endpoint,
                token_endpoint=endpoints.token_endpoint,
                scopes=scopes,
                client_id=registration.client_id,
                client_secret=SecretStr(registration.client_secret)
                if registration.client_secret
                else None,
            ),
        )
        provider_key = ProviderKey(
            id=provider_id, grant_type=OAuthGrantType.AUTHORIZATION_CODE
        )
        integration = await self.get_integration(provider_key=provider_key)
        if integration is None:
            raise ValueError("Failed to create MCP OAuth integration")
        token_auth_method = (
            self._mcp_token_auth_method(
                methods=endpoints.token_methods,
                client_secret=registration.client_secret,
                registered_auth_method=registration.auth_method,
            )
            if (registration.auth_method or endpoints.token_methods)
            else None
        )
        if token_auth_method is not None:
            integration.token_endpoint_auth_method = token_auth_method
            self.session.add(integration)
            await self._commit_integration()
            await self.session.refresh(integration)
        return integration

    async def _start_custom_mcp_oauth_authorization(
        self,
        *,
        integration: OAuthIntegration,
        server_uri: str,
        endpoints: MCPOAuthDiscoveryEndpoints,
        registration: MCPOAuthRegistrationResult,
        requested_scopes: list[str],
        authorize_params: Mapping[str, str] | None = None,
    ) -> IntegrationOAuthConnect:
        if self.role.user_id is None:
            raise ValueError("User ID is required")

        async with get_async_session_bypass_rls_context_manager() as bypass_session:
            await bypass_session.execute(
                delete(OAuthStateDB).where(OAuthStateDB.expires_at < datetime.now(UTC))
            )
            await bypass_session.commit()

        state_id = uuid.uuid4()
        code_verifier = secrets.token_urlsafe(32)
        code_challenge = create_s256_code_challenge(code_verifier)
        token_auth_method = self._mcp_token_auth_method(
            methods=endpoints.token_methods,
            client_secret=registration.client_secret,
            registered_auth_method=registration.auth_method,
        )
        oauth_state = OAuthStateDB(
            state=state_id,
            workspace_id=self.workspace_id,
            user_id=self.role.user_id,
            provider_id=integration.provider_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            code_verifier=self._encode_mcp_oauth_callback_state(
                code_verifier=code_verifier,
                token_auth_method=token_auth_method,
            ),
        )
        self.session.add(oauth_state)
        await self.session.commit()

        client = self._build_mcp_oauth_client(
            client_id=registration.client_id,
            client_secret=registration.client_secret,
            token_auth_method=token_auth_method,
            with_response_type=True,
        )
        # Only send a scope param when we have something to request; today's
        # behavior omits it entirely when there are no scopes.
        authorize_kwargs: _AuthorizeUrlKwargs = {}
        if requested_scopes:
            authorize_kwargs["scope"] = " ".join(requested_scopes)
        # Catalog-pinned vendor extras (e.g. Google access_type/prompt); the
        # reserved set keeps them from clobbering the parameters set below.
        extra_authorize_params = {
            key: value
            for key, value in (authorize_params or {}).items()
            if key not in _RESERVED_MCP_AUTHORIZE_PARAMS
        }
        auth_url, _ = client.create_authorization_url(
            endpoints.authorization_endpoint,
            state=str(state_id),
            code_challenge=code_challenge,
            code_challenge_method="S256",
            resource=endpoints.resource,
            **extra_authorize_params,
            **authorize_kwargs,
        )
        return IntegrationOAuthConnect(
            auth_url=auth_url,
            provider_id=integration.provider_id,
        )

    @require_scope("integration:create", "integration:read")
    async def connect_mcp_oauth_discovery(
        self,
        *,
        params: MCPHttpIntegrationCreate,
        resolved_catalog: ResolvedCatalogConnection | None = None,
        existing_mcp_integration: MCPIntegration | None = None,
    ) -> PlatformMCPCatalogConnectResult:
        if params.tunnel_id is not None:
            await self._validate_mcp_tunnel(params.tunnel_id, params.server_uri)
        async with mcp_oauth_tunnel(
            workspace_id=self.workspace_id,
            organization_id=self.organization_id,
            tunnel_id=params.tunnel_id,
            subject="mcp_integration:connect",
        ):
            return await self._connect_mcp_oauth_discovery(
                params=params,
                resolved_catalog=resolved_catalog,
                existing_mcp_integration=existing_mcp_integration,
            )

    async def _connect_mcp_oauth_discovery(
        self,
        *,
        params: MCPHttpIntegrationCreate,
        resolved_catalog: ResolvedCatalogConnection | None,
        existing_mcp_integration: MCPIntegration | None,
    ) -> PlatformMCPCatalogConnectResult:
        if params.server_type != "http" or params.auth_type != MCPAuthType.OAUTH2:
            raise ValueError("MCP OAuth discovery requires an HTTP OAuth MCP server")
        # Resolve the catalog binding once per request and thread it onward.
        if resolved_catalog is None:
            resolved_catalog = self._resolve_catalog_connection_for_create(params)
        catalog_spec = resolved_catalog.spec if resolved_catalog else None
        if params.oauth_integration_id is not None:
            # Reusing an existing OAuth integration skips discovery, but the row
            # still needs the headers its recipe marks required or it is created
            # unusable and only fails later at verification.
            if catalog_spec is not None:
                self._validate_required_catalog_headers(
                    params=params, catalog_spec=catalog_spec
                )
            return PlatformMCPCatalogConnectResult(
                mcp_integration=await self.create_mcp_integration(
                    params=params, resolved_catalog=resolved_catalog
                ),
                created=True,
            )

        scopes: list[str] | None = None
        allowed_endpoint_hosts: frozenset[str] = frozenset()
        oauth_resource: str | None = None
        if catalog_spec is not None:
            if not isinstance(catalog_spec, MCPHTTPOAuth2ConnectionSpec):
                raise ValueError("Catalog option is not an HTTP OAuth MCP server")
            scopes = catalog_spec.scopes
            oauth_resource = catalog_spec.oauth_resource
            # Hosts of catalog-pinned OAuth endpoints are trusted during
            # discovery; the catalog is repo-owned, so a pinned endpoint
            # states explicitly where the provider serves OAuth.
            allowed_endpoint_hosts = frozenset(
                hostname
                for endpoint in (
                    catalog_spec.oauth_authorization_endpoint,
                    catalog_spec.oauth_token_endpoint,
                )
                if endpoint and (hostname := urlparse(endpoint).hostname)
            )
            # Fail before any discovery or registration call so a row that
            # cannot connect is never half-created.
            self._validate_required_catalog_headers(
                params=params, catalog_spec=catalog_spec
            )
            # Only client_id is needed to build a client, so a required secret
            # left out would fail at token exchange; refuse before any
            # registration parsing, discovery, or DCR.
            self._validate_required_oauth_client_credentials(
                params=params, catalog_spec=catalog_spec
            )

        registration = self._mcp_oauth_client_registration_from_credentials(
            params=params,
            catalog_spec=catalog_spec,
        )
        # Captured before DCR reassigns ``registration`` below.
        needs_dcr = registration is None
        # Catalog-pinned endpoints replace discovery only when registration is
        # not needed: the catalog never pins a registration endpoint, so a DCR
        # flow must still discover one even on a pinned row.
        pinned_endpoints = (
            self._catalog_pinned_oauth_endpoints(
                catalog_spec,
                server_uri=params.server_uri,
                oauth_resource=oauth_resource,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
            if catalog_spec is not None and not needs_dcr
            else None
        )
        if pinned_endpoints is not None:
            endpoints = pinned_endpoints
        elif oauth_resource is not None:
            endpoints = await self._discover_mcp_oauth_endpoints(
                server_uri=params.server_uri,
                oauth_resource=oauth_resource,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
        else:
            endpoints = await self._discover_mcp_oauth_endpoints(
                server_uri=params.server_uri,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
        # Request offline_access only when the AS advertises it, so refresh
        # tokens survive session-bound authorization policies. Computed once and
        # threaded to both DCR and the authorize URL so the two can't disagree.
        # A fresh connect has no stored grant, so an empty catalog scope list
        # means unconfigured and may still expand with offline_access.
        requested_scopes = mcp_requested_scopes(
            scopes=scopes or None, scopes_supported=endpoints.scopes_supported
        )
        self.logger.info(
            "Connecting custom MCP OAuth integration",
            provider_id=params.catalog_slug,
            integration_name=params.name,
            scopes_supported=endpoints.scopes_supported,
            requested_scopes=requested_scopes,
        )
        # Prefer user-supplied OAuth client credentials; otherwise fall back to
        # dynamic client registration (DCR) against the discovered endpoint.
        if registration is None:
            if not endpoints.registration_endpoint:
                raise ValueError(
                    "MCP OAuth server does not advertise dynamic registration"
                )
            registration = await self._perform_mcp_dynamic_registration(
                registration_endpoint=endpoints.registration_endpoint,
                client_name=_MCP_OAUTH_DCR_CLIENT_NAME,
                token_auth_method=self._select_mcp_registration_auth_method(
                    endpoints.token_methods
                ),
                requested_scopes=requested_scopes,
                public_client_supported="none" in endpoints.token_methods,
            )
        # RFC 7591: a DCR scope echo is the authoritative registered set.
        effective_scopes = (
            registration.registered_scopes
            if registration.registered_scopes is not None
            else requested_scopes
        )
        if effective_scopes != requested_scopes:
            self.logger.info(
                "Using registered custom MCP OAuth scopes",
                integration_name=params.name,
                requested_scopes=requested_scopes,
                registered_scopes=registration.registered_scopes,
                effective_scopes=effective_scopes,
            )
        oauth_integration = await self._create_custom_mcp_oauth_provider(
            name=params.name,
            description=params.description,
            endpoints=endpoints,
            registration=registration,
            scopes=effective_scopes,
        )
        if existing_mcp_integration is not None:
            existing_mcp_integration.oauth_integration_id = oauth_integration.id
            existing_mcp_integration.auth_type = MCPAuthType.OAUTH2
            self.session.add(existing_mcp_integration)
            await self.session.commit()
            await self.session.refresh(existing_mcp_integration)
            mcp_integration = existing_mcp_integration
        else:
            overrides: dict[str, object] = {
                "oauth_integration_id": oauth_integration.id,
                # Consumed into the OAuth client above; never stored on the
                # MCP row.
                "oauth_client_credentials": None,
            }
            # Legacy overload: with no dedicated oauth_client_credentials, a
            # BYO client arrived in custom_credentials and was consumed into
            # the OAuth client, so it must not persist as headers. When the
            # dedicated field carried the client, custom_credentials is plain
            # headers JSON and is kept.
            if not needs_dcr and params.oauth_client_credentials is None:
                overrides["custom_credentials"] = None
            create_params = params.model_copy(update=overrides)
            mcp_integration = await self.create_mcp_integration(
                params=create_params, resolved_catalog=resolved_catalog
            )
        oauth_connect = await self._start_custom_mcp_oauth_authorization(
            integration=oauth_integration,
            server_uri=mcp_integration.server_uri or params.server_uri,
            endpoints=endpoints,
            registration=registration,
            requested_scopes=effective_scopes,
            authorize_params=(
                catalog_spec.oauth_authorize_params
                if isinstance(catalog_spec, MCPHTTPOAuth2ConnectionSpec)
                else None
            ),
        )
        return PlatformMCPCatalogConnectResult(
            mcp_integration=mcp_integration,
            oauth_connect=oauth_connect,
            created=existing_mcp_integration is None,
        )

    @classmethod
    def _mcp_oauth_client_credentials_payload(
        cls,
        *,
        params: MCPHttpIntegrationCreate,
        catalog_spec: MCPConnectionSpec,
    ) -> str | None:
        """Return the raw JSON holding a user-created OAuth client, if any.

        ``oauth_client_credentials`` is the dedicated field. Older API clients
        sent the client JSON in ``custom_credentials`` instead; that overload
        is still honoured, but only on rows that declare no ``http_header``
        credential and only when the JSON actually names a client. The
        headers editor is shown on every OAuth row, so anything else in
        ``custom_credentials`` stays headers.
        """
        if params.oauth_client_credentials is not None:
            return params.oauth_client_credentials.get_secret_value().strip() or None
        if params.custom_credentials is None:
            return None
        declares_headers = any(
            field.target == "http_header"
            for field in [*catalog_spec.config_fields, *catalog_spec.credentials]
        )
        if declares_headers:
            return None
        raw_credentials = params.custom_credentials.get_secret_value().strip()
        return raw_credentials if cls._names_oauth_client(raw_credentials) else None

    @classmethod
    def _names_oauth_client(cls, raw_credentials: str) -> bool:
        """Whether a JSON object carries a client_id / client_secret style key."""
        try:
            parsed = orjson.loads(raw_credentials)
        except orjson.JSONDecodeError:
            return False
        if not isinstance(parsed, dict):
            return False
        return any(
            isinstance(key, str)
            and (
                cls._oauth_client_key_matches(key, "clientid")
                or cls._oauth_client_key_matches(key, "clientsecret")
            )
            for key in parsed
        )

    @staticmethod
    def _validate_required_catalog_headers(
        *, params: MCPHttpIntegrationCreate, catalog_spec: MCPConnectionSpec
    ) -> None:
        """Reject a connect that omits headers the catalog row marks required.

        Header names are compared case-insensitively, matching how they are
        sent. Raises ``ValueError`` listing every missing or blank key.
        """
        required_keys = [
            credential.key
            for credential in catalog_spec.credentials
            if credential.target == "http_header" and credential.required
        ]
        if not required_keys:
            return
        supplied: dict[str, str] = {}
        raw_headers = (
            params.custom_credentials.get_secret_value().strip()
            if params.custom_credentials is not None
            else ""
        )
        if raw_headers:
            try:
                parsed = orjson.loads(raw_headers)
            except orjson.JSONDecodeError as exc:
                raise ValueError("Additional headers must be valid JSON") from exc
            if not isinstance(parsed, dict):
                raise ValueError("Additional headers must be a JSON object")
            supplied = {
                key.strip().casefold(): value
                for key, value in parsed.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        missing = [
            key
            for key in required_keys
            if not supplied.get(key.strip().casefold(), "").strip()
        ]
        if missing:
            raise ValueError(f"Missing required header values: {', '.join(missing)}")

    @classmethod
    def _validate_required_oauth_client_credentials(
        cls, *, params: MCPHttpIntegrationCreate, catalog_spec: MCPConnectionSpec
    ) -> None:
        """Reject a connect that omits OAuth client values the row marks required.

        Building a client only needs ``client_id``, so a missing secret would
        otherwise surface as a failed token exchange after the redirect and
        leave an unusable row. Declared and supplied keys match under the same
        lenient rule as the client parser (``client_id`` == ``clientId`` ==
        ``oauth_client_id``). Public-client rows that do not require a secret
        are unaffected.
        """
        required_keys = [
            credential.key
            for credential in catalog_spec.credentials
            if credential.target == "oauth_client" and credential.required
        ]
        if not required_keys:
            return
        supplied: dict[str, str] = {}
        raw_credentials = cls._mcp_oauth_client_credentials_payload(
            params=params, catalog_spec=catalog_spec
        )
        if raw_credentials:
            try:
                parsed = orjson.loads(raw_credentials)
            except orjson.JSONDecodeError as exc:
                raise ValueError(
                    "OAuth client credentials must be a JSON object"
                ) from exc
            if not isinstance(parsed, dict):
                raise ValueError("OAuth client credentials must be a JSON object")
            supplied = {
                key: value
                for key, value in parsed.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        missing = [
            key
            for key in required_keys
            if not any(
                cls._oauth_client_key_matches(
                    supplied_key, re.sub(r"[^a-z0-9]+", "", key.lower())
                )
                and value.strip()
                for supplied_key, value in supplied.items()
            )
        ]
        if missing:
            raise ValueError(
                f"Missing required OAuth client values: {', '.join(missing)}"
            )

    @classmethod
    def _mcp_oauth_client_registration_from_credentials(
        cls,
        *,
        params: MCPHttpIntegrationCreate,
        catalog_spec: MCPConnectionSpec | None,
    ) -> MCPOAuthRegistrationResult | None:
        if (
            catalog_spec is None
            or catalog_spec.server_type != "http"
            or catalog_spec.auth_type != MCPAuthType.OAUTH2
        ):
            return None
        if not any(
            field.target == "oauth_client"
            for field in [*catalog_spec.config_fields, *catalog_spec.credentials]
        ):
            return None

        raw_credentials = cls._mcp_oauth_client_credentials_payload(
            params=params, catalog_spec=catalog_spec
        )
        if not raw_credentials:
            return None
        try:
            parsed = orjson.loads(raw_credentials)
        except orjson.JSONDecodeError as exc:
            raise ValueError("OAuth client credentials must be valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("OAuth client credentials must be a JSON object")

        entries = [
            (key, value.strip())
            for key, value in parsed.items()
            if isinstance(key, str) and isinstance(value, str) and value.strip()
        ]
        client_secret = next(
            (v for k, v in entries if cls._oauth_client_key_matches(k, "clientsecret")),
            None,
        )
        # Prefer an explicit client_id key; otherwise the first non-secret value.
        client_id = next(
            (v for k, v in entries if cls._oauth_client_key_matches(k, "clientid")),
            None,
        ) or next(
            (
                v
                for k, v in entries
                if not cls._oauth_client_key_matches(k, "clientsecret")
            ),
            None,
        )
        if not client_id:
            raise ValueError("OAuth client ID is required")
        return MCPOAuthRegistrationResult(
            client_id=client_id,
            client_secret=client_secret,
            auth_method=None,
        )

    @staticmethod
    def _oauth_client_key_matches(key: str, suffix: str) -> bool:
        """Match an OAuth client_id / client_secret key regardless of separators.

        ``suffix`` is the separator-free form, e.g. ``clientid`` or ``clientsecret``.
        """
        normalized = re.sub(r"[^a-z0-9]+", "", key.lower())
        return normalized in {suffix, f"oauth{suffix}"} or normalized.endswith(suffix)

    async def _mcp_integration_for_oauth_integration(
        self, *, oauth_integration_id: uuid.UUID
    ) -> MCPIntegration | None:
        result = await self.session.execute(
            select(MCPIntegration)
            .where(
                MCPIntegration.workspace_id == self.workspace_id,
                MCPIntegration.oauth_integration_id == oauth_integration_id,
            )
            .order_by(MCPIntegration.created_at, MCPIntegration.id)
        )
        rows = result.scalars().all()
        # OAuth calls for a shared connection can't tell which row they serve,
        # so they'd pick one row's route for all of them.
        if len({row.tunnel_id for row in rows}) > 1:
            raise ValueError(
                "MCP integrations that share an OAuth connection must use the "
                "same tunnel"
            )
        return rows[0] if rows else None

    @require_scope("integration:create", "integration:update", require_all=False)
    async def complete_mcp_oauth_discovery_callback(
        self,
        *,
        provider_id: str,
        code: str,
        state: str,
        code_verifier: str | None,
    ) -> OAuthIntegration:
        integration = await self.get_integration(
            provider_key=ProviderKey(
                id=provider_id, grant_type=OAuthGrantType.AUTHORIZATION_CODE
            )
        )
        mcp_integration = (
            await self._mcp_integration_for_oauth_integration(
                oauth_integration_id=integration.id
            )
            if integration is not None
            else None
        )
        async with self._mcp_oauth_tunnel(mcp_integration):
            return await self._complete_mcp_oauth_discovery_callback(
                provider_id=provider_id,
                code=code,
                state=state,
                code_verifier=code_verifier,
            )

    async def _complete_mcp_oauth_discovery_callback(
        self,
        *,
        provider_id: str,
        code: str,
        state: str,
        code_verifier: str | None,
    ) -> OAuthIntegration:
        provider_key = ProviderKey(
            id=provider_id, grant_type=OAuthGrantType.AUTHORIZATION_CODE
        )
        integration = await self.get_integration(provider_key=provider_key)
        if integration is None:
            raise ValueError("MCP OAuth integration not found")
        provider_config = self.get_provider_config(integration=integration)
        if provider_config is None or not provider_config.client_id:
            raise ValueError("MCP OAuth integration is missing client configuration")
        mcp_integration = await self._mcp_integration_for_oauth_integration(
            oauth_integration_id=integration.id
        )
        if mcp_integration is None or not mcp_integration.server_uri:
            raise ValueError("MCP OAuth integration is not linked to an MCP server")

        endpoints = await self._resolve_mcp_oauth_endpoints(
            server_uri=mcp_integration.server_uri,
            provider_config=provider_config,
            oauth_resource=self._catalog_mcp_oauth_resource(
                mcp_integration.catalog_slug
            ),
            allowed_endpoint_hosts=self._catalog_mcp_allowed_endpoint_hosts(
                mcp_integration.catalog_slug
            ),
        )
        client_secret = (
            provider_config.client_secret.get_secret_value()
            if provider_config.client_secret
            else None
        )
        callback_state = self._decode_mcp_oauth_callback_state(code_verifier)
        token_auth_method = self._mcp_token_auth_method(
            methods=endpoints.token_methods,
            client_secret=client_secret,
            registered_auth_method=callback_state.token_auth_method,
        )
        client = self._build_mcp_oauth_client(
            client_id=provider_config.client_id,
            client_secret=client_secret,
            token_auth_method=token_auth_method,
        )
        token_endpoint = provider_config.token_endpoint or endpoints.token_endpoint
        await self._validate_mcp_oauth_endpoint_reachable(token_endpoint)
        try:
            token = TokenResponse.from_oauth_response(
                await client.fetch_token(
                    token_endpoint,
                    code=code,
                    state=state,
                    code_verifier=callback_state.code_verifier,
                    resource=endpoints.resource,
                ),
                default_expires_in=None,
            )
        except ValueError as exc:
            raise ValueError(
                "MCP OAuth token response did not include access_token"
            ) from exc
        self.logger.info(
            "Completed custom MCP OAuth authorization",
            provider_id=provider_id,
            granted_scope=token.scope,
            has_refresh_token=token.refresh_token is not None,
            expires_in=token.expires_in,
        )
        return await self.store_integration(
            provider_key=provider_key,
            user_id=self.role.user_id,
            access_token=token.access_token,
            refresh_token=token.refresh_token,
            expires_in=token.expires_in,
            scope=token.scope or None,
            authorization_endpoint=provider_config.authorization_endpoint
            or endpoints.authorization_endpoint,
            token_endpoint=token_endpoint,
            # Persist the method that just worked so refresh keeps using it
            # instead of re-deriving one the server may reject.
            token_endpoint_auth_method=token_auth_method,
        )

    async def _refresh_custom_mcp_integration(
        self,
        *,
        integration: OAuthIntegration,
        refresh_token: str,
    ) -> OAuthIntegration:
        if mcp_oauth_route_pinned():
            # The caller chose the route, e.g. verifying an unsaved tunnel.
            return await self._refresh_custom_mcp_integration_via_tunnel(
                integration=integration, refresh_token=refresh_token
            )
        mcp_integration = await self._mcp_integration_for_oauth_integration(
            oauth_integration_id=integration.id
        )
        async with self._mcp_oauth_tunnel(mcp_integration):
            return await self._refresh_custom_mcp_integration_via_tunnel(
                integration=integration, refresh_token=refresh_token
            )

    async def _refresh_custom_mcp_integration_via_tunnel(
        self,
        *,
        integration: OAuthIntegration,
        refresh_token: str,
    ) -> OAuthIntegration:
        provider_config = self.get_provider_config(integration=integration)
        if provider_config is None or not provider_config.client_id:
            return integration
        mcp_integration = await self._mcp_integration_for_oauth_integration(
            oauth_integration_id=integration.id
        )
        if mcp_integration is None or not mcp_integration.server_uri:
            return integration

        oauth_resource = self._catalog_mcp_oauth_resource(mcp_integration.catalog_slug)
        allowed_endpoint_hosts = self._catalog_mcp_allowed_endpoint_hosts(
            mcp_integration.catalog_slug
        )
        endpoints = await self._resolve_mcp_oauth_endpoints(
            server_uri=mcp_integration.server_uri,
            provider_config=provider_config,
            oauth_resource=oauth_resource,
            allowed_endpoint_hosts=allowed_endpoint_hosts,
        )
        client_secret = (
            provider_config.client_secret.get_secret_value()
            if provider_config.client_secret
            else None
        )
        if (
            integration.token_endpoint_auth_method is None
            and client_secret is not None
            and not endpoints.token_methods
        ):
            discovered_token_methods = await self._discover_mcp_token_methods(
                server_uri=mcp_integration.server_uri,
                oauth_resource=oauth_resource,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
            if (
                discovered_token_methods
                and "client_secret_basic" not in discovered_token_methods
            ):
                endpoints = replace(endpoints, token_methods=discovered_token_methods)
        token_auth_method = self._mcp_token_auth_method(
            methods=endpoints.token_methods,
            client_secret=client_secret,
            registered_auth_method=integration.token_endpoint_auth_method,
        )
        client = self._build_mcp_oauth_client(
            client_id=provider_config.client_id,
            client_secret=client_secret,
            token_auth_method=token_auth_method,
            with_redirect=False,
        )
        token_endpoint = provider_config.token_endpoint or endpoints.token_endpoint
        await self._validate_mcp_oauth_endpoint_reachable(token_endpoint)
        oauth_response = await client.refresh_token(
            token_endpoint,
            refresh_token=refresh_token,
            resource=endpoints.resource,
        )
        try:
            token = TokenResponse.from_oauth_response(
                oauth_response,
                default_refresh_token=refresh_token,
                default_expires_in=None,
                default_scope=integration.scope or "",
            )
        except ValueError:
            # A malformed response does not prove that the server spent or
            # rotated the refresh token. Keep it until an explicit terminal
            # OAuth error such as invalid_grant confirms it is unusable.
            self.logger.warning(
                "MCP OAuth refresh response could not be parsed",
                provider_id=integration.provider_id,
            )
            return integration
        integration.encrypted_access_token = self._encrypt_token(
            token.access_token.get_secret_value()
        )
        new_refresh_token = (
            token.refresh_token.get_secret_value() if token.refresh_token else None
        )
        rotated = new_refresh_token is not None and new_refresh_token != refresh_token
        if new_refresh_token:
            integration.encrypted_refresh_token = self._encrypt_token(new_refresh_token)
        if token.expires_in is not None:
            integration.expires_at = datetime.now(UTC) + timedelta(
                seconds=token.expires_in
            )
        if token.scope:
            integration.scope = token.scope
        if (
            integration.token_endpoint_auth_method is None
            and token_auth_method is not None
        ):
            integration.token_endpoint_auth_method = token_auth_method
        self.logger.info(
            "Refreshed MCP OAuth integration",
            provider_id=integration.provider_id,
            refresh_token_rotated=rotated,
            expires_in=token.expires_in,
            granted_scope=token.scope,
        )
        return integration

    @staticmethod
    def _determine_endpoints(
        provider_impl: type[BaseOAuthProvider] | None,
        *,
        configured_authorization: str | None,
        configured_token: str | None,
    ) -> tuple[str | None, str | None]:
        """Determine effective OAuth endpoints from configured values or provider defaults."""

        default_auth = (
            getattr(provider_impl, "default_authorization_endpoint", None)
            if provider_impl
            else None
        )
        default_token = (
            getattr(provider_impl, "default_token_endpoint", None)
            if provider_impl
            else None
        )
        authorization_endpoint = IntegrationService._validate_https_endpoint(
            configured_authorization or default_auth,
            field_name="authorization_endpoint",
        )
        token_endpoint = IntegrationService._validate_https_endpoint(
            configured_token or default_token,
            field_name="token_endpoint",
        )
        return authorization_endpoint, token_endpoint

    @require_scope("integration:create", "integration:update", require_all=False)
    async def store_integration(
        self,
        *,
        provider_key: ProviderKey,
        user_id: UserID | None = None,
        access_token: SecretStr,
        refresh_token: SecretStr | None = None,
        expires_in: int | None = None,
        scope: str | None = None,
        authorization_endpoint: str | None = None,
        token_endpoint: str | None = None,
        token_endpoint_auth_method: str | None = None,
    ) -> OAuthIntegration:
        """Store or update a user's integration."""
        # Calculate expiration time if expires_in is provided
        expires_at = None
        if expires_in is not None:
            expires_at = datetime.now() + timedelta(seconds=expires_in)

        provider_impl = get_provider_class(provider_key)
        default_authorization = (
            getattr(provider_impl, "default_authorization_endpoint", None)
            if provider_impl
            else None
        )
        default_token = (
            getattr(provider_impl, "default_token_endpoint", None)
            if provider_impl
            else None
        )

        def resolve_endpoint(
            incoming: str | None, existing: str | None, default: str | None
        ) -> str | None:
            if incoming:
                return incoming
            if existing:
                return existing
            return default

        if integration := await self.get_integration(provider_key=provider_key):
            # Update existing integration
            integration.encrypted_access_token = self._encrypt_token(
                access_token.get_secret_value()
            )
            integration.encrypted_refresh_token = (
                self._encrypt_token(refresh_token.get_secret_value())
                if refresh_token
                else None
            )
            integration.expires_at = expires_at
            integration.scope = scope
            new_authorization_endpoint = resolve_endpoint(
                authorization_endpoint,
                integration.authorization_endpoint,
                default_authorization,
            )
            integration.authorization_endpoint = self._validate_https_endpoint(
                new_authorization_endpoint,
                field_name="authorization_endpoint",
            )
            new_token_endpoint = resolve_endpoint(
                token_endpoint,
                integration.token_endpoint,
                default_token,
            )
            integration.token_endpoint = self._validate_https_endpoint(
                new_token_endpoint,
                field_name="token_endpoint",
            )
            # Always sync to the method used by the exchange that just
            # succeeded; a retained stale method (e.g. after the client lost
            # its secret) would make refresh send client auth the server
            # rejects.
            integration.token_endpoint_auth_method = token_endpoint_auth_method

            self.session.add(integration)
            await self._commit_integration()
            await self.session.refresh(integration)

            self.logger.info(
                "Updated user integration",
                user_id=user_id,
                provider=provider_key,
            )
        else:
            # Create new integration
            integration = OAuthIntegration(
                workspace_id=self.workspace_id,
                user_id=user_id,
                provider_id=provider_key.id,
                grant_type=provider_key.grant_type,
                encrypted_access_token=self._encrypt_token(
                    access_token.get_secret_value()
                ),
                encrypted_refresh_token=self._encrypt_token(
                    refresh_token.get_secret_value()
                )
                if refresh_token
                else None,
                expires_at=expires_at,
                scope=scope,
                authorization_endpoint=self._validate_https_endpoint(
                    resolve_endpoint(
                        authorization_endpoint,
                        None,
                        default_authorization,
                    ),
                    field_name="authorization_endpoint",
                ),
                token_endpoint=self._validate_https_endpoint(
                    resolve_endpoint(token_endpoint, None, default_token),
                    field_name="token_endpoint",
                ),
                token_endpoint_auth_method=token_endpoint_auth_method,
            )

            self.session.add(integration)
            await self._commit_integration()
            await self.session.refresh(integration)

            self.logger.info(
                "Created user integration",
                user_id=user_id,
                provider=provider_key,
            )
        # Auto-create MCP integration for MCP providers when properly connected
        await self._auto_create_mcp_integration_if_needed(
            integration=integration, provider_key=provider_key
        )
        return integration

    @require_scope("integration:update")
    async def disconnect_integration(self, *, integration: OAuthIntegration) -> None:
        """Disconnect a user's integration for a specific provider."""
        try:
            if await self._is_mcp_lifecycle_owned_oauth_integration(
                integration=integration
            ):
                await self._delete_mcp_integrations_for_oauth_integration(
                    integration=integration
                )
            self._disconnect_integration_state(integration=integration)
            self.session.add(integration)
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

    def _disconnect_integration_state(self, *, integration: OAuthIntegration) -> None:
        """Apply disconnected token state to an integration without committing."""
        integration.encrypted_access_token = b""
        integration.encrypted_refresh_token = None
        integration.expires_at = None
        integration.scope = None  # Granted scopes
        integration.requested_scopes = None

    @require_scope("integration:delete")
    async def remove_integration(self, *, integration: OAuthIntegration) -> None:
        """Remove a user's integration and MCP rows owned by its provider."""
        # Capture provider info before deleting
        provider_key = ProviderKey(
            id=integration.provider_id, grant_type=integration.grant_type
        )
        is_custom_provider = integration.provider_id.startswith("custom_")

        try:
            if await self._is_mcp_lifecycle_owned_oauth_integration(
                integration=integration
            ):
                await self._delete_mcp_integrations_for_oauth_integration(
                    integration=integration
                )
            await self.session.delete(integration)
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        # If this is a custom provider, also delete the custom provider definition
        if is_custom_provider:
            await self.delete_custom_provider(provider_key=provider_key)

    async def refresh_token_if_needed(
        self,
        integration: OAuthIntegration,
    ) -> OAuthIntegration:
        """Refresh the access token if it's expired or about to expire.

        Fresh caller state returns without opening another database session.
        Stale caller state is reloaded under the refresh transaction's row lock
        before deciding whether to call the OAuth provider.

        Each attempt owns a separate transaction. A contending refresher uses
        NOWAIT, rolls back and closes its session before sleeping, then retries
        with jitter. The caller's session is never committed or rolled back.

        The row lock prevents concurrent database readers from presenting the
        same refresh token. It cannot make refresh-token rotation atomic with
        persisting the OAuth response, so a lost response or failed commit
        after server-side rotation remains unrecoverable here.
        """
        if not integration.needs_refresh:
            return integration

        integration_id = integration.id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + OAUTH_REFRESH_RETRY_TIMEOUT_SECONDS
        role_token = ctx_role.set(self.role)
        try:
            while True:
                try:
                    async with get_async_session_context_manager() as refresh_session:
                        refresh_service = IntegrationService(
                            session=refresh_session,
                            role=self.role,
                        )
                        locked = await refresh_session.scalar(
                            select(OAuthIntegration)
                            .where(
                                OAuthIntegration.id == integration_id,
                                OAuthIntegration.workspace_id == self.workspace_id,
                            )
                            .with_for_update(nowait=True)
                        )
                        if locked is None:
                            raise ValueError("OAuth integration not found")

                        if locked.needs_refresh:
                            refresh_error: Exception | None = None
                            try:
                                async with refresh_session.begin_nested():
                                    if (
                                        locked.grant_type
                                        == OAuthGrantType.AUTHORIZATION_CODE
                                    ):
                                        await refresh_service._refresh_ac_integration(
                                            locked
                                        )
                                    elif (
                                        locked.grant_type
                                        == OAuthGrantType.CLIENT_CREDENTIALS
                                    ):
                                        await refresh_service._refresh_cc_integration(
                                            locked
                                        )
                                    else:
                                        refresh_service.logger.warning(
                                            "Unsupported grant type for refresh",
                                            grant_type=locked.grant_type,
                                            provider=locked.provider_id,
                                        )
                            except Exception as e:
                                refresh_error = e
                                await refresh_session.refresh(locked)
                                if (
                                    isinstance(e, OAuthError)
                                    and e.error == "invalid_grant"
                                ):
                                    locked.encrypted_refresh_token = None
                                    refresh_service.logger.warning(
                                        "Authorization server rejected the refresh "
                                        "token; re-authorization required",
                                        provider=locked.provider_id,
                                        user_id=locked.user_id,
                                    )

                            await refresh_session.commit()
                            if refresh_error is not None:
                                refresh_service.logger.error(
                                    "Failed to refresh token, continuing with current token",
                                    error=str(refresh_error),
                                    provider=locked.provider_id,
                                )
                        else:
                            await refresh_session.commit()
                        return locked
                except DBAPIError as e:
                    sqlstate = getattr(e.orig, "sqlstate", None)
                    if sqlstate != OAUTH_REFRESH_LOCK_NOT_AVAILABLE:
                        raise
                    if loop.time() >= deadline:
                        raise OAuthRefreshBusyError(
                            f"OAuth integration {integration_id} is busy refreshing"
                        ) from e
                    await asyncio.sleep(
                        random.uniform(
                            OAUTH_REFRESH_RETRY_MIN_SECONDS,
                            OAUTH_REFRESH_RETRY_MAX_SECONDS,
                        )
                    )
        finally:
            ctx_role.reset(role_token)

    async def _provider_from_integration(
        self, integration: OAuthIntegration
    ) -> BaseOAuthProvider | None:
        # Get provider class from registry
        key = ProviderKey(id=integration.provider_id, grant_type=integration.grant_type)
        provider_impl = await self.resolve_provider_impl(provider_key=key)
        if not provider_impl:
            self.logger.error(
                "Provider not found",
                provider=integration.provider_id,
            )
            return None

        # Create provider instance from integration config
        try:
            # Decrypt client credentials if using workspace credentials
            client_id = (
                self._decrypt_token(integration.encrypted_client_id)
                if integration.encrypted_client_id
                else None
            )
            client_secret = (
                self._decrypt_token(integration.encrypted_client_secret)
                if integration.encrypted_client_secret
                else None
            )

            if not client_id:
                self.logger.warning(
                    "No client ID found",
                    user_id=integration.user_id,
                    provider=integration.provider_id,
                )
                if not issubclass(provider_impl, MCPAuthProvider):
                    return None

            authorization_endpoint, token_endpoint = self._determine_endpoints(
                provider_impl,
                configured_authorization=integration.authorization_endpoint,
                configured_token=integration.token_endpoint,
            )
            # Create provider config
            provider_config = ProviderConfig(
                client_id=client_id,
                client_secret=SecretStr(client_secret)
                if client_secret is not None
                else None,
                authorization_endpoint=authorization_endpoint,
                token_endpoint=token_endpoint,
                scopes=self.parse_scopes(integration.requested_scopes),
            )
            return await provider_impl.instantiate(config=provider_config)
        except Exception as e:
            self.logger.error(
                "Failed to create provider for token refresh",
                user_id=integration.user_id,
                provider=integration.provider_id,
                error=str(e),
            )
            return None

    async def _refresh_cc_integration(
        self, integration: OAuthIntegration
    ) -> OAuthIntegration:
        """Refresh an integration using the client credentials for client credentials grant type."""
        provider = await self._provider_from_integration(integration)
        if not provider:
            self.logger.warning("Provider not found", provider=integration.provider_id)
            return integration
        if not isinstance(provider, ClientCredentialsOAuthProvider):
            self.logger.warning(
                "Provider does not support client credentials",
                provider=integration.provider_id,
            )
            return integration
        token_response = await provider.get_client_credentials_token()
        # Update integration with new tokens
        integration.encrypted_access_token = self._encrypt_token(
            token_response.access_token.get_secret_value()
        )

        # Update refresh token if provider rotated it
        if token_response.refresh_token:
            integration.encrypted_refresh_token = self._encrypt_token(
                token_response.refresh_token.get_secret_value()
            )

        # Update expiry time
        integration.expires_at = (
            datetime.now(UTC) + timedelta(seconds=token_response.expires_in)
            if token_response.expires_in is not None
            else None
        )

        # Update scope if changed
        integration.scope = token_response.scope

        return integration

    async def _refresh_ac_integration(
        self, integration: OAuthIntegration
    ) -> OAuthIntegration:
        """Apply an authorization-code refresh without ending the transaction."""
        refresh_token = (
            self._decrypt_token(integration.encrypted_refresh_token)
            if integration.encrypted_refresh_token
            else None
        )

        if not refresh_token:
            self.logger.warning(
                "Integration needs refresh but no refresh token available",
                user_id=integration.user_id,
                provider=integration.provider_id,
            )
            return integration

        if self._is_custom_mcp_oauth_provider(integration.provider_id):
            return await self._refresh_custom_mcp_integration(
                integration=integration,
                refresh_token=refresh_token,
            )

        provider = await self._provider_from_integration(integration)
        if not provider:
            self.logger.warning(
                "Provider not found in registry, cannot refresh",
                user_id=integration.user_id,
                provider=integration.provider_id,
            )
            return integration

        if not isinstance(provider, AuthorizationCodeOAuthProvider):
            self.logger.warning(
                "Provider does not support token refresh",
                user_id=integration.user_id,
                provider=integration.provider_id,
            )
            return integration

        token_response = await provider.refresh_access_token(refresh_token)

        integration.encrypted_access_token = self._encrypt_token(
            token_response.access_token.get_secret_value()
        )
        if token_response.refresh_token:
            integration.encrypted_refresh_token = self._encrypt_token(
                token_response.refresh_token.get_secret_value()
            )
        if token_response.expires_in is not None:
            integration.expires_at = datetime.now(UTC) + timedelta(
                seconds=token_response.expires_in
            )
        integration.scope = token_response.scope

        self.logger.info(
            "Successfully updated integration with refreshed tokens",
            user_id=integration.user_id,
            provider=integration.provider_id,
        )

        return integration

    @require_scope("integration:read")
    async def get_access_token(self, integration: OAuthIntegration) -> SecretStr | None:
        """Get the decrypted access token for an integration."""
        if access_token := self._decrypt_token(integration.encrypted_access_token):
            return SecretStr(access_token)
        return None

    @require_scope("integration:read")
    def get_decrypted_tokens(
        self, integration: OAuthIntegration
    ) -> tuple[str | None, str | None]:
        """Get decrypted access and refresh tokens for an integration."""
        access_token = self._decrypt_token(integration.encrypted_access_token)
        refresh_token = (
            self._decrypt_token(integration.encrypted_refresh_token)
            if integration.encrypted_refresh_token
            else None
        )
        return access_token, refresh_token

    def _encrypt_token(self, token: str) -> bytes:
        """Encrypt a token using the service's encryption key."""
        return encrypt_value(token.encode("utf-8"), key=self._encryption_key)

    def _decrypt_token(self, encrypted_token: bytes) -> str | None:
        """Decrypt a token using the service's encryption key."""
        if not is_set(encrypted_token):
            return None
        return decrypt_value(encrypted_token, key=self._encryption_key).decode("utf-8")

    def encrypt_client_credential(self, credential: str) -> bytes:
        """Encrypt a client credential using the service's encryption key."""
        return encrypt_value(credential.encode("utf-8"), key=self._encryption_key)

    def decrypt_client_credential(self, encrypted_credential: bytes) -> str:
        """Decrypt a client credential using the service's encryption key."""
        return decrypt_value(encrypted_credential, key=self._encryption_key).decode(
            "utf-8"
        )

    @require_scope("integration:read")
    def decrypt_stdio_env(
        self, mcp_integration: MCPIntegration
    ) -> dict[str, str] | None:
        """Decrypt and return stdio_env for an MCP integration."""
        if not mcp_integration.encrypted_stdio_env:
            return None
        if not is_set(mcp_integration.encrypted_stdio_env):
            return None
        decrypted = self._decrypt_token(mcp_integration.encrypted_stdio_env)
        if not decrypted:
            return None
        loaded = orjson.loads(decrypted)
        if not isinstance(loaded, dict):
            return None

        env: dict[str, str] = {}
        for key, value in loaded.items():
            if not isinstance(key, str) or not isinstance(value, str):
                return None
            env[key] = value
        return env

    @require_scope("integration:create", "integration:update", require_all=False)
    async def store_provider_config(
        self,
        *,
        provider_key: ProviderKey,
        client_id: str | None = None,
        client_secret: SecretStr | None = None,
        authorization_endpoint: str | None = None,
        token_endpoint: str | None = None,
        requested_scopes: list[str] | None = None,
    ) -> OAuthIntegration:
        """Store or update provider configuration (client credentials) for a workspace."""
        # Check if integration configuration already exists for this provider

        provider_impl = await self.resolve_provider_impl(provider_key=provider_key)
        normalized_scopes = self._normalize_scopes(requested_scopes)
        resolved_authorization, resolved_token = self._determine_endpoints(
            provider_impl,
            configured_authorization=authorization_endpoint,
            configured_token=token_endpoint,
        )

        if integration := await self.get_integration(provider_key=provider_key):
            # Update existing integration with client credentials (patch operation)
            if (
                client_id is None
                and client_secret is None
                and authorization_endpoint is None
                and token_endpoint is None
                and requested_scopes is None
            ):
                return integration

            if client_id is not None:
                integration.encrypted_client_id = self.encrypt_client_credential(
                    client_id
                )

            if client_secret is not None:
                integration.encrypted_client_secret = self.encrypt_client_credential(
                    client_secret.get_secret_value()
                )

            if client_id is not None or (
                client_secret is not None
                and integration.token_endpoint_auth_method == "none"
            ):
                # Replacing the OAuth client (or promoting a public client to
                # confidential) invalidates the saved auth method; rotating only
                # client_secret preserves it.
                integration.token_endpoint_auth_method = None

            integration.authorization_endpoint = self._validate_https_endpoint(
                authorization_endpoint
                or integration.authorization_endpoint
                or resolved_authorization,
                field_name="authorization_endpoint",
            )
            integration.token_endpoint = self._validate_https_endpoint(
                token_endpoint or integration.token_endpoint or resolved_token,
                field_name="token_endpoint",
            )

            if requested_scopes is not None:
                integration.requested_scopes = (
                    " ".join(normalized_scopes) if normalized_scopes else ""
                )

            self.session.add(integration)
            await self._commit_integration()
            await self.session.refresh(integration)

            self.logger.info(
                "Updated provider configuration",
                provider=provider_key,
                workspace_id=self.workspace_id,
            )

            return integration
        else:
            # Create new integration record with just client credentials
            # Access tokens will be added later during OAuth flow
            integration = OAuthIntegration(
                workspace_id=self.workspace_id,
                provider_id=provider_key.id,
                grant_type=provider_key.grant_type,
                encrypted_client_id=self.encrypt_client_credential(client_id)
                if client_id
                else None,
                encrypted_client_secret=self.encrypt_client_credential(
                    client_secret.get_secret_value()
                )
                if client_secret
                else None,
                use_workspace_credentials=True,
                # These will be populated during OAuth flow
                encrypted_access_token=b"",  # Placeholder, will be updated
                authorization_endpoint=self._validate_https_endpoint(
                    resolved_authorization,
                    field_name="authorization_endpoint",
                ),
                token_endpoint=self._validate_https_endpoint(
                    resolved_token,
                    field_name="token_endpoint",
                ),
                requested_scopes=(
                    " ".join(normalized_scopes)
                    if requested_scopes is not None
                    else None
                )
                if normalized_scopes
                else ("" if requested_scopes is not None else None),
            )

            self.session.add(integration)
            await self._commit_integration()
            await self.session.refresh(integration)

            self.logger.info(
                "Created provider configuration",
                provider=provider_key,
                workspace_id=self.workspace_id,
            )
            return integration

    def get_provider_config(
        self,
        *,
        integration: OAuthIntegration,
        provider_impl: type[BaseOAuthProvider] | None = None,
        default_scopes: list[str] | None = None,
    ) -> ProviderConfig | None:
        """Get decrypted client credentials for a provider."""

        if not integration or not integration.use_workspace_credentials:
            return None

        if not integration.encrypted_client_id:
            return None

        try:
            client_id = self.decrypt_client_credential(integration.encrypted_client_id)
            client_secret = (
                self.decrypt_client_credential(integration.encrypted_client_secret)
                if integration.encrypted_client_secret
                else None
            )
            authorization_endpoint, token_endpoint = self._determine_endpoints(
                provider_impl,
                configured_authorization=integration.authorization_endpoint,
                configured_token=integration.token_endpoint,
            )
            # Fall back to defaults only when scopes were never configured; an
            # explicitly empty stored set (DCR granted nothing) stays empty.
            parsed_scopes = self.parse_scopes(integration.requested_scopes)
            return ProviderConfig(
                client_id=client_id,
                client_secret=SecretStr(client_secret)
                if client_secret is not None
                else None,
                authorization_endpoint=authorization_endpoint,
                token_endpoint=token_endpoint,
                scopes=parsed_scopes if parsed_scopes is not None else default_scopes,
            )
        except InsecureOAuthEndpointError as e:
            self.logger.error(
                "Rejected insecure OAuth endpoint",
                provider=integration.provider_id,
                workspace_id=self.workspace_id,
                error=str(e),
            )
            return None
        except Exception as e:
            self.logger.error(
                "Failed to decrypt client credentials",
                provider=integration.provider_id,
                workspace_id=self.workspace_id,
                error=str(e),
            )
            return None

    @require_scope("integration:delete")
    async def remove_provider_config(self, *, provider_key: ProviderKey) -> bool:
        """Remove provider configuration (client credentials) for a workspace."""
        integration = await self.get_integration(provider_key=provider_key)

        if not integration:
            return False

        # If integration has tokens, just clear client credentials
        if is_set(integration.encrypted_access_token):
            integration.encrypted_client_id = None
            integration.encrypted_client_secret = None
            integration.use_workspace_credentials = False

            self.session.add(integration)
            await self.session.commit()

            self.logger.info(
                "Removed provider configuration, kept tokens",
                provider=provider_key,
                workspace_id=self.workspace_id,
            )
        else:
            # No tokens, remove entire integration record
            await self.session.delete(integration)
            await self.session.commit()

            self.logger.info(
                "Removed provider configuration completely",
                provider=provider_key,
                workspace_id=self.workspace_id,
            )

        return True

    def parse_scopes(self, scopes: str | None) -> list[str] | None:
        """Parse a space-separated string of scopes into a list of scopes.

        ``""`` is an explicit empty scope set (e.g. narrowed by a DCR echo)
        and parses to ``[]``; only ``None`` means unconfigured.
        """
        if scopes is None:
            return None
        return scopes.split(" ") if scopes else []

    async def _auto_create_mcp_integration_if_needed(
        self,
        *,
        integration: OAuthIntegration,
        provider_key: ProviderKey,
    ) -> None:
        """Auto-create MCP integration for MCP OAuth providers.

        When an OAuth integration is created/updated for an MCP provider,
        automatically create or update the corresponding MCPIntegration record.
        Only creates MCP integration if the OAuth integration is properly connected
        (has access tokens).
        """
        # Check if integration is properly connected (has access tokens)
        if not is_set(integration.encrypted_access_token):
            return

        # Check if provider is an MCP provider
        provider_impl = await self.resolve_provider_impl(provider_key=provider_key)
        if provider_impl is None:
            return

        is_mcp_provider = issubclass(provider_impl, MCPAuthProvider)
        if not is_mcp_provider:
            return
        mcp_provider_impl = provider_impl

        catalog_entry = get_platform_mcp_catalog_entry_by_provider_id(
            mcp_provider_impl.id,
            include_private=True,
        )
        mcp_integration: MCPIntegration | None = None
        if catalog_entry is not None:
            existing_catalog_mcp = await self.session.execute(
                select(MCPIntegration).where(
                    MCPIntegration.workspace_id == self.workspace_id,
                    MCPIntegration.catalog_slug == catalog_entry.slug,
                )
            )
            mcp_integration = existing_catalog_mcp.scalars().first()

        # Check if MCP integration already exists for this OAuth integration.
        # Legacy provider-generated rows predate catalog_slug, so they are
        # picked up here and stamped only after matching provider shape below.
        if mcp_integration is None:
            existing_mcp = await self.session.execute(
                select(MCPIntegration).where(
                    MCPIntegration.oauth_integration_id == integration.id,
                    MCPIntegration.workspace_id == self.workspace_id,
                )
            )
            mcp_integration = existing_mcp.scalars().first()

        if mcp_integration is None:
            # Create new MCP integration
            metadata = mcp_provider_impl.metadata

            # Use provider ID as slug to preserve underscores for icon mapping
            slug = mcp_provider_impl.id
            if await self._mcp_integration_slug_taken(slug):
                slug = await self._generate_mcp_integration_slug(
                    name=metadata.name,
                    requested_slug=mcp_provider_impl.id,
                    requested_slug_separator="_",
                )

            mcp_integration = MCPIntegration(
                workspace_id=self.workspace_id,
                # Keep provider metadata display names as-is (including "MCP" suffixes).
                name=metadata.name,
                description=metadata.description,
                slug=slug,
                catalog_slug=catalog_entry.slug if catalog_entry else None,
                server_uri=mcp_provider_impl.mcp_server_uri,
                auth_type=MCPAuthType.OAUTH2,
                oauth_integration_id=integration.id,
            )
            self.session.add(mcp_integration)
            await self._commit_integration()
            await self.session.refresh(mcp_integration)

            self.logger.info(
                "Auto-created MCP integration for MCP provider",
                mcp_integration_id=mcp_integration.id,
                provider=provider_key.id,
                oauth_integration_id=integration.id,
            )
        else:
            updated = False
            if (
                mcp_integration.tunnel_id is not None
                and mcp_integration.oauth_integration_id != integration.id
                and not self._is_custom_mcp_oauth_provider(integration.provider_id)
            ):
                # This provider's token calls don't go through the tunnel, so
                # the tunneled row keeps its own MCP OAuth connection.
                self.logger.warning(
                    "Not linking a tunneled MCP integration to a provider OAuth "
                    "connection",
                    mcp_integration_id=mcp_integration.id,
                    oauth_integration_id=integration.id,
                )
                return
            # Update existing MCP integration to ensure it references the OAuth integration
            if mcp_integration.oauth_integration_id != integration.id:
                mcp_integration.oauth_integration_id = integration.id
                updated = True
            if (
                catalog_entry is not None
                and mcp_integration.catalog_slug is None
                and self._mcp_integration_uses_provider_server(
                    mcp_integration,
                    mcp_provider_impl,
                )
                and self._mcp_integration_has_provider_slug(
                    mcp_integration,
                    mcp_provider_impl,
                )
            ):
                mcp_integration.catalog_slug = catalog_entry.slug
                updated = True
            if updated:
                self.session.add(mcp_integration)
                await self.session.commit()

                self.logger.info(
                    "Updated MCP integration OAuth reference",
                    mcp_integration_id=mcp_integration.id,
                    oauth_integration_id=integration.id,
                )

    async def _generate_mcp_integration_slug(
        self,
        *,
        name: str,
        requested_slug: str | None = None,
        requested_slug_separator: str = "-",
    ) -> str:
        """Generate a unique slug for an MCP integration."""
        if requested_slug:
            slug = (
                slugify(requested_slug, separator=requested_slug_separator)
                or uuid4().hex[:8]
            )
        else:
            slug = slugify(name, separator="-") or uuid4().hex[:8]
            catalog_slugs = {
                entry.slug
                for entry in get_platform_mcp_catalog_entries(include_private=True)
            }
            if slug in catalog_slugs:
                slug = f"{slug}-custom"

        if is_tracecat_registry_server_name(slug):
            slug = f"user-{slug}"

        # Truncate to max length, leaving room for suffix if needed
        max_base_length = MAX_SERVER_NAME_LENGTH - 4  # Reserve space for "-999"
        if len(slug) > max_base_length:
            slug = slug[:max_base_length].rstrip("-")

        candidate = slug
        suffix = 1
        while await self._mcp_integration_slug_taken(candidate):
            candidate = f"{slug}-{suffix}"
            suffix += 1
        return candidate

    async def _is_mcp_lifecycle_owned_oauth_integration(
        self, *, integration: OAuthIntegration
    ) -> bool:
        """Return whether OAuth integration is owned by MCP provider lifecycle."""
        if self._is_custom_mcp_oauth_provider(integration.provider_id):
            return True
        provider_impl = await self.resolve_provider_impl(
            provider_key=ProviderKey(
                id=integration.provider_id,
                grant_type=integration.grant_type,
            )
        )
        return bool(provider_impl and issubclass(provider_impl, MCPAuthProvider))

    async def _delete_mcp_integrations_for_oauth_integration(
        self, *, integration: OAuthIntegration
    ) -> int:
        """Delete MCP rows backed by a lifecycle-owned OAuth integration."""
        filters = [
            MCPIntegration.workspace_id == self.workspace_id,
            MCPIntegration.oauth_integration_id == integration.id,
            MCPIntegration.server_type == "http",
            MCPIntegration.auth_type == MCPAuthType.OAUTH2,
        ]
        # Custom MCP providers own every row linked to them; provider-backed rows
        # must additionally match the provider's server URI and generated slug.
        if not self._is_custom_mcp_oauth_provider(integration.provider_id):
            provider_impl = await self.resolve_provider_impl(
                provider_key=ProviderKey(
                    id=integration.provider_id,
                    grant_type=integration.grant_type,
                )
            )
            if provider_impl is None or not issubclass(provider_impl, MCPAuthProvider):
                return 0
            provider_slug = provider_impl.id
            escaped_provider_slug = self._escape_like_pattern(provider_slug)
            filters += [
                MCPIntegration.server_uri == provider_impl.mcp_server_uri,
                or_(
                    MCPIntegration.slug == provider_slug,
                    and_(
                        MCPIntegration.slug.like(
                            f"{escaped_provider_slug}-%", escape="\\"
                        ),
                        sa.func.substring(
                            MCPIntegration.slug, len(provider_slug) + 2
                        ).op("~")(r"^\d+$"),
                    ),
                ),
            ]

        candidate_mcp_integrations = (
            select(
                MCPIntegration.id.label("id"),
                sa.cast(MCPIntegration.id, sa.String).label("id_str"),
            )
            .where(*filters)
            .cte("candidate_mcp_integrations")
        )

        candidate_ids = select(
            sa.func.coalesce(
                sa.func.array_agg(candidate_mcp_integrations.c.id_str),
                sa.cast(sa.literal([]), sa.ARRAY(sa.String())),
            )
        ).scalar_subquery()
        candidate_exists = select(candidate_mcp_integrations.c.id).exists()

        pruned_preset_ids = (
            await self.session.scalars(
                update(AgentPreset)
                .where(
                    AgentPreset.workspace_id == self.workspace_id,
                    AgentPreset.deleted_at.is_(None),
                    AgentPreset.mcp_integrations.isnot(None),
                    candidate_exists,
                    AgentPreset.mcp_integrations.op("?|")(candidate_ids),
                )
                .values(
                    mcp_integrations=AgentPreset.mcp_integrations.op("-")(candidate_ids)
                )
                .returning(AgentPreset.id)
                .execution_options(synchronize_session="fetch")
            )
        ).all()
        await self._version_pruned_agent_presets(preset_ids=pruned_preset_ids)

        await self.session.execute(
            update(AgentSession)
            .where(
                AgentSession.workspace_id == self.workspace_id,
                AgentSession.mcp_integrations.isnot(None),
                candidate_exists,
                AgentSession.mcp_integrations.op("?|")(candidate_ids),
            )
            .values(
                mcp_integrations=AgentSession.mcp_integrations.op("-")(candidate_ids)
            )
            .execution_options(synchronize_session="fetch")
        )

        deleted = await self.session.scalars(
            sa.delete(MCPIntegration)
            .where(MCPIntegration.id.in_(select(candidate_mcp_integrations.c.id)))
            .returning(MCPIntegration.id)
            .execution_options(synchronize_session="fetch")
        )
        return len(deleted.all())

    async def _version_pruned_agent_presets(
        self, *, preset_ids: Sequence[uuid.UUID]
    ) -> None:
        """Create current versions for presets whose MCP refs were pruned."""
        if not preset_ids:
            return

        from tracecat.agent.preset.service import AgentPresetService

        preset_service = AgentPresetService(self.session, role=self.role)
        presets = await self.session.scalars(
            select(AgentPreset)
            .where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.deleted_at.is_(None),
                AgentPreset.id.in_(preset_ids),
            )
            .order_by(AgentPreset.id)
            .with_for_update()
        )

        for preset in presets:
            version = await preset_service._create_version_from_preset(
                preset,
                preset_locked=True,
            )
            preset.current_version_id = version.id
            self.session.add(preset)
        await self.session.flush()

    async def _mcp_integration_slug_taken(self, slug: str) -> bool:
        """Check if an MCP integration slug is already taken."""
        statement = select(MCPIntegration).where(
            MCPIntegration.workspace_id == self.workspace_id,
            MCPIntegration.slug == slug,
        )
        result = await self.session.execute(statement)
        return result.scalars().first() is not None

    @staticmethod
    def _resolve_catalog_connection_for_update(
        *,
        catalog_slug: str,
        server_type: MCPServerType,
        auth_type: MCPAuthType | None = None,
        server_uri: str | None = None,
    ) -> ResolvedCatalogConnection:
        """Rebind a changed connection on a catalog-backed row to its recipe."""
        entry = resolve_available_catalog_entry(catalog_slug)
        try:
            return resolve_catalog_connection(
                entry,
                server_type=server_type,
                auth_type=auth_type,
                server_uri=server_uri,
            )
        except CatalogConnectionError as exc:
            raise CatalogConnectionError(
                f"{exc} Disconnect and reconnect this server to pick a "
                f"currently supported {entry.name} connection option."
            ) from exc

    @staticmethod
    def _resolve_catalog_connection_for_create(
        params: MCPIntegrationCreate,
    ) -> ResolvedCatalogConnection | None:
        """Bind catalog-backed create params to one catalog connect recipe."""
        if params.catalog_slug is None:
            return None
        entry = resolve_available_catalog_entry(params.catalog_slug)
        return resolve_catalog_connection(
            entry,
            server_type=params.server_type,
            auth_type=(
                params.auth_type
                if isinstance(params, MCPHttpIntegrationCreate)
                else None
            ),
            server_uri=(
                params.server_uri
                if isinstance(params, MCPHttpIntegrationCreate)
                else None
            ),
        )

    @staticmethod
    def _validate_catalog_url_credentials(
        *, params: MCPIntegrationCreate, spec: MCPConnectionSpec
    ) -> None:
        """Enforce http(s):// on stdio_env values the catalog marks ``type: url``.

        The catalog row is the single source of truth for which values are
        URLs; only credentials it declares ``type: "url"`` are checked.
        """
        if not isinstance(params, MCPStdioIntegrationCreate) or not params.stdio_env:
            return
        IntegrationService._validate_stdio_env_url_keys(
            spec=spec, stdio_env=params.stdio_env
        )

    @staticmethod
    def _stdio_env_url_keys(specs: Iterable[MCPConnectionSpec]) -> set[str]:
        """Collect stdio_env keys any of ``specs`` declares ``type: url``."""
        return {
            cred.key
            for spec in specs
            for cred in spec.credentials
            if cred.type == "url" and cred.target == "stdio_env"
        }

    @staticmethod
    def _validate_stdio_env_url_keys(
        *, spec: MCPConnectionSpec, stdio_env: dict[str, str]
    ) -> None:
        """Validate stdio_env values for keys the catalog marks ``type: url``."""
        url_keys = IntegrationService._stdio_env_url_keys([spec])
        if url_keys:
            validate_url_credential_values(stdio_env, url_keys)

    def _validate_stdio_env_against_catalog(
        self, *, catalog_slug: str | None, stdio_env: dict[str, str]
    ) -> None:
        """Validate stdio_env URLs against the bound catalog row, if any.

        BYO rows (no ``catalog_slug``) declare no credential types, so there is
        nothing to validate. URL-typed keys are unioned across every spec the
        row offers (``connection_spec`` plus each ``connection_options`` spec):
        the update payload carries no server/auth discriminator to pin a single
        option, and a key the row marks ``type: url`` in any option must stay a
        URL on update.
        """
        if not catalog_slug:
            return
        catalog_entry = get_platform_mcp_catalog_entry_by_slug(
            catalog_slug, include_private=True
        )
        if catalog_entry is None:
            return
        specs: list[MCPConnectionSpec] = [
            option.connection_spec for option in catalog_entry.connection_options or []
        ]
        if catalog_entry.connection_spec is not None:
            specs.append(catalog_entry.connection_spec)
        url_keys = self._stdio_env_url_keys(specs)
        if url_keys:
            validate_url_credential_values(stdio_env, url_keys)

    @require_scope("integration:create", "integration:read")
    async def create_mcp_integration(
        self,
        *,
        params: MCPIntegrationCreate,
        resolved_catalog: ResolvedCatalogConnection | None = None,
    ) -> MCPIntegration:
        """Create a new MCP integration.

        ``resolved_catalog`` lets a caller that already bound the request to a
        catalog recipe pass it through, so one request resolves the catalog once.
        """
        if resolved_catalog is None:
            resolved_catalog = self._resolve_catalog_connection_for_create(params)
        if resolved_catalog is not None:
            self._validate_catalog_url_credentials(
                params=params, spec=resolved_catalog.spec
            )
        catalog_row = resolved_catalog.entry if resolved_catalog else None
        slug = await self._generate_mcp_integration_slug(
            name=params.name,
            requested_slug=catalog_row.slug if catalog_row else None,
        )

        # Normalize server-type specific fields using discriminator narrowing.
        server_uri: str | None = None
        auth_type = MCPAuthType.NONE
        oauth_integration_id: uuid.UUID | None = None
        encrypted_custom_credentials: bytes | None = None
        stdio_command: str | None = None
        stdio_args: list[str] | None = None
        encrypted_stdio_env: bytes | None = None
        tunnel_id: uuid.UUID | None = None

        if params.server_type == "http":
            # Validate OAuth integration if auth_type is oauth2
            if params.auth_type == MCPAuthType.OAUTH2:
                if not params.oauth_integration_id and params.catalog_slug is None:
                    raise ValueError(
                        "oauth_integration_id is required for OAuth 2.0 authentication"
                    )
                if params.oauth_integration_id:
                    oauth_integration = await self.session.get(
                        OAuthIntegration, params.oauth_integration_id
                    )
                    if (
                        not oauth_integration
                        or oauth_integration.workspace_id != self.workspace_id
                    ):
                        raise ValueError(
                            "OAuth integration not found or does not belong to workspace"
                        )

            server_uri = params.server_uri.strip()
            auth_type = params.auth_type
            oauth_integration_id = params.oauth_integration_id
            if params.tunnel_id is not None:
                await self._validate_mcp_tunnel(params.tunnel_id, server_uri)
                tunnel_id = params.tunnel_id
            if auth_type == MCPAuthType.OAUTH2:
                await self._validate_mcp_oauth_connection_route(
                    oauth_integration_id, tunnel_id
                )
            if (
                params.auth_type in {MCPAuthType.CUSTOM, MCPAuthType.OAUTH2}
                and params.custom_credentials
            ):
                custom_credentials = params.custom_credentials.get_secret_value()
                if custom_credentials:
                    require_header_expression_scope(custom_credentials, role=self.role)
                    encrypted_custom_credentials = self._encrypt_token(
                        custom_credentials
                    )
        else:
            self.validate_stdio_server_config(
                command=params.stdio_command,
                args=params.stdio_args,
                env=params.stdio_env,
            )
            stdio_command = params.stdio_command
            stdio_args = params.stdio_args
            if params.stdio_env:
                encrypted_stdio_env = self._encrypt_token(
                    orjson.dumps(params.stdio_env).decode()
                )

        mcp_integration = MCPIntegration(
            workspace_id=self.workspace_id,
            name=params.name.strip(),
            description=params.description.strip() if params.description else None,
            slug=slug,
            catalog_slug=catalog_row.slug if catalog_row else None,
            server_uri=server_uri,
            auth_type=auth_type,
            oauth_integration_id=oauth_integration_id,
            encrypted_headers=encrypted_custom_credentials,  # Reuse field for custom credentials
            server_type=params.server_type,
            stdio_command=stdio_command,
            stdio_args=stdio_args,
            encrypted_stdio_env=encrypted_stdio_env,
            timeout=params.timeout,
            tunnel_id=tunnel_id,
        )

        self.session.add(mcp_integration)
        await self._commit_integration()
        await self.session.refresh(mcp_integration)

        self.logger.info(
            "Created MCP integration",
            mcp_integration_id=mcp_integration.id,
            name=params.name,
            auth_type=auth_type,
            server_type=params.server_type,
        )

        return mcp_integration

    async def _mcp_oauth_integration_is_connected(
        self, *, mcp_integration: MCPIntegration
    ) -> bool:
        if mcp_integration.oauth_integration_id is None:
            return False
        oauth_integration = await self.session.get(
            OAuthIntegration, mcp_integration.oauth_integration_id
        )
        # CONNECTED covers "token present and alive (or refreshable)"; a
        # reauth_required row must fall through to the reconnect redirect.
        return bool(
            oauth_integration
            and oauth_integration.workspace_id == self.workspace_id
            and is_set(oauth_integration.encrypted_access_token)
            and oauth_integration.status == IntegrationStatus.CONNECTED
        )

    async def _start_existing_custom_mcp_oauth(
        self, *, mcp_integration: MCPIntegration
    ) -> PlatformMCPCatalogConnectResult | None:
        async with self._mcp_oauth_tunnel(mcp_integration):
            return await self._start_existing_custom_mcp_oauth_via_tunnel(
                mcp_integration=mcp_integration
            )

    async def _start_existing_custom_mcp_oauth_via_tunnel(
        self, *, mcp_integration: MCPIntegration
    ) -> PlatformMCPCatalogConnectResult | None:
        if (
            mcp_integration.oauth_integration_id is None
            or not mcp_integration.server_uri
        ):
            return None
        oauth_integration = await self.session.get(
            OAuthIntegration, mcp_integration.oauth_integration_id
        )
        if (
            oauth_integration is None
            or oauth_integration.workspace_id != self.workspace_id
            or not self._is_custom_mcp_oauth_provider(oauth_integration.provider_id)
        ):
            return None
        provider_config = self.get_provider_config(integration=oauth_integration)
        if provider_config is None or not provider_config.client_id:
            return None

        oauth_resource = self._catalog_mcp_oauth_resource(mcp_integration.catalog_slug)
        allowed_endpoint_hosts = self._catalog_mcp_allowed_endpoint_hosts(
            mcp_integration.catalog_slug
        )
        endpoints = await self._resolve_mcp_oauth_endpoints(
            server_uri=mcp_integration.server_uri,
            provider_config=provider_config,
            oauth_resource=oauth_resource,
            allowed_endpoint_hosts=allowed_endpoint_hosts,
        )
        client_secret = (
            provider_config.client_secret.get_secret_value()
            if provider_config.client_secret
            else None
        )
        if (
            oauth_integration.token_endpoint_auth_method is None
            and client_secret is not None
            and not endpoints.token_methods
        ):
            discovered_token_methods = await self._discover_mcp_token_methods(
                server_uri=mcp_integration.server_uri,
                oauth_resource=oauth_resource,
                allowed_endpoint_hosts=allowed_endpoint_hosts,
            )
            if (
                discovered_token_methods
                and "client_secret_basic" not in discovered_token_methods
            ):
                endpoints = replace(endpoints, token_methods=discovered_token_methods)
        # Reconnect reuses the registered client, so stored scopes go out
        # verbatim; legacy NULL rows still expand with offline_access.
        requested_scopes = mcp_requested_scopes(
            scopes=provider_config.scopes,
            scopes_supported=endpoints.scopes_supported,
            expand=provider_config.scopes is None,
        )
        self.logger.info(
            "Reconnecting custom MCP OAuth integration",
            provider_id=oauth_integration.provider_id,
            scopes_supported=endpoints.scopes_supported,
            requested_scopes=requested_scopes,
        )
        oauth_connect = await self._start_custom_mcp_oauth_authorization(
            integration=oauth_integration,
            server_uri=mcp_integration.server_uri,
            endpoints=endpoints,
            registration=MCPOAuthRegistrationResult(
                client_id=provider_config.client_id,
                client_secret=client_secret,
                auth_method=oauth_integration.token_endpoint_auth_method,
            ),
            requested_scopes=requested_scopes,
            authorize_params=self._catalog_mcp_authorize_params(
                mcp_integration.catalog_slug
            ),
        )
        return PlatformMCPCatalogConnectResult(
            mcp_integration=mcp_integration,
            oauth_connect=oauth_connect,
        )

    @require_scope("integration:create", "integration:read")
    async def connect_platform_mcp_catalog(
        self, *, catalog_slug: str, connection_option_id: str | None = None
    ) -> PlatformMCPCatalogConnectResult:
        """Create or return the workspace MCP row for a catalog entry.

        Runtime catalog recipes are the primary path. Provider-backed OAuth is
        retained as an exception/legacy fallback for rows without a generic
        connection spec.

        This request carries no connection fields, so the recipe cannot be
        inferred: the caller names the option it offered, else the catalog's
        declared default applies.
        """
        catalog = resolve_available_catalog_entry(catalog_slug)
        connection = self._resolve_catalog_connect_option(
            catalog, connection_option_id=connection_option_id
        )
        spec = connection.spec if connection else None

        existing = await self._get_mcp_integration_by_catalog(catalog)
        if existing is not None:
            if existing.auth_type == MCPAuthType.OAUTH2:
                if await self._mcp_oauth_integration_is_connected(
                    mcp_integration=existing
                ):
                    return PlatformMCPCatalogConnectResult(mcp_integration=existing)
                if custom_connect := await self._start_existing_custom_mcp_oauth(
                    mcp_integration=existing
                ):
                    return custom_connect
                if spec and spec.server_type == "http" and existing.server_uri:
                    return await self.connect_mcp_oauth_discovery(
                        params=MCPHttpIntegrationCreate(
                            name=existing.name,
                            description=existing.description,
                            timeout=existing.timeout or 30,
                            catalog_slug=catalog.slug,
                            server_type="http",
                            server_uri=existing.server_uri,
                            auth_type=MCPAuthType.OAUTH2,
                            tunnel_id=existing.tunnel_id,
                        ),
                        resolved_catalog=connection,
                        existing_mcp_integration=existing,
                    )
                if provider_connect := await self._start_catalog_provider_oauth(
                    catalog=catalog,
                    existing_mcp_integration=existing,
                ):
                    return provider_connect
            return PlatformMCPCatalogConnectResult(mcp_integration=existing)

        if (
            connection is not None
            and spec is not None
            and spec.server_type == "http"
            and spec.auth_type == MCPAuthType.OAUTH2
        ):
            if self._catalog_requires_user_config(spec):
                raise ValueError(
                    f"{catalog.name} requires configuration before connect"
                )
            return await self.connect_mcp_oauth_discovery(
                params=MCPHttpIntegrationCreate(
                    name=catalog.name,
                    description=catalog.description,
                    timeout=30,
                    catalog_slug=catalog.slug,
                    server_type="http",
                    server_uri=spec.server_uri,
                    auth_type=MCPAuthType.OAUTH2,
                ),
                resolved_catalog=connection,
            )

        if connection is not None and spec is not None:
            params = self._catalog_connect_create_params(catalog=catalog, spec=spec)
            return PlatformMCPCatalogConnectResult(
                mcp_integration=await self.create_mcp_integration(
                    params=params, resolved_catalog=connection
                ),
                created=True,
            )

        if provider_connect := await self._start_catalog_provider_oauth(
            catalog=catalog
        ):
            return provider_connect

        raise ValueError(f"{catalog.name} is not connectable yet")

    async def _start_catalog_provider_oauth(
        self,
        *,
        catalog: PlatformMCPCatalogEntry,
        existing_mcp_integration: MCPIntegration | None = None,
    ) -> PlatformMCPCatalogConnectResult | None:
        provider_id = catalog.provider_id
        if not provider_id:
            return None
        provider_key = ProviderKey(
            id=provider_id,
            grant_type=OAuthGrantType.AUTHORIZATION_CODE,
        )
        provider_impl = await self.resolve_provider_impl(provider_key=provider_key)
        if provider_impl is None:
            raise ValueError(f"Provider {provider_id} not found")
        if not issubclass(provider_impl, MCPAuthProvider):
            raise ValueError(f"Provider {provider_id} is not an MCP OAuth provider")
        oauth_connect = await self.start_authorization_code_connect(
            provider_key=provider_key,
            provider_impl=cast(type[AuthorizationCodeOAuthProvider], provider_impl),
        )
        return PlatformMCPCatalogConnectResult(
            mcp_integration=existing_mcp_integration,
            oauth_connect=oauth_connect,
        )

    async def _get_mcp_integration_by_catalog(
        self, catalog: PlatformMCPCatalogEntry
    ) -> MCPIntegration | None:
        """Return this workspace's MCP row for a catalog template, if present."""
        statement = select(MCPIntegration).where(
            MCPIntegration.workspace_id == self.workspace_id,
            MCPIntegration.catalog_slug == catalog.slug,
        )
        result = await self.session.execute(statement)
        # A row bound during a rolling deploy may carry a recipe this entry no
        # longer offers (e.g. stdio on a now HTTP-only slug). Such a row is a
        # custom server and must not shadow the hosted replacement.
        for mcp_integration in result.scalars():
            if catalog_binding_is_current(
                catalog_slug=catalog.slug, server_type=mcp_integration.server_type
            ):
                return mcp_integration

        # Legacy rows predate the ``catalog_slug`` column, so they carry no
        # marker. Adopt a null-slug row only when its slug matches the catalog
        # slug AND its server config matches the catalog recipe, then heal it
        # in place. The recipe check prevents a coincidentally same-named custom
        # integration from being hijacked as a platform row.
        connection = self._resolve_catalog_connect_option(catalog)
        spec = connection.spec if connection else None
        if spec is not None:
            legacy = (
                (
                    await self.session.execute(
                        select(MCPIntegration).where(
                            MCPIntegration.workspace_id == self.workspace_id,
                            MCPIntegration.catalog_slug.is_(None),
                            MCPIntegration.slug == catalog.slug,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if legacy is not None and self._mcp_integration_matches_catalog_recipe(
                legacy, spec
            ):
                legacy.catalog_slug = catalog.slug
                self.session.add(legacy)
                await self.session.commit()
                await self.session.refresh(legacy)
                self.logger.info(
                    "Adopted legacy MCP integration into catalog",
                    mcp_integration_id=legacy.id,
                    catalog_slug=catalog.slug,
                )
                return legacy

        provider_id = catalog.provider_id
        if not provider_id:
            return None
        mcp_provider_impl = get_provider_class(
            ProviderKey(id=provider_id, grant_type=OAuthGrantType.AUTHORIZATION_CODE)
        )
        if mcp_provider_impl is None or not issubclass(
            mcp_provider_impl, MCPAuthProvider
        ):
            return None
        statement = (
            select(MCPIntegration)
            .join(
                OAuthIntegration,
                OAuthIntegration.id == MCPIntegration.oauth_integration_id,
            )
            .where(
                MCPIntegration.workspace_id == self.workspace_id,
                OAuthIntegration.provider_id == provider_id,
            )
        )
        result = await self.session.execute(statement)
        return next(
            (
                mcp_integration
                for mcp_integration in result.scalars()
                if self._mcp_integration_uses_provider_server(
                    mcp_integration,
                    mcp_provider_impl,
                )
                and self._mcp_integration_has_provider_slug(
                    mcp_integration,
                    mcp_provider_impl,
                )
            ),
            None,
        )

    @staticmethod
    def _resolve_catalog_connect_option(
        catalog: PlatformMCPCatalogEntry,
        *,
        connection_option_id: str | None = None,
    ) -> ResolvedCatalogConnection | None:
        """Bind a catalog row to the recipe one-click Connect uses.

        The request carries no connection fields, so the recipe is either the
        option the caller names or the catalog's declared default.
        """
        options = connect_options(catalog)
        if connection_option_id:
            option = next(
                (option for option in options if option.id == connection_option_id),
                None,
            )
            if option is None:
                raise CatalogConnectionError(
                    f"Connection option {connection_option_id!r} does not exist "
                    f"for {catalog.name}"
                )
            return ResolvedCatalogConnection(entry=catalog, option=option)

        default_option = next(
            (
                option
                for option in options
                if option.connection_spec == catalog.connection_spec
            ),
            None,
        )
        if default_option is None:
            return None
        return ResolvedCatalogConnection(entry=catalog, option=default_option)

    @classmethod
    def _catalog_mcp_oauth_resource(cls, catalog_slug: str | None) -> str | None:
        """Return a catalog-pinned OAuth resource for a saved MCP integration."""
        if catalog_slug is None:
            return None
        catalog = get_platform_mcp_catalog_entry_by_slug(
            catalog_slug, include_private=True
        )
        if catalog is None:
            return None
        if not isinstance(catalog.connection_spec, MCPHTTPOAuth2ConnectionSpec):
            return None
        return catalog.connection_spec.oauth_resource

    @classmethod
    def _catalog_mcp_authorize_params(cls, catalog_slug: str | None) -> dict[str, str]:
        """Return catalog-pinned authorize parameters for a saved MCP integration.

        A saved row does not record which connection option it came from, so
        the default spec and every option spec are scanned; the first OAuth
        spec that pins parameters wins.
        """
        if catalog_slug is None:
            return {}
        catalog = get_platform_mcp_catalog_entry_by_slug(
            catalog_slug, include_private=True
        )
        if catalog is None:
            return {}
        specs = [
            catalog.connection_spec,
            *(option.connection_spec for option in catalog.connection_options or []),
        ]
        for spec in specs:
            if (
                isinstance(spec, MCPHTTPOAuth2ConnectionSpec)
                and spec.oauth_authorize_params
            ):
                return spec.oauth_authorize_params
        return {}

    @classmethod
    def _catalog_mcp_allowed_endpoint_hosts(
        cls, catalog_slug: str | None
    ) -> frozenset[str]:
        """Return OAuth endpoint hosts pinned by a catalog entry for discovery."""
        if catalog_slug is None:
            return frozenset()
        catalog = get_platform_mcp_catalog_entry_by_slug(
            catalog_slug, include_private=True
        )
        if catalog is None:
            return frozenset()
        specs = [
            catalog.connection_spec,
            *(option.connection_spec for option in catalog.connection_options or []),
        ]
        return frozenset(
            hostname
            for spec in specs
            if isinstance(spec, MCPHTTPOAuth2ConnectionSpec)
            for endpoint in (
                spec.oauth_authorization_endpoint,
                spec.oauth_token_endpoint,
            )
            if endpoint and (hostname := urlparse(endpoint).hostname)
        )

    @staticmethod
    def _catalog_requires_user_config(spec: MCPConnectionSpec) -> bool:
        """Whether direct Connect lacks enough endpoint data to create a row."""
        server_uri = spec.server_uri if spec.server_type == "http" else None
        if server_uri and _CATALOG_PLACEHOLDER_RE.search(server_uri):
            return True
        required_config_targets = {"server_uri", "oauth_client"}
        return any(
            credential.required and credential.target in required_config_targets
            for credential in spec.credentials
        ) or any(
            field.required and field.target in required_config_targets
            for field in spec.config_fields
        )

    @staticmethod
    def _catalog_stdio_command(spec: MCPConnectionSpec) -> tuple[str, list[str]]:
        """Pick a supported stdio command from a catalog spec."""
        if spec.server_type != "stdio":
            return "", []
        for package in spec.packages:
            if package.command in ALLOWED_MCP_COMMANDS:
                return package.command, package.args
        if spec.stdio_command and spec.stdio_command in ALLOWED_MCP_COMMANDS:
            return spec.stdio_command, spec.stdio_args
        return "", spec.stdio_args

    @classmethod
    def _catalog_connect_create_params(
        cls,
        *,
        catalog: PlatformMCPCatalogEntry,
        spec: MCPConnectionSpec,
    ) -> MCPIntegrationCreate:
        """Build create params for a catalog row that needs no user input."""
        if cls._catalog_requires_user_config(spec):
            raise ValueError(f"{catalog.name} requires configuration before connect")

        if spec.server_type == "http":
            if spec.auth_type == MCPAuthType.OAUTH2:
                raise ValueError(f"{catalog.name} requires OAuth before connect")
            return MCPHttpIntegrationCreate(
                name=catalog.name,
                description=catalog.description,
                timeout=30,
                catalog_slug=catalog.slug,
                server_type="http",
                server_uri=spec.server_uri,
                auth_type=spec.auth_type,
            )

        command, args = cls._catalog_stdio_command(spec)
        if not command:
            raise ValueError(f"{catalog.name} requires configuration before connect")
        return MCPStdioIntegrationCreate(
            name=catalog.name,
            description=catalog.description,
            timeout=30,
            catalog_slug=catalog.slug,
            server_type="stdio",
            stdio_command=command,
            stdio_args=args or None,
        )

    @classmethod
    def _mcp_integration_matches_catalog_recipe(
        cls, mcp_integration: MCPIntegration, spec: MCPConnectionSpec
    ) -> bool:
        """Whether a row's server config matches a catalog recipe.

        Used to adopt legacy (null ``catalog_slug``) rows: a matching server
        type and auth type plus, for http, the same host (or a placeholder
        recipe where the user supplies the host) or, for stdio, the same
        launch command. This guards against hijacking a coincidentally
        same-named custom row that points somewhere else or authenticates
        differently (e.g. a header-auth row adopted as an OAuth catalog row
        would show connected instead of prompting for OAuth setup).
        """
        if mcp_integration.server_type != spec.server_type:
            return False
        if mcp_integration.auth_type != spec.auth_type:
            return False

        if spec.server_type == "http":
            recipe_uri = spec.server_uri or ""
            # Placeholder recipes (user supplies the host) can't be matched by
            # host, so the slug + server-type agreement is the strongest signal.
            if not recipe_uri or _CATALOG_PLACEHOLDER_RE.search(recipe_uri):
                return True
            recipe_host = urlparse(recipe_uri).hostname
            row_host = urlparse(mcp_integration.server_uri or "").hostname
            return recipe_host is not None and recipe_host == row_host

        recipe_command, _ = cls._catalog_stdio_command(spec)
        if not recipe_command:
            return False
        return mcp_integration.stdio_command == recipe_command

    @staticmethod
    def _mcp_integration_uses_provider_server(
        mcp_integration: MCPIntegration, provider_impl: type[MCPAuthProvider]
    ) -> bool:
        return (
            mcp_integration.server_type == "http"
            and mcp_integration.auth_type == MCPAuthType.OAUTH2
            and mcp_integration.server_uri == provider_impl.mcp_server_uri
        )

    @staticmethod
    def _mcp_integration_has_provider_slug(
        mcp_integration: MCPIntegration, provider_impl: type[MCPAuthProvider]
    ) -> bool:
        provider_slug = provider_impl.id
        if mcp_integration.slug == provider_slug:
            return True
        suffix = mcp_integration.slug.removeprefix(f"{provider_slug}-")
        return suffix != mcp_integration.slug and suffix.isdigit()

    def _is_platform_managed_mcp_integration(
        self, mcp_integration: MCPIntegration
    ) -> bool:
        """Whether an MCP integration is owned by the MCP OAuth provider lifecycle.

        Platform-managed rows are auto-created by ``MCPAuthProvider`` flows in
        ``_auto_create_mcp_integration_if_needed`` or created from catalog
        recipes carrying a ``catalog_slug`` marker. A marker whose recipe no
        longer exists for the row's transport is stale and does not count,
        so the row surfaces as a custom server instead of disappearing.
        """
        if mcp_integration.catalog_slug is not None and catalog_binding_is_current(
            catalog_slug=mcp_integration.catalog_slug,
            server_type=mcp_integration.server_type,
        ):
            return True

        oauth_integration = mcp_integration.oauth_integration
        if oauth_integration is None:
            return False
        provider_impl = get_provider_class(
            ProviderKey(
                id=oauth_integration.provider_id,
                grant_type=oauth_integration.grant_type,
            )
        )
        return bool(
            provider_impl
            and issubclass(provider_impl, MCPAuthProvider)
            and self._mcp_integration_uses_provider_server(
                mcp_integration,
                cast(type[MCPAuthProvider], provider_impl),
            )
            and self._mcp_integration_has_provider_slug(
                mcp_integration,
                cast(type[MCPAuthProvider], provider_impl),
            )
        )

    async def list_mcp_integrations(
        self, *, source: MCPIntegrationSource | None = None
    ) -> Sequence[MCPIntegration]:
        """List MCP integrations for the workspace, optionally filtered by source."""
        statement = select(MCPIntegration).where(
            MCPIntegration.workspace_id == self.workspace_id
        )
        result = await self.session.execute(statement)
        integrations = result.scalars().all()
        if source is None:
            return integrations
        want_platform = source == "platform"
        return [
            mcp
            for mcp in integrations
            if self._is_platform_managed_mcp_integration(mcp) == want_platform
        ]

    @staticmethod
    def _mcp_integration_state_from_token(
        *,
        mcp_integration: MCPIntegration,
        token_state: OAuthTokenState | None,
        oauth_grant_type: OAuthGrantType | None,
    ) -> PlatformMCPCatalogState:
        if mcp_integration.auth_type == MCPAuthType.OAUTH2:
            if token_state is None or not (
                token_state.encrypted_access_token is not None
                and is_set(token_state.encrypted_access_token)
            ):
                return "configured"
            if (
                oauth_grant_type == OAuthGrantType.AUTHORIZATION_CODE
                and credential_reauth_required(
                    has_refresh_token=token_state.encrypted_refresh_token is not None
                    and is_set(token_state.encrypted_refresh_token),
                    expires_at=token_state.expires_at,
                )
            ):
                return "reauth_required"
        if mcp_integration.tools is None:
            return "configured"
        return "connected"

    async def _mcp_oauth_states_by_id(
        self, mcp_integrations: Sequence[MCPIntegration]
    ) -> dict[uuid.UUID, MCPOAuthConnectionState]:
        oauth_integration_ids = {
            oauth_integration_id
            for mcp_integration in mcp_integrations
            if mcp_integration.auth_type == MCPAuthType.OAUTH2
            and (oauth_integration_id := mcp_integration.oauth_integration_id)
            is not None
        }
        if not oauth_integration_ids:
            return {}

        result = await self.session.execute(
            select(
                OAuthIntegration.id,
                OAuthIntegration.encrypted_access_token,
                OAuthIntegration.encrypted_refresh_token,
                OAuthIntegration.expires_at,
                OAuthIntegration.grant_type,
            ).where(
                OAuthIntegration.workspace_id == self.workspace_id,
                OAuthIntegration.id.in_(oauth_integration_ids),
            )
        )
        return {
            row_id: MCPOAuthConnectionState(
                token_state=OAuthTokenState(access_token, refresh_token, expires_at),
                grant_type=grant_type,
            )
            for (
                row_id,
                access_token,
                refresh_token,
                expires_at,
                grant_type,
            ) in result.tuples().all()
        }

    async def mcp_oauth_authorization_pending(
        self, *, mcp_integration: MCPIntegration
    ) -> bool:
        """Whether an OAUTH2 MCP integration is still awaiting its OAuth callback.

        True when the linked OAuth integration has no stored access token yet,
        i.e. the user has not completed the authorization redirect. Used to skip
        connect/save verification until a token exists; the OAuth callback runs
        its own verification after the token exchange.
        """
        if mcp_integration.auth_type != MCPAuthType.OAUTH2:
            return False
        oauth_integration_id = mcp_integration.oauth_integration_id
        if oauth_integration_id is None:
            return True
        oauth_states_by_id = await self._mcp_oauth_states_by_id([mcp_integration])
        oauth_state = oauth_states_by_id.get(oauth_integration_id)
        encrypted_access_token = (
            oauth_state.token_state.encrypted_access_token if oauth_state else None
        )
        return not (
            encrypted_access_token is not None and is_set(encrypted_access_token)
        )

    async def mcp_integration_state(
        self, *, mcp_integration: MCPIntegration
    ) -> PlatformMCPCatalogState:
        oauth_states_by_id = await self._mcp_oauth_states_by_id([mcp_integration])
        oauth_integration_id = mcp_integration.oauth_integration_id
        oauth_state = (
            oauth_states_by_id.get(oauth_integration_id)
            if oauth_integration_id is not None
            else None
        )
        return self._mcp_integration_state_from_token(
            mcp_integration=mcp_integration,
            token_state=oauth_state.token_state if oauth_state else None,
            oauth_grant_type=oauth_state.grant_type if oauth_state else None,
        )

    async def list_mcp_integrations_with_state(
        self, *, source: MCPIntegrationSource | None = None
    ) -> Sequence[MCPIntegrationWithState]:
        """List MCP integrations with OAuth-backed connection state."""
        integrations = await self.list_mcp_integrations(source=source)
        oauth_states_by_id = await self._mcp_oauth_states_by_id(integrations)
        items: list[MCPIntegrationWithState] = []
        for integration in integrations:
            oauth_integration_id = integration.oauth_integration_id
            oauth_state = (
                oauth_states_by_id.get(oauth_integration_id)
                if oauth_integration_id is not None
                else None
            )
            items.append(
                MCPIntegrationWithState(
                    integration=integration,
                    state=self._mcp_integration_state_from_token(
                        mcp_integration=integration,
                        token_state=oauth_state.token_state if oauth_state else None,
                        oauth_grant_type=(
                            oauth_state.grant_type if oauth_state else None
                        ),
                    ),
                )
            )
        return items

    async def get_mcp_integration(
        self, *, mcp_integration_id: uuid.UUID, for_update: bool = False
    ) -> MCPIntegration | None:
        """Get an MCP integration by ID.

        Pass ``for_update=True`` to lock the row (``SELECT ... FOR UPDATE``)
        before a read-modify-write of the ``tools`` JSON blob. The blob is
        rewritten wholesale, so concurrent writers (e.g. a policy toggle racing
        connection verification) must serialize or one commit silently drops the
        other's changes to unrelated tools.
        """
        statement = select(MCPIntegration).where(
            MCPIntegration.id == mcp_integration_id,
            MCPIntegration.workspace_id == self.workspace_id,
        )
        if for_update:
            statement = statement.with_for_update()
        result = await self.session.execute(statement)
        return result.scalars().first()

    async def get_mcp_integrations(
        self, mcp_integration_ids: Iterable[uuid.UUID]
    ) -> Sequence[MCPIntegration]:
        """Get the MCP integrations with these IDs in this workspace."""
        statement = select(MCPIntegration).where(
            MCPIntegration.id.in_(list(mcp_integration_ids)),
            MCPIntegration.workspace_id == self.workspace_id,
        )
        result = await self.session.execute(statement)
        return result.scalars().all()

    async def _probe_mcp_http_server(
        self, mcp_integration: MCPIntegration
    ) -> list[MCPToolSummary]:
        """Resolve an HTTP MCP config and list the server's tools.

        Side-effect free.

        Raises:
            MCPConnectionVerificationError: If the config cannot be resolved,
                the connection times out, or the server is unreachable.
        """
        # Imported lazily: fastmcp's dependencies install a global beartype
        # import hook that breaks Temporal's workflow sandbox in processes
        # that import this module (e.g. the executor worker).
        from tracecat.agent.mcp.user_client import list_remote_mcp_tools

        masks = SecretMaskCollector()
        mask_token = ctx_secret_masks.set(masks)
        try:
            server_config = await self.resolve_mcp_http_server_config(mcp_integration)
            masks.observe(server_config.get("headers", {}))
            timeout = mcp_integration.timeout or MCP_TEST_CONNECTION_TIMEOUT_CAP
            server_config["timeout"] = min(timeout, MCP_TEST_CONNECTION_TIMEOUT_CAP)
            # The transport timeout only covers reads; the outer timeout guards
            # connect-phase hangs as well.
            async with asyncio.timeout(MCP_TEST_CONNECTION_TIMEOUT_CAP + 5):
                return await list_remote_mcp_tools(server_config)
        except MCPConfigurationError as e:
            error = MCPConnectionVerificationError(
                "MCP integration is not configured correctly",
                sanitize_urls_in_text(masks.redact(str(e))),
            )
        except TimeoutError as e:
            error = MCPConnectionVerificationError(
                "Connection to the MCP server timed out",
                sanitize_urls_in_text(masks.redact(str(e))) or "Timed out",
            )
        except Exception as e:
            # Transport errors can echo the full request URL, including
            # userinfo or query-string secrets — sanitize before this text
            # reaches logs or API error responses. Mask first: sanitizing can
            # rewrite a URL-shaped header value so the exact mask misses it.
            error = MCPConnectionVerificationError(
                "Failed to connect to the MCP server",
                sanitize_urls_in_text(masks.redact(str(e))),
            )
        finally:
            ctx_secret_masks.reset(mask_token)
        raise error

    async def _probe_mcp_stdio_server(
        self, mcp_integration: MCPIntegration
    ) -> list[MCPToolSummary]:
        """Run a saved stdio MCP integration probe on the executor sandbox."""
        if mcp_integration.server_type != "stdio":
            raise MCPConnectionVerificationError(
                "Only stdio MCP servers can be probed with the stdio verifier"
            )
        if mcp_integration.id is None:
            raise MCPConnectionVerificationError("MCP integration must be saved first")

        client = await get_temporal_client()
        workflow_id = build_stdio_mcp_probe_workflow_id(
            workspace_id=self.workspace_id,
            mcp_integration_id=mcp_integration.id,
        )
        try:
            result = await client.execute_workflow(
                StdioMCPProbeWorkflow.run,
                StdioMCPProbeWorkflowInput(
                    mcp_integration_id=mcp_integration.id,
                    role=self.role,
                ),
                id=workflow_id,
                task_queue=config.TRACECAT__AGENT_QUEUE,
                priority=org_priority(self.role.organization_id),
                run_timeout=timedelta(seconds=MCP_STDIO_PROBE_TIMEOUT_CAP + 90),
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING,
            )
        except WorkflowFailureError as exc:
            if self._exception_chain_contains(exc, TerminatedError):
                raise MCPConnectionVerificationError(
                    "Stdio MCP verification was superseded by a newer verification",
                    "Superseded by a newer verification",
                ) from exc
            raise MCPConnectionVerificationError(
                "Failed to run stdio MCP probe",
                sanitize_urls_in_text(str(exc)),
            ) from exc
        except Exception as exc:
            raise MCPConnectionVerificationError(
                "Failed to start stdio MCP probe",
                sanitize_urls_in_text(str(exc)),
            ) from exc

        if not result.success:
            raise MCPConnectionVerificationError(
                result.message,
                sanitize_urls_in_text(result.error or result.message),
            )
        return result.tools

    async def persist_mcp_integration_tools(
        self,
        *,
        mcp_integration_id: uuid.UUID,
        discovered_tools: Sequence[MCPToolSummary],
        previous_tools: list[dict[str, Any]] | None = None,
    ) -> list[MCPToolSummary]:
        """Persist discovered MCP tools while preserving stored per-tool policy.

        The probe runs unlocked. This method takes the row lock before rewriting
        the tools blob so policy updates and verification commits serialize.
        """
        mcp_integration = await self.get_mcp_integration(
            mcp_integration_id=mcp_integration_id,
            for_update=True,
        )
        if mcp_integration is None:
            raise TracecatNotFoundError("MCP integration not found")

        merge_base_tools = (
            previous_tools if previous_tools is not None else mcp_integration.tools
        )
        merged_tools = self._merge_mcp_tool_summaries(
            discovered_tools,
            merge_base_tools,
            mcp_integration_id=mcp_integration.id,
        )
        mcp_integration.tools = [tool.model_dump() for tool in merged_tools]
        # Force an UPDATE even if names/descriptions match so updated_at bumps
        # and remote workers miss stale cached inputSchemas after re-verify.
        flag_modified(mcp_integration, "tools")
        self.session.add(mcp_integration)
        await self.session.commit()
        await self.session.refresh(mcp_integration)
        self.logger.info(
            "MCP integration tools persisted",
            mcp_integration_id=str(mcp_integration.id),
            tool_count=len(discovered_tools),
        )
        return merged_tools

    async def test_mcp_http_connection(
        self, *, params: MCPHttpIntegrationTestConnectionRequest
    ) -> MCPIntegrationTestConnectionResponse:
        """Test connectivity against an unsaved HTTP MCP configuration.

        Fully ephemeral: nothing is persisted and a failure never touches the
        stored verification state of any existing integration. When
        ``params.mcp_integration_id`` references an existing row, its stored
        secrets back-fill fields the caller left blank — but only for callers
        with ``integration:update``. This route is reachable with
        ``integration:create`` alone; without the back-fill guard a create-only
        caller could pair a saved integration id with an attacker-controlled
        ``server_uri`` and have the probe send the stored API key or OAuth
        bearer token to that host if this route is ever exposed without the
        update permission that currently guards stored credential reuse.
        """
        existing: MCPIntegration | None = None
        if params.mcp_integration_id is not None:
            existing = await self.get_mcp_integration(
                mcp_integration_id=params.mcp_integration_id
            )

        # Reusing a saved integration's stored secrets is an update-scoped
        # operation. Without integration:update, ignore the existing row's
        # secrets so the probe runs with only caller-supplied credentials.
        can_reuse_stored_secrets = (
            existing is not None
            and self.role.scopes is not None
            and has_scope(self.role.scopes, "integration:update")
        )
        reusable = existing if can_reuse_stored_secrets else None

        if params.custom_header_patch is not None:
            switching_custom_to_oauth = (
                reusable is not None
                and reusable.auth_type == MCPAuthType.CUSTOM
                and params.auth_type == MCPAuthType.OAUTH2
            )
            try:
                merged_credentials = self._resolve_mcp_header_patch(
                    params.custom_header_patch,
                    stored=reusable
                    if (
                        reusable is not None
                        and reusable.server_type == "http"
                        and not switching_custom_to_oauth
                    )
                    else None,
                )
            except ValueError as e:
                return MCPIntegrationTestConnectionResponse(
                    success=False,
                    mcp_integration_id=params.mcp_integration_id,
                    message="Failed to connect to the MCP server",
                    error=str(e),
                )
            params = params.model_copy(
                update={
                    "custom_credentials": merged_credentials,
                    "custom_header_patch": None,
                }
            )
        if params.custom_credentials is not None:
            # An explicit empty string means "test without stored headers"
            # (the user cleared the credentials editor) — mirror the update
            # path, which maps "" to no headers rather than back-filling.
            raw_credentials = params.custom_credentials.get_secret_value()
            if raw_credentials:
                require_header_expression_scope(raw_credentials, role=self.role)
            encrypted_headers = (
                self._encrypt_token(raw_credentials) if raw_credentials else None
            )
        else:
            encrypted_headers = reusable.encrypted_headers if reusable else None
        oauth_integration_id = params.oauth_integration_id or (
            reusable.oauth_integration_id if reusable else None
        )
        if params.tunnel_id is not None:
            await self._validate_mcp_tunnel(params.tunnel_id, params.server_uri)
        if params.auth_type == MCPAuthType.OAUTH2:
            # The probe may refresh the shared token, so it must not pick a
            # route the connection's other servers don't use.
            await self._validate_mcp_oauth_connection_route(
                oauth_integration_id,
                params.tunnel_id,
                exclude_mcp_integration_id=params.mcp_integration_id,
            )
        # Transient row used purely for config resolution — never added to the
        # session, so it is never persisted.
        transient = MCPIntegration(
            id=uuid4(),
            workspace_id=self.workspace_id,
            name=existing.name if existing else "MCP connection test",
            slug=existing.slug if existing else "mcp-connection-test",
            server_type="http",
            server_uri=params.server_uri,
            auth_type=params.auth_type,
            oauth_integration_id=oauth_integration_id,
            encrypted_headers=encrypted_headers,
            timeout=params.timeout,
            tunnel_id=params.tunnel_id,
        )

        try:
            tools = await self._probe_mcp_http_server(transient)
        except MCPConnectionVerificationError as e:
            return MCPIntegrationTestConnectionResponse(
                success=False,
                mcp_integration_id=params.mcp_integration_id,
                message=e.message,
                error=e.error,
            )

        return MCPIntegrationTestConnectionResponse(
            success=True,
            mcp_integration_id=params.mcp_integration_id,
            tools=tools,
            message=f"Connected successfully — {len(tools)} tools available",
        )

    async def test_mcp_stdio_connection(
        self, *, params: MCPStdioIntegrationTestConnectionRequest
    ) -> MCPIntegrationTestConnectionResponse:
        """Test connectivity against a saved stdio MCP integration."""
        existing = await self.get_mcp_integration(
            mcp_integration_id=params.mcp_integration_id
        )
        if existing is None:
            return MCPIntegrationTestConnectionResponse(
                success=False,
                mcp_integration_id=params.mcp_integration_id,
                message="MCP integration not found",
                error="MCP integration not found",
            )
        if existing.server_type != "stdio":
            return MCPIntegrationTestConnectionResponse(
                success=False,
                mcp_integration_id=params.mcp_integration_id,
                message="MCP integration is not a stdio server",
                error="MCP integration is not a stdio server",
            )
        return await self.verify_mcp_integration(mcp_integration=existing)

    async def test_mcp_connection(
        self, *, params: MCPIntegrationTestConnectionRequest
    ) -> MCPIntegrationTestConnectionResponse:
        """Test connectivity against an unsaved MCP configuration."""
        if isinstance(params, MCPStdioIntegrationTestConnectionRequest):
            return await self.test_mcp_stdio_connection(params=params)
        return await self.test_mcp_http_connection(params=params)

    async def verify_mcp_integration(
        self,
        *,
        mcp_integration: MCPIntegration,
        previous_tools: list[dict[str, Any]] | None = None,
    ) -> MCPIntegrationTestConnectionResponse:
        """Verify connectivity to an MCP server and persist its tools.

        A successful verification refreshes the discovered tool set while
        preserving stored per-tool policy. A failed verification is reported to
        the caller without mutating the last known tool snapshot.
        """
        try:
            if mcp_integration.server_type == "stdio":
                tools = await self._probe_mcp_stdio_server(mcp_integration)
            else:
                tools = await self._probe_mcp_http_server(mcp_integration)
        except MCPConnectionVerificationError as e:
            return await self._record_mcp_verification_failure(
                mcp_integration,
                message=e.message,
                error=e.error or e.message,
            )

        try:
            merged_tools = await self.persist_mcp_integration_tools(
                mcp_integration_id=mcp_integration.id,
                discovered_tools=tools,
                previous_tools=previous_tools,
            )
        except TracecatNotFoundError:
            # The row can be deleted while the probe runs unlocked.
            return await self._record_mcp_verification_failure(
                mcp_integration,
                message="MCP integration not found",
                error="MCP integration was deleted during verification",
            )
        self.logger.info(
            "MCP integration verified",
            mcp_integration_id=str(mcp_integration.id),
            tool_count=len(tools),
        )
        return MCPIntegrationTestConnectionResponse(
            success=True,
            mcp_integration_id=mcp_integration.id,
            tools=merged_tools,
            message=f"Connected successfully — {len(tools)} tools available",
        )

    async def _record_mcp_verification_failure(
        self,
        mcp_integration: MCPIntegration,
        *,
        message: str,
        error: str,
    ) -> MCPIntegrationTestConnectionResponse:
        """Record a failed verification response without mutating stored policy."""
        self.logger.warning(
            "MCP integration verification failed",
            mcp_integration_id=str(mcp_integration.id),
            message=message,
            error=error,
        )
        return MCPIntegrationTestConnectionResponse(
            success=False,
            mcp_integration_id=mcp_integration.id,
            message=message,
            error=error,
        )

    @require_scope("integration:read")
    async def start_mcp_stdio_verification(
        self, *, mcp_integration: MCPIntegration
    ) -> None:
        """Launch saved stdio MCP verification without blocking the request."""
        if mcp_integration.server_type != "stdio":
            raise ValueError(
                "Only stdio MCP integrations can be verified asynchronously"
            )
        if mcp_integration.id is None:
            raise ValueError("MCP integration must be saved first")

        workflow_id = build_stdio_mcp_probe_workflow_id(
            workspace_id=self.workspace_id,
            mcp_integration_id=mcp_integration.id,
        )
        client = await get_temporal_client()
        # Running probes may be bound to older config snapshots; latest saves
        # must supersede them.
        await client.start_workflow(
            StdioMCPProbeWorkflow.run,
            StdioMCPProbeWorkflowInput(
                mcp_integration_id=mcp_integration.id,
                role=self.role,
                persist_result=True,
            ),
            id=workflow_id,
            task_queue=config.TRACECAT__AGENT_QUEUE,
            priority=org_priority(self.role.organization_id),
            run_timeout=timedelta(seconds=MCP_STDIO_PROBE_TIMEOUT_CAP + 90),
            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.TERMINATE_EXISTING,
        )

        self.logger.info(
            "Started stdio MCP verification workflow",
            mcp_integration_id=str(mcp_integration.id),
            workflow_id=workflow_id,
        )

    async def get_stdio_mcp_verification_status(
        self, *, mcp_integration: MCPIntegration
    ) -> MCPVerificationStatusRead:
        """Return the durable stdio verification workflow status."""
        if mcp_integration.server_type != "stdio" or mcp_integration.id is None:
            return MCPVerificationStatusRead(status="idle")

        workflow_id = build_stdio_mcp_probe_workflow_id(
            workspace_id=self.workspace_id,
            mcp_integration_id=mcp_integration.id,
        )
        client = await get_temporal_client()
        handle = client.get_workflow_handle(
            workflow_id,
            result_type=StdioMCPProbeResult,
        )
        try:
            description = await handle.describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return MCPVerificationStatusRead(status="idle")
            raise

        match description.status:
            case WorkflowExecutionStatus.RUNNING:
                return MCPVerificationStatusRead(status="verifying")
            case WorkflowExecutionStatus.COMPLETED:
                try:
                    result = StdioMCPProbeResult.model_validate(await handle.result())
                except Exception as exc:
                    self.logger.warning(
                        "Failed to fetch completed stdio MCP verification result",
                        mcp_integration_id=str(mcp_integration.id),
                        workflow_id=workflow_id,
                        error=sanitize_stdio_probe_error(str(exc)),
                    )
                    return MCPVerificationStatusRead(
                        status="failed",
                        error=sanitize_stdio_probe_error(
                            "Stdio MCP verification failed"
                        ),
                    )
                if result.success:
                    return MCPVerificationStatusRead(status="succeeded")
                return MCPVerificationStatusRead(
                    status="failed",
                    error=sanitize_stdio_probe_error(result.error or result.message),
                )
            case WorkflowExecutionStatus.TERMINATED:
                return MCPVerificationStatusRead(status="superseded")
            case (
                WorkflowExecutionStatus.FAILED
                | WorkflowExecutionStatus.TIMED_OUT
                | WorkflowExecutionStatus.CANCELED
            ):
                return MCPVerificationStatusRead(
                    status="failed",
                    error=sanitize_stdio_probe_error("Stdio MCP verification failed"),
                )
            case _:
                return MCPVerificationStatusRead(
                    status="failed",
                    error=sanitize_stdio_probe_error("Stdio MCP verification failed"),
                )

    def _decrypt_mcp_custom_headers(
        self, mcp_integration: MCPIntegration
    ) -> dict[str, str]:
        """Decrypt and validate custom headers stored on an MCP integration.

        Raises:
            MCPConfigurationError: If headers are missing, malformed, or not a
                JSON object of string keys to string values.
        """
        if not mcp_integration.encrypted_headers:
            raise MCPConfigurationError(
                "MCP integration has no custom headers configured"
            )
        encryption_key = get_db_encryption_key()
        try:
            decrypted = decrypt_value(
                mcp_integration.encrypted_headers, key=encryption_key
            )
            parsed = orjson.loads(decrypted)
        except (orjson.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
            raise MCPConfigurationError("Custom headers are malformed") from e
        if not isinstance(parsed, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in parsed.items()
        ):
            raise MCPConfigurationError(
                "Custom headers must be a JSON object of string header values"
            )
        return cast(dict[str, str], parsed)

    def _resolve_mcp_header_patch(
        self,
        patch: MCPHeaderPatch,
        *,
        stored: MCPIntegration | None,
    ) -> SecretStr:
        """Merge a per-header patch into stored headers as ``custom_credentials``.

        ``stored`` is the row whose headers the patch applies to, or ``None``
        when there are none to keep. The result is the full headers JSON, or an
        empty string when no header remains (which clears the stored headers).

        Raises:
            ValueError: If the stored headers are malformed.
        """
        base: dict[str, str] = {}
        if stored is not None and stored.encrypted_headers:
            try:
                base = self._decrypt_mcp_custom_headers(stored)
            except MCPConfigurationError as e:
                raise ValueError(
                    "Stored headers cannot be read; replace them with custom_credentials"
                ) from e
        merged = merge_header_patch(
            base,
            set_headers={
                name: value.get_secret_value() for name, value in patch.set.items()
            },
            remove=patch.remove,
        )
        return SecretStr(orjson.dumps(merged).decode() if merged else "")

    async def resolve_mcp_http_server_config(
        self, mcp_integration: MCPIntegration
    ) -> MCPHttpServerConfig:
        """Resolve an HTTP MCP integration into a connectable server config.

        Decrypts custom headers and refreshes/attaches the OAuth access token
        as needed. Secrets are resolved at call time — never persist or send
        the result across a Temporal boundary.

        Raises:
            MCPConfigurationError: If the integration is stdio-type or its
                configuration/credentials cannot be resolved.
        """
        if mcp_integration.server_type != "http":
            raise MCPConfigurationError(
                "Only HTTP MCP servers can be resolved into an HTTP config"
            )
        if is_tracecat_registry_server_name(mcp_integration.slug):
            raise MCPConfigurationError(
                "MCP integration slug conflicts with the built-in registry. "
                "Recreate the integration to assign a safe slug."
            )
        if not mcp_integration.server_uri:
            raise MCPConfigurationError("HTTP MCP integration has no server URI")

        # Check the tunnel before any credential is used or refreshed, so an
        # unusable tunnel fails closed without sending anything.
        tunnel_proxy: str | None = None
        if mcp_integration.tunnel_id is not None:
            tunnel_proxy = await resolve_mcp_tunnel_proxy(
                workspace_id=self.workspace_id,
                organization_id=self.organization_id,
                tunnel_id=mcp_integration.tunnel_id,
                subject=f"mcp_integration:{mcp_integration.id}",
            )

        headers: dict[str, str] = {}
        if mcp_integration.auth_type == MCPAuthType.OAUTH2:
            if not mcp_integration.oauth_integration_id:
                raise MCPConfigurationError(
                    "OAuth MCP integration has no linked OAuth integration"
                )
            stmt = select(OAuthIntegration).where(
                OAuthIntegration.id == mcp_integration.oauth_integration_id,
                OAuthIntegration.workspace_id == self.workspace_id,
            )
            result = await self.session.execute(stmt)
            oauth_integration = result.scalars().first()
            if not oauth_integration:
                raise MCPConfigurationError("Linked OAuth integration not found")
            if mcp_integration.tunnel_id is not None and (
                not self._is_custom_mcp_oauth_provider(oauth_integration.provider_id)
            ):
                # Only the MCP OAuth flow routes its token calls through the
                # tunnel; other providers would refresh directly.
                raise MCPConfigurationError(_TUNNELED_MCP_OAUTH_PROVIDER_ERROR)
            try:
                # Refresh through this config's route, which may not be saved
                # yet (connection tests and update verification).
                with mcp_oauth_route(tunnel_proxy):
                    oauth_integration = await self.refresh_token_if_needed(
                        oauth_integration
                    )
            except OAuthRefreshBusyError as e:
                raise MCPConfigurationError(
                    "OAuth integration is busy refreshing"
                ) from e
            access_token = await self.get_access_token(oauth_integration)
            if not access_token:
                raise MCPConfigurationError(
                    "OAuth integration has no access token (likely disconnected)"
                )
            token_type = oauth_integration.token_type or "Bearer"
            headers["Authorization"] = f"{token_type} {access_token.get_secret_value()}"
            if mcp_integration.encrypted_headers:
                try:
                    custom_headers = self._decrypt_mcp_custom_headers(mcp_integration)
                except MCPConfigurationError:
                    # Extra headers are optional for OAuth2; malformed values must
                    # not disable an integration that has a valid access token.
                    self.logger.warning(
                        "Ignoring malformed custom headers for OAUTH2 MCP integration",
                        mcp_integration_id=str(mcp_integration.id),
                    )
                    custom_headers = {}
                for key in list(custom_headers):
                    # The OAuth Authorization header always wins.
                    if key.strip().casefold() == "authorization":
                        custom_headers.pop(key, None)
                headers.update(custom_headers)
        elif mcp_integration.auth_type == MCPAuthType.CUSTOM:
            headers.update(
                await resolve_mcp_header_values(
                    self._decrypt_mcp_custom_headers(mcp_integration), role=self.role
                )
            )
        elif mcp_integration.auth_type == MCPAuthType.NONE:
            pass
        else:
            raise MCPConfigurationError(
                f"Unsupported MCP auth type: {mcp_integration.auth_type}"
            )

        server_config: MCPHttpServerConfig = {
            "type": "http",
            # Display names need not be unique; route by the workspace-unique slug.
            "name": mcp_integration.slug,
            "url": mcp_integration.server_uri,
            "headers": headers,
            "id": str(mcp_integration.id),
        }
        if mcp_integration.timeout is not None:
            server_config["timeout"] = mcp_integration.timeout
        if mcp_integration.tunnel_id is not None and tunnel_proxy is not None:
            server_config["tunnel_id"] = str(mcp_integration.tunnel_id)
            server_config["tunnel_proxy"] = tunnel_proxy
        return server_config

    def _build_mcp_update_target(
        self,
        *,
        mcp_integration: MCPIntegration,
        params: MCPIntegrationUpdate,
        previous_auth_type: MCPAuthType,
        target_server_uri: str,
        target_auth_type: MCPAuthType,
        target_oauth_integration_id: uuid.UUID | None,
        target_tunnel_id: uuid.UUID | None,
    ) -> MCPIntegration:
        """Build a transient row representing the merged (post-update) HTTP config.

        Never added to the session; mirrors the credential-merge rules applied
        later in ``update_mcp_integration``.
        """
        if params.custom_credentials is not None:
            raw_credentials = params.custom_credentials.get_secret_value()
            target_encrypted_headers = (
                self._encrypt_token(raw_credentials) if raw_credentials else None
            )
        elif params.auth_type == MCPAuthType.NONE:
            target_encrypted_headers = None
        elif (
            previous_auth_type == MCPAuthType.CUSTOM
            and params.auth_type == MCPAuthType.OAUTH2
        ):
            target_encrypted_headers = None
        else:
            target_encrypted_headers = mcp_integration.encrypted_headers

        return MCPIntegration(
            id=mcp_integration.id,
            workspace_id=self.workspace_id,
            name=mcp_integration.name,
            slug=mcp_integration.slug,
            server_type="http",
            server_uri=target_server_uri,
            auth_type=target_auth_type,
            oauth_integration_id=target_oauth_integration_id,
            encrypted_headers=target_encrypted_headers,
            tunnel_id=target_tunnel_id,
            timeout=(
                params.timeout
                if params.timeout is not None
                else mcp_integration.timeout
            ),
        )

    @require_scope("integration:update")
    async def update_mcp_integration(
        self,
        *,
        mcp_integration_id: uuid.UUID,
        params: MCPIntegrationUpdate,
        verify_connection: bool = False,
    ) -> MCPIntegration | None:
        """Update an MCP integration.

        With ``verify_connection``, HTTP targets are probed with the merged
        (post-update) configuration BEFORE anything is persisted: a failed
        probe raises ``MCPConnectionVerificationError`` and leaves the stored
        configuration and verification state untouched. Stdio targets are saved
        first, then verified by saved row ID so env never crosses the Temporal
        workflow boundary in request input.
        """
        mcp_integration = await self.get_mcp_integration(
            mcp_integration_id=mcp_integration_id
        )
        if not mcp_integration:
            return None
        verified_tools: list[MCPToolSummary] | None = None
        stdio_connection_changed = False
        previous_stdio_tools: list[dict[str, Any]] | None = None
        previous_auth_type = mcp_integration.auth_type
        previous_server_type = cast(MCPServerType, mcp_integration.server_type)
        # A binding left behind by a retired or re-transported recipe makes the
        # row a custom server: skip catalog validation for it. The marker is
        # left in place; every read path already ignores a stale binding.
        binding_is_current = (
            mcp_integration.catalog_slug is None
            or catalog_binding_is_current(
                catalog_slug=mcp_integration.catalog_slug,
                server_type=previous_server_type,
            )
        )
        bound_catalog_slug = (
            mcp_integration.catalog_slug if binding_is_current else None
        )
        target_server_type = params.server_type or previous_server_type
        if params.custom_header_patch is not None:
            # Stored headers are only a merge base when this update would have
            # kept them; mirror the auth-type clearing rules applied below.
            keeps_stored_headers = (
                previous_server_type == "http"
                and target_server_type == "http"
                and params.auth_type != MCPAuthType.NONE
                and not (
                    previous_auth_type == MCPAuthType.CUSTOM
                    and params.auth_type == MCPAuthType.OAUTH2
                )
            )
            params = params.model_copy(
                update={
                    "custom_credentials": None
                    if params.auth_type == MCPAuthType.NONE
                    else self._resolve_mcp_header_patch(
                        params.custom_header_patch,
                        stored=mcp_integration if keeps_stored_headers else None,
                    ),
                    "custom_header_patch": None,
                }
            )
        server_type_changed = (
            params.server_type is not None
            and params.server_type != previous_server_type
        )
        oauth_integration_id_was_provided = (
            "oauth_integration_id" in params.model_fields_set
        )
        # Match the persistence semantics below: null is treated as omitted,
        # while an empty object explicitly clears the stored environment.
        stdio_env_was_provided = params.stdio_env is not None
        target_oauth_integration_id = mcp_integration.oauth_integration_id
        target_tunnel_id = (
            params.tunnel_id
            if "tunnel_id" in params.model_fields_set
            else mcp_integration.tunnel_id
        )

        if target_server_type == "http":
            target_server_uri = params.server_uri or mcp_integration.server_uri
            if not target_server_uri:
                raise ValueError("server_uri is required for http-type servers")

            # Prefer the request value; on a server-type switch reset to the
            # http default; otherwise keep what's already stored.
            if params.auth_type is not None:
                target_auth_type = params.auth_type
            elif server_type_changed:
                target_auth_type = MCPAuthType.NONE
            else:
                target_auth_type = mcp_integration.auth_type

            if target_auth_type != MCPAuthType.OAUTH2 or server_type_changed:
                # Auth type decides, not field presence: a grant named on a
                # non-OAuth update would otherwise persist and be reused when
                # the row switches back to OAUTH2, by which point the URI guard
                # below sees no change and lets its token reach the new host.
                target_oauth_integration_id = None
            elif oauth_integration_id_was_provided:
                target_oauth_integration_id = params.oauth_integration_id
            else:
                target_oauth_integration_id = mcp_integration.oauth_integration_id

            # A grant is bound to the URI it was authorized for, so no OAuth
            # target may carry one to a different URI -- including a grant the
            # request names explicitly, which is what the edit form resubmits.
            # Verification below runs before persistence, so an unauthorized
            # pairing must be rejected here rather than rolled back after the
            # token has already been sent.
            if (
                target_auth_type == MCPAuthType.OAUTH2
                and target_oauth_integration_id is not None
                and target_server_uri != mcp_integration.server_uri
            ):
                raise ValueError(
                    "Changing the server URI of an OAuth MCP server requires "
                    "reauthorizing. Reconnect the server to authorize the new URI."
                )

            if target_tunnel_id is not None and (
                target_tunnel_id != mcp_integration.tunnel_id
                or target_server_uri != mcp_integration.server_uri
            ):
                await self._validate_mcp_tunnel(target_tunnel_id, target_server_uri)
            if target_auth_type == MCPAuthType.OAUTH2:
                await self._validate_mcp_oauth_connection_route(
                    target_oauth_integration_id,
                    target_tunnel_id,
                    exclude_mcp_integration_id=mcp_integration.id,
                )
            connection_changed = (
                target_server_uri != mcp_integration.server_uri
                or target_auth_type != mcp_integration.auth_type
                or target_oauth_integration_id != mcp_integration.oauth_integration_id
                or target_tunnel_id != mcp_integration.tunnel_id
            )
            # Only revalidate against the catalog when the connection itself
            # moved; a drifted recipe must never block a rename or timeout edit.
            if connection_changed and bound_catalog_slug:
                self._resolve_catalog_connection_for_update(
                    catalog_slug=bound_catalog_slug,
                    server_type="http",
                    auth_type=target_auth_type,
                    server_uri=target_server_uri,
                )

            # Validate OAuth integration if auth_type is, or remains, oauth2.
            if target_auth_type == MCPAuthType.OAUTH2 and target_oauth_integration_id:
                oauth_integration = await self.session.get(
                    OAuthIntegration, target_oauth_integration_id
                )
                if (
                    not oauth_integration
                    or oauth_integration.workspace_id != self.workspace_id
                ):
                    raise ValueError(
                        "OAuth integration not found or does not belong to workspace"
                    )
            elif target_auth_type == MCPAuthType.OAUTH2:
                raise ValueError(
                    "oauth_integration_id is required for OAuth 2.0 authentication"
                )

            if verify_connection:
                update_target = self._build_mcp_update_target(
                    mcp_integration=mcp_integration,
                    params=params,
                    previous_auth_type=previous_auth_type,
                    target_server_uri=target_server_uri,
                    target_auth_type=target_auth_type,
                    target_oauth_integration_id=target_oauth_integration_id,
                    target_tunnel_id=target_tunnel_id,
                )
                # Skip the probe while an OAuth2 target still lacks an access
                # token: the user hasn't completed (or has lost) authorization,
                # so a benign edit must not be rejected. Mirrors the connect/save
                # gate (_gate_mcp_connect_verification); the OAuth callback runs
                # its own verification after token exchange.
                if not await self.mcp_oauth_authorization_pending(
                    mcp_integration=update_target
                ):
                    verified_tools = await self._probe_mcp_http_server(update_target)
        elif target_server_type == "stdio" and (
            server_type_changed
            or params.stdio_command is not None
            or params.stdio_args is not None
            or stdio_env_was_provided
            or params.timeout is not None
        ):
            target_stdio_command = (
                params.stdio_command
                if params.stdio_command is not None
                else mcp_integration.stdio_command
            )
            target_stdio_args = (
                params.stdio_args
                if params.stdio_args is not None
                else mcp_integration.stdio_args
            )
            target_stdio_env = params.stdio_env if stdio_env_was_provided else None
            target_timeout = (
                params.timeout
                if params.timeout is not None
                else mcp_integration.timeout
            )
            self.validate_stdio_server_config(
                command=target_stdio_command,
                args=target_stdio_args,
                env=target_stdio_env,
            )
            if target_stdio_env is not None:
                self._validate_stdio_env_against_catalog(
                    catalog_slug=bound_catalog_slug,
                    stdio_env=target_stdio_env,
                )
            stdio_connection_changed = server_type_changed or (
                self._stdio_connection_values_changed(
                    existing=mcp_integration,
                    target_command=target_stdio_command,
                    target_args=target_stdio_args,
                    target_timeout=target_timeout,
                    stdio_env_was_provided=stdio_env_was_provided,
                )
            )
            if stdio_connection_changed and verify_connection:
                previous_stdio_tools = (
                    list(mcp_integration.tools)
                    if previous_server_type == "stdio"
                    and mcp_integration.tools is not None
                    else None
                )

        # Update fields
        if params.name is not None:
            if params.name.strip() != mcp_integration.name:
                mcp_integration.name = params.name.strip()
                mcp_integration.slug = await self._generate_mcp_integration_slug(
                    name=params.name
                )
        if params.description is not None:
            mcp_integration.description = (
                params.description.strip() if params.description else None
            )

        if params.server_type is not None:
            mcp_integration.server_type = params.server_type
            if server_type_changed:
                # Transport-specific tool names and availability must never be
                # merged across transport changes.
                mcp_integration.tools = None
            if params.server_type == "http" and server_type_changed:
                mcp_integration.stdio_command = None
                mcp_integration.stdio_args = None
                mcp_integration.encrypted_stdio_env = None
            elif params.server_type == "stdio" and server_type_changed:
                mcp_integration.server_uri = None
                mcp_integration.auth_type = MCPAuthType.NONE
                mcp_integration.oauth_integration_id = None
                mcp_integration.encrypted_headers = None
                mcp_integration.tunnel_id = None

        if target_server_type == "http":
            if params.server_uri is not None:
                mcp_integration.server_uri = params.server_uri.strip()
            if params.auth_type is not None:
                mcp_integration.auth_type = params.auth_type
            mcp_integration.oauth_integration_id = target_oauth_integration_id
            mcp_integration.tunnel_id = target_tunnel_id

        # Update stdio-type server fields
        if target_server_type == "stdio" and params.stdio_command is not None:
            mcp_integration.stdio_command = (
                params.stdio_command.strip() if params.stdio_command else None
            )
        if target_server_type == "stdio" and params.stdio_args is not None:
            mcp_integration.stdio_args = params.stdio_args
        if target_server_type == "stdio" and params.stdio_env is not None:
            if params.stdio_env:
                mcp_integration.encrypted_stdio_env = self._encrypt_token(
                    orjson.dumps(params.stdio_env).decode()
                )
            else:
                # Empty dict means clear the env vars
                mcp_integration.encrypted_stdio_env = None
        if params.timeout is not None:
            mcp_integration.timeout = params.timeout
        if stdio_connection_changed:
            # The saved row now points at a different stdio process/config. Clear
            # stale tools before saved-row verification repopulates them.
            mcp_integration.tools = None

        # Handle encrypted header credentials for CUSTOM/OAUTH2 auth types.
        if target_server_type == "http" and params.custom_credentials is not None:
            custom_credentials = params.custom_credentials.get_secret_value()
            if custom_credentials:
                mcp_integration.encrypted_headers = self._encrypt_token(
                    custom_credentials
                )
            else:
                # Empty string means clear the credentials
                mcp_integration.encrypted_headers = None
        elif target_server_type == "http" and params.auth_type is not None:
            if params.auth_type == MCPAuthType.NONE:
                # NONE auth should never keep custom header credentials.
                mcp_integration.encrypted_headers = None
            elif (
                previous_auth_type == MCPAuthType.CUSTOM
                and params.auth_type == MCPAuthType.OAUTH2
            ):
                # Avoid carrying CUSTOM credentials into OAuth unless explicitly set.
                mcp_integration.encrypted_headers = None

        if verified_tools is not None:
            # Lock the row and read its latest committed tools before merging: the
            # verify probe ran unlocked (network call), so merging against the
            # in-memory snapshot would clobber policy toggles committed since.
            # Fetch just the tools column FOR UPDATE — a full refresh() would
            # discard this method's pending field mutations on mcp_integration.
            current_tools_result = await self.session.execute(
                select(MCPIntegration.tools)
                .where(
                    MCPIntegration.id == mcp_integration.id,
                    MCPIntegration.workspace_id == self.workspace_id,
                )
                .with_for_update()
            )
            current_tools = current_tools_result.scalar_one_or_none()
            merge_base_tools = None if server_type_changed else current_tools
            merged_tools = self._merge_mcp_tool_summaries(
                verified_tools,
                merge_base_tools,
                mcp_integration_id=mcp_integration.id,
            )
            mcp_integration.tools = [tool.model_dump() for tool in merged_tools]
            flag_modified(mcp_integration, "tools")

        self.session.add(mcp_integration)
        await self._commit_integration()
        await self.session.refresh(mcp_integration)

        if stdio_connection_changed and verify_connection:
            verification = await self.verify_mcp_integration(
                mcp_integration=mcp_integration,
                previous_tools=previous_stdio_tools,
            )
            if not verification.success:
                raise MCPConnectionVerificationError(
                    verification.message,
                    verification.error,
                )

        self.logger.info(
            "Updated MCP integration",
            mcp_integration_id=mcp_integration.id,
        )

        return mcp_integration

    @require_scope("integration:update")
    async def update_mcp_tool_policies(
        self,
        *,
        mcp_integration_id: uuid.UUID,
        tools: Sequence[MCPToolPolicyUpdate],
    ) -> MCPIntegration | None:
        """Update per-tool availability and approval policy for an MCP integration."""
        # Lock the row: this is a read-modify-write of the full tools blob, so a
        # concurrent toggle or verification commit would otherwise clobber it.
        mcp_integration = await self.get_mcp_integration(
            mcp_integration_id=mcp_integration_id, for_update=True
        )
        if not mcp_integration:
            return None
        if mcp_integration.tools is None:
            raise ValueError("MCP integration has no discovered tools to update")

        stored_tools = (
            MCPToolSummary.validate_stored(
                mcp_integration.tools, mcp_integration_id=mcp_integration.id
            )
            or []
        )
        stored_by_name = {tool.name: tool for tool in stored_tools}

        updates_by_name: dict[str, MCPToolPolicyUpdate] = {}
        for tool in tools:
            if tool.name in updates_by_name:
                raise ValueError(f"Duplicate MCP tool policy update: {tool.name}")
            if tool.name not in stored_by_name:
                raise ValueError(f"MCP tool not found on integration: {tool.name}")
            updates_by_name[tool.name] = tool

        enables_approval = any(
            update.requires_approval is True
            and not stored_by_name[name].requires_approval
            for name, update in updates_by_name.items()
        )
        if enables_approval:
            # Approvals are not supported for stdio MCP servers: the stdio
            # subprocess lives inside the per-turn sandbox and is gone by the
            # time the approval continuation runs, so there is no execution leg
            # to resume the approved call. Clearing approval stays allowed.
            if mcp_integration.server_type == "stdio":
                raise ValueError("Approvals are not supported for stdio MCP servers.")

        updated_tools: list[MCPToolSummary] = []
        for stored_tool in stored_tools:
            policy_update = updates_by_name.get(stored_tool.name)
            if policy_update is None:
                updated_tools.append(stored_tool)
                continue

            update_fields: dict[str, bool] = {}
            if policy_update.enabled is not None:
                update_fields["enabled"] = policy_update.enabled
            if policy_update.requires_approval is not None:
                update_fields["requires_approval"] = policy_update.requires_approval
            updated_tools.append(stored_tool.model_copy(update=update_fields))

        mcp_integration.tools = [tool.model_dump() for tool in updated_tools]
        self.session.add(mcp_integration)
        await self.session.commit()
        await self.session.refresh(mcp_integration)

        self.logger.info(
            "Updated MCP integration tool policies",
            mcp_integration_id=mcp_integration.id,
            tool_count=len(updates_by_name),
        )

        return mcp_integration

    @require_scope("integration:delete")
    async def delete_mcp_integration(self, *, mcp_integration_id: uuid.UUID) -> bool:
        """Delete an MCP integration."""
        mcp_integration = await self.get_mcp_integration(
            mcp_integration_id=mcp_integration_id
        )
        if not mcp_integration:
            return False
        return await self._delete_mcp_integration_row(mcp_integration)

    async def _delete_mcp_integration_row(
        self, mcp_integration: MCPIntegration
    ) -> bool:
        """Delete an MCP integration row and clean up references.

        Called by delete_mcp_integration (scope-checked) and by the connect/save
        cleanup path which rolls back a freshly created row on verification failure
        without requiring the caller to hold integration:delete.
        """
        mcp_integration_id = mcp_integration.id
        id_str = str(mcp_integration_id)

        # Projection inserts acquire a foreign-key key-share lock. Wait for
        # those publications before checking references, and prevent new ones
        # from appearing between the check and deletion.
        locked_id = await self.session.scalar(
            select(MCPIntegration.id)
            .where(
                MCPIntegration.id == mcp_integration_id,
                MCPIntegration.workspace_id == self.workspace_id,
            )
            .with_for_update()
        )
        if locked_id is None:
            return False

        current_skill_versions = select(Skill.current_version_id).where(
            Skill.workspace_id == self.workspace_id,
            Skill.deleted_at.is_(None),
            Skill.archived_at.is_(None),
            Skill.current_version_id.is_not(None),
        )
        live_preset_skill_versions = (
            select(AgentPresetVersionSkill.skill_version_id)
            .join(
                AgentPreset,
                AgentPreset.current_version_id
                == AgentPresetVersionSkill.preset_version_id,
            )
            .where(
                AgentPresetVersionSkill.workspace_id == self.workspace_id,
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.deleted_at.is_(None),
            )
        )
        referenced_tool_id = (
            await self.session.execute(
                select(SkillVersionMcpTool.tool_id)
                .where(
                    SkillVersionMcpTool.workspace_id == self.workspace_id,
                    SkillVersionMcpTool.mcp_integration_id == mcp_integration_id,
                    or_(
                        SkillVersionMcpTool.skill_version_id.in_(
                            current_skill_versions
                        ),
                        SkillVersionMcpTool.skill_version_id.in_(
                            live_preset_skill_versions
                        ),
                    ),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if referenced_tool_id is not None:
            raise TracecatValidationError(
                "Cannot delete an MCP integration referenced by a live skill version",
                detail={
                    "code": "mcp_integration_referenced_by_skill",
                    "mcp_integration_id": str(mcp_integration_id),
                    "tool_id": referenced_tool_id,
                },
            )

        try:
            pruned_preset_ids = (
                await self.session.scalars(
                    update(AgentPreset)
                    .where(
                        and_(
                            AgentPreset.workspace_id == self.workspace_id,
                            AgentPreset.deleted_at.is_(None),
                            AgentPreset.mcp_integrations.isnot(None),
                            AgentPreset.mcp_integrations.contains([id_str]),
                        )
                    )
                    .values(
                        mcp_integrations=AgentPreset.mcp_integrations.op("-")(id_str)
                    )
                    .returning(AgentPreset.id)
                    .execution_options(synchronize_session="fetch")
                )
            ).all()
            await self._version_pruned_agent_presets(preset_ids=pruned_preset_ids)

            await self.session.execute(
                update(AgentSession)
                .where(
                    and_(
                        AgentSession.workspace_id == self.workspace_id,
                        AgentSession.mcp_integrations.isnot(None),
                        AgentSession.mcp_integrations.contains([id_str]),
                    )
                )
                .values(mcp_integrations=AgentSession.mcp_integrations.op("-")(id_str))
                .execution_options(synchronize_session="fetch")
            )

            # If backed by an OAuth integration, lock it to serialize deletes for shared refs.
            oauth_integration = None
            oauth_integration_id = mcp_integration.oauth_integration_id
            if oauth_integration_id:
                oauth_integration_result = await self.session.execute(
                    select(OAuthIntegration)
                    .where(
                        OAuthIntegration.id == oauth_integration_id,
                        OAuthIntegration.workspace_id == self.workspace_id,
                    )
                    .with_for_update()
                )
                oauth_integration = oauth_integration_result.scalars().first()

            await self.session.delete(mcp_integration)
            await self.session.flush()

            if oauth_integration and oauth_integration_id:
                remaining_refs_result = await self.session.execute(
                    select(MCPIntegration.id)
                    .where(
                        MCPIntegration.workspace_id == self.workspace_id,
                        MCPIntegration.oauth_integration_id == oauth_integration_id,
                    )
                    .limit(1)
                )
                has_remaining_refs = remaining_refs_result.scalars().first() is not None

                if (
                    not has_remaining_refs
                    and await self._is_mcp_lifecycle_owned_oauth_integration(
                        integration=oauth_integration
                    )
                ):
                    provider_key = ProviderKey(
                        id=oauth_integration.provider_id,
                        grant_type=oauth_integration.grant_type,
                    )
                    is_custom_provider = oauth_integration.provider_id.startswith(
                        "custom_"
                    )
                    await self.session.delete(oauth_integration)
                    if is_custom_provider:
                        custom_provider = await self.get_custom_provider(
                            provider_key=provider_key
                        )
                        if custom_provider is not None:
                            await self.session.delete(custom_provider)
                    self.logger.info(
                        "Deleted backing OAuth integration",
                        oauth_integration_id=oauth_integration_id,
                        provider_id=provider_key.id,
                    )

            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        self.logger.info(
            "Deleted MCP integration",
            mcp_integration_id=mcp_integration_id,
            workspace_id=self.workspace_id,
        )

        return True
