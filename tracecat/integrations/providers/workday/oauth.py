"""Workday OAuth provider for REST and SOAP API access."""

from typing import ClassVar

from tracecat.integrations.providers.base import AuthorizationCodeOAuthProvider
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes

WORKDAY_AUTHORIZATION_ENDPOINT = "https://{authorization-host}/{tenant}/authorize"
WORKDAY_TOKEN_ENDPOINT = "https://{services-host}/ccx/oauth2/{tenant}/token"
WORKDAY_API_DOCS_URL = "https://developer.workday.com/rest-api-explorer/overview"


class WorkdayOAuthProvider(AuthorizationCodeOAuthProvider):
    """Workday user OAuth provider using a registered API client."""

    id: ClassVar[str] = "workday"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(default=[])
    metadata: ClassVar[ProviderMetadata] = ProviderMetadata(
        id="workday",
        name="Workday",
        description=(
            "Connect a Workday API client with OAuth to call Workday REST and "
            "SOAP APIs."
        ),
        requires_config=True,
        enabled=True,
        api_docs_url=WORKDAY_API_DOCS_URL,
        setup_guide_url=WORKDAY_API_DOCS_URL,
        troubleshooting_url=WORKDAY_API_DOCS_URL,
    )
    default_authorization_endpoint: ClassVar[str | None] = (
        WORKDAY_AUTHORIZATION_ENDPOINT
    )
    default_token_endpoint: ClassVar[str | None] = WORKDAY_TOKEN_ENDPOINT
    authorization_endpoint_help: ClassVar[str | list[str] | None] = [
        "Copy the Authorization Endpoint shown on the View API Clients task in "
        "Workday, for example:",
        "https://impl.workday.com/acme/authorize",
        "Register the API client with Tracecat's OAuth callback URL as the "
        "redirect URI and select the functional-area scopes the actions need.",
    ]
    token_endpoint_help: ClassVar[str | list[str] | None] = [
        "Copy the Token Endpoint shown on the View API Clients task in Workday, "
        "for example:",
        "https://wd2-impl-services1.workday.com/ccx/oauth2/acme/token",
    ]
