"""Advisory connection test probes for built-in content-pack vendors.

Each vendor test executes one cheap, read-only (or OAuth2 token-exchange) HTTP
call using Tracecat's SSRF-protected ``create_outbound_http_client`` bound to
the target origin with redirects disabled.

Per spec Decision 2:
- Tests are strictly advisory and never change ``ConnectionStatus.CONNECTED``
  (Configured) or agent/workflow ``Ready`` status.
- Definitive HTTP 401/403 responses set ``definitive_auth_failure=True`` so the
  wizard can ask "Save anyway?".
- No background re-checks run in v1.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.controls import has_scope
from tracecat.content_pack.schemas import (
    ConnectionTestOutcome,
    ConnectionTestRead,
    ConnectionTestRequest,
)
from tracecat.content_pack.types import Connection, OAuthAuth, SecretAuth
from tracecat.db.models import OAuthIntegration, Secret, WorkspaceVariable
from tracecat.integrations.enums import IntegrationStatus
from tracecat.network import DisallowedUrlError
from tracecat.outbound import OutboundRequestDenied, create_outbound_http_client
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.encryption import decrypt_value, is_set
from tracecat.secrets.service import SecretsService, is_external_reference

_CONNECTION_TEST_TIMEOUT_SECONDS = 10.0
_CROWDSTRIKE_DEFAULT_BASE_URL = "https://api.crowdstrike.com"


@dataclass(frozen=True, slots=True)
class VendorProbe:
    """One cheap vendor HTTP probe request."""

    method: Literal["GET", "POST"]
    origin_url: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    params: Mapping[str, str] = field(default_factory=dict)
    data: Mapping[str, str] | None = None


@dataclass(frozen=True, slots=True)
class SavedCredentials:
    """Saved credentials and settings loaded for a content-pack connection test."""

    secrets: Mapping[str, str] = field(default_factory=dict)
    settings: Mapping[str, str] = field(default_factory=dict)
    oauth_token: str | None = None
    has_external_secret: bool = False


def _parse_base_url(raw: str | None) -> tuple[str | None, str | None]:
    """Validate and normalize a vendor base URL.

    Returns ``(normalized_url, error_reason)``. When ``raw`` is empty/None,
    returns ``(None, None)``. Rejects userinfo, query strings, fragments,
    dot-dot path traversal, and cleartext ``http://`` unless private outbound
    CIDRs are explicitly configured (e.g. local QA mock vendors).
    """
    if not raw or not raw.strip():
        return None, None
    candidate = raw.strip().rstrip("/")
    if "\\" in candidate:
        return None, "Base URL must not contain backslashes."
    try:
        parsed = httpx.URL(candidate)
    except httpx.InvalidURL:
        return None, "Invalid base URL."

    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        return None, "Base URL must use https://."
    if scheme == "http" and not config.TRACECAT__OUTBOUND_ALLOWED_PRIVATE_CIDRS:
        return None, "Base URL must use https://."
    if not parsed.host:
        return None, "Base URL must include a hostname."
    raw_parts = urlsplit(candidate)
    if parsed.userinfo or "@" in raw_parts.netloc:
        return None, "Base URL must not contain embedded credentials."
    if parsed.query or parsed.fragment or "?" in candidate or "#" in candidate:
        return None, "Base URL must not contain query parameters or fragments."
    raw_path = raw_parts.path
    lower_path = raw_path.lower()
    if "%2f" in lower_path or "%5c" in lower_path:
        return None, "Base URL must not contain encoded path separators."
    decoded_path = unquote(raw_path).replace("\\", "/")
    if any(
        segment.split(";", 1)[0] in ("..", ".") for segment in decoded_path.split("/")
    ):
        return None, "Base URL must not contain relative path segments."
    return str(parsed).rstrip("/"), None


def build_vendor_probe(
    connection: Connection,
    *,
    auth_id: str | None,
    secret_values: Mapping[str, str],
    setting_values: Mapping[str, str],
    oauth_access_token: str | None = None,
) -> tuple[VendorProbe | None, str | None]:
    """Build the cheap read HTTP probe for ``connection``.

    Returns ``(probe, None)`` when ready to execute, or ``(None, reason)`` when
    required credentials or settings are missing or invalid.
    """
    base_url, base_url_err = _parse_base_url(setting_values.get("base_url"))
    if base_url_err is not None:
        return None, base_url_err

    if connection.id == "crowdstrike":
        resolved_base = base_url or _CROWDSTRIKE_DEFAULT_BASE_URL
        client_id = secret_values.get("CROWDSTRIKE_CLIENT_ID", "").strip()
        client_secret = secret_values.get("CROWDSTRIKE_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            return None, "Missing CrowdStrike client ID or client secret."
        return (
            VendorProbe(
                method="POST",
                origin_url=resolved_base,
                url=f"{resolved_base}/oauth2/token",
                headers={"Accept": "application/json"},
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            ),
            None,
        )

    if connection.id == "sentinel_one":
        token = secret_values.get("SENTINEL_ONE_API_TOKEN", "").strip()
        if not base_url or not token:
            return None, "Missing SentinelOne management console URL or API token."
        return (
            VendorProbe(
                method="GET",
                origin_url=base_url,
                url=f"{base_url}/web/api/v2.1/system/info",
                headers={
                    "Authorization": f"ApiToken {token}",
                    "Accept": "application/json",
                },
            ),
            None,
        )

    if connection.id == "splunk":
        token = secret_values.get("SPLUNK_API_KEY", "").strip()
        if not base_url or not token:
            return None, "Missing Splunk REST API URL or API key."
        return (
            VendorProbe(
                method="GET",
                origin_url=base_url,
                url=f"{base_url}/services/authentication/current-context",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                params={"output_mode": "json"},
            ),
            None,
        )

    if connection.id == "elastic_security":
        api_key = secret_values.get("ELASTIC_API_KEY", "").strip()
        if not base_url or not api_key:
            return None, "Missing Elastic Security Kibana URL or API key."
        return (
            VendorProbe(
                method="GET",
                origin_url=base_url,
                url=f"{base_url}/api/status",
                headers={
                    "Authorization": f"ApiKey {api_key}",
                    "kbn-xsrf": "true",
                    "Accept": "application/json",
                },
            ),
            None,
        )

    if connection.id == "datadog":
        api_key = secret_values.get("DATADOG_API_KEY", "").strip()
        app_key = secret_values.get("DATADOG_APP_KEY", "").strip()
        if not base_url or not api_key or not app_key:
            return None, "Missing Datadog API URL, API key, or application key."
        return (
            VendorProbe(
                method="GET",
                origin_url=base_url,
                url=f"{base_url}/api/v2/current_user",
                headers={
                    "DD-API-KEY": api_key,
                    "DD-APPLICATION-KEY": app_key,
                    "Accept": "application/json",
                },
            ),
            None,
        )

    if connection.id == "okta":
        token = secret_values.get("OKTA_API_TOKEN", "").strip()
        if not base_url or not token:
            return None, "Missing Okta domain URL or API token."
        return (
            VendorProbe(
                method="GET",
                origin_url=base_url,
                url=f"{base_url}/api/v1/users",
                headers={
                    "Authorization": f"SSWS {token}",
                    "Accept": "application/json",
                },
                params={"limit": "1"},
            ),
            None,
        )

    if connection.id == "jira":
        if not base_url:
            return None, "Missing Jira URL."
        use_oauth = auth_id == "oauth" or (
            auth_id is None
            and oauth_access_token is not None
            and not (
                secret_values.get("JIRA_USEREMAIL", "").strip()
                and secret_values.get("JIRA_API_TOKEN", "").strip()
            )
        )
        if use_oauth:
            if not oauth_access_token:
                return None, "Atlassian OAuth is not connected."
            auth_header = f"Bearer {oauth_access_token}"
        else:
            email = secret_values.get("JIRA_USEREMAIL", "").strip()
            token = secret_values.get("JIRA_API_TOKEN", "").strip()
            if not email or not token:
                return None, "Missing Jira email or API token."
            encoded = base64.b64encode(f"{email}:{token}".encode()).decode("ascii")
            auth_header = f"Basic {encoded}"
        return (
            VendorProbe(
                method="GET",
                origin_url=base_url,
                url=f"{base_url}/rest/api/3/myself",
                headers={
                    "Authorization": auth_header,
                    "Accept": "application/json",
                },
            ),
            None,
        )

    return None, f"No connection test probe defined for {connection.name}."


async def _load_saved_credentials(
    session: AsyncSession,
    *,
    role: Role,
    connection: Connection,
    environment: str,
) -> SavedCredentials:
    """Read saved default-env secret values, variable values, OAuth token, and external flag."""
    workspace_id = role.workspace_id
    if workspace_id is None:
        return SavedCredentials()

    saved_secrets: dict[str, str] = {}
    has_external_secret = False
    secret_names = {
        auth.secret for auth in connection.auth if isinstance(auth, SecretAuth)
    }
    if secret_names:
        secrets = (
            await session.scalars(
                select(Secret).where(
                    Secret.workspace_id == workspace_id,
                    Secret.environment == environment,
                    Secret.name.in_(secret_names),
                )
            )
        ).all()
        decryptor = SecretsService(session, role=role)
        for secret in secrets:
            if is_external_reference(secret):
                has_external_secret = True
                continue
            for kv in decryptor.decrypt_keys(secret.encrypted_keys):
                val = kv.value.get_secret_value()
                if val:
                    saved_secrets[kv.key] = val

    saved_settings: dict[str, str] = {}
    if connection.settings is not None:
        var_values = await session.scalar(
            select(WorkspaceVariable.values).where(
                WorkspaceVariable.workspace_id == workspace_id,
                WorkspaceVariable.environment == environment,
                WorkspaceVariable.name == connection.settings.variable,
            )
        )
        if isinstance(var_values, dict):
            for key, value in var_values.items():
                if isinstance(value, str) and value.strip():
                    saved_settings[key] = value.strip()

    oauth_token: str | None = None
    oauth_providers = {
        auth.provider_id for auth in connection.auth if isinstance(auth, OAuthAuth)
    }
    role_scopes = role.scopes
    can_read_oauth = role_scopes is not None and has_scope(
        role_scopes, "integration:update"
    )
    if oauth_providers and can_read_oauth:
        integrations = (
            await session.scalars(
                select(OAuthIntegration).where(
                    OAuthIntegration.workspace_id == workspace_id,
                    OAuthIntegration.provider_id.in_(oauth_providers),
                )
            )
        ).all()
        encryption_key = get_db_encryption_key()
        for integration in integrations:
            if integration.status != IntegrationStatus.CONNECTED:
                continue
            if is_set(integration.encrypted_access_token):
                oauth_token = decrypt_value(
                    integration.encrypted_access_token, key=encryption_key
                ).decode("utf-8")
                if oauth_token:
                    break

    return SavedCredentials(
        secrets=saved_secrets,
        settings=saved_settings,
        oauth_token=oauth_token,
        has_external_secret=has_external_secret,
    )


def _default_http_client_factory(origin_url: str) -> httpx.AsyncClient:
    return create_outbound_http_client(
        origin_url=origin_url,
        timeout=_CONNECTION_TEST_TIMEOUT_SECONDS,
        follow_redirects=False,
    )


async def run_connection_test(
    session: AsyncSession,
    *,
    role: Role,
    connection: Connection,
    request: ConnectionTestRequest | None = None,
    environment: str = DEFAULT_SECRETS_ENVIRONMENT,
    client_factory: Callable[[str], httpx.AsyncClient] | None = None,
) -> ConnectionTestRead:
    """Execute one advisory read probe for ``connection`` and classify the result."""
    now = datetime.now(UTC)
    req = request or ConnectionTestRequest()

    saved = await _load_saved_credentials(
        session,
        role=role,
        connection=connection,
        environment=environment,
    )
    saved_secrets = saved.secrets
    saved_settings = saved.settings
    oauth_token = saved.oauth_token
    has_external_secret = saved.has_external_secret
    requested_base_raw = req.setting_values.get("base_url", "").strip()
    requested_base_norm: str | None = None
    if requested_base_raw:
        requested_base_norm, base_url_err = _parse_base_url(requested_base_raw)
        if base_url_err is not None:
            return ConnectionTestRead(
                connection_id=connection.id,
                outcome=ConnectionTestOutcome.ERROR,
                definitive_auth_failure=False,
                http_status=None,
                message=base_url_err,
                tested_at=now,
            )

    saved_base_effective = saved_settings.get("base_url") or (
        _CROWDSTRIKE_DEFAULT_BASE_URL if connection.id == "crowdstrike" else None
    )
    saved_base_norm, saved_base_err = _parse_base_url(saved_base_effective)
    if not requested_base_raw and saved_base_err is not None:
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.ERROR,
            definitive_auth_failure=False,
            http_status=None,
            message=saved_base_err,
            tested_at=now,
        )
    base_url_overridden = bool(
        requested_base_raw and requested_base_norm != saved_base_norm
    )

    # Security invariant: never transmit saved secrets or saved OAuth tokens to
    # a caller-supplied base_url that differs from the saved base URL (including
    # path changes on shared multi-tenant origins such as api.atlassian.com).
    if base_url_overridden:
        merged_secrets: dict[str, str] = {}
        effective_oauth_token: str | None = None
    else:
        merged_secrets = dict(saved_secrets)
        effective_oauth_token = oauth_token

    for key, value in req.secret_values.items():
        if value.strip():
            merged_secrets[key] = value.strip()
    merged_settings = dict(saved_settings)
    for key, value in req.setting_values.items():
        if value.strip():
            merged_settings[key] = value.strip()

    probe, missing_reason = build_vendor_probe(
        connection,
        auth_id=req.auth_id,
        secret_values=merged_secrets,
        setting_values=merged_settings,
        oauth_access_token=effective_oauth_token,
    )
    if probe is None:
        selected_oauth = req.auth_id is not None and any(
            isinstance(auth, OAuthAuth) and auth.id == req.auth_id
            for auth in connection.auth
        )
        if base_url_overridden:
            return ConnectionTestRead(
                connection_id=connection.id,
                outcome=ConnectionTestOutcome.NOT_CONFIGURED,
                definitive_auth_failure=False,
                http_status=None,
                message=(
                    f"Re-enter {connection.name} credentials to test against a new base URL."
                ),
                tested_at=now,
            )
        if (
            has_external_secret
            and not selected_oauth
            and not any(v.strip() for v in req.secret_values.values())
        ):
            return ConnectionTestRead(
                connection_id=connection.id,
                outcome=ConnectionTestOutcome.ERROR,
                definitive_auth_failure=False,
                http_status=None,
                message=(
                    f"Connection test is not supported for externally stored "
                    f"{connection.name} secrets."
                ),
                tested_at=now,
            )
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.NOT_CONFIGURED,
            definitive_auth_failure=False,
            http_status=None,
            message=missing_reason or f"{connection.name} is not configured.",
            tested_at=now,
        )

    factory = client_factory or _default_http_client_factory
    try:
        async with (
            factory(probe.origin_url) as client,
            client.stream(
                probe.method,
                probe.url,
                headers=probe.headers,
                params=probe.params or None,
                data=probe.data,
            ) as response,
        ):
            status_code = response.status_code
    except (OutboundRequestDenied, DisallowedUrlError):
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.ERROR,
            definitive_auth_failure=False,
            http_status=None,
            message="Endpoint URL is not allowed by outbound network policy.",
            tested_at=now,
        )
    except httpx.TimeoutException:
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.ERROR,
            definitive_auth_failure=False,
            http_status=None,
            message=f"Timed out reaching {connection.name}.",
            tested_at=now,
        )
    except (httpx.HTTPError, ValueError):
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.ERROR,
            definitive_auth_failure=False,
            http_status=None,
            message=f"Could not reach {connection.name}. Check the base URL and network connectivity.",
            tested_at=now,
        )
    if 200 <= status_code < 300:
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.OK,
            definitive_auth_failure=False,
            http_status=status_code,
            message=f"Connected to {connection.name} (HTTP {status_code}).",
            tested_at=now,
        )
    if status_code in (401, 403):
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.AUTH_FAILED,
            definitive_auth_failure=True,
            http_status=status_code,
            message=(
                f"{connection.name} rejected these credentials (HTTP {status_code}). "
                "Check your credentials and permissions."
            ),
            tested_at=now,
        )
    if 300 <= status_code < 400:
        return ConnectionTestRead(
            connection_id=connection.id,
            outcome=ConnectionTestOutcome.ERROR,
            definitive_auth_failure=False,
            http_status=status_code,
            message=(
                f"{connection.name} returned a redirect (HTTP {status_code}). "
                "Check the base URL."
            ),
            tested_at=now,
        )
    return ConnectionTestRead(
        connection_id=connection.id,
        outcome=ConnectionTestOutcome.ERROR,
        definitive_auth_failure=False,
        http_status=status_code,
        message=f"{connection.name} returned HTTP {status_code}.",
        tested_at=now,
    )
