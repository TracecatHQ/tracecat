"""Salesforce OAuth providers for Salesforce Platform REST API access."""

from typing import ClassVar

from tracecat.integrations.providers.base import (
    AuthorizationCodeOAuthProvider,
    ClientCredentialsOAuthProvider,
)
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes

SALESFORCE_AUTHORIZATION_ENDPOINT = (
    "https://{my-domain}.my.salesforce.com/services/oauth2/authorize"
)
SALESFORCE_TOKEN_ENDPOINT = (
    "https://{my-domain}.my.salesforce.com/services/oauth2/token"
)
SALESFORCE_OAUTH_DOCS_URL = (
    "https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/"
    "intro_oauth_and_connected_apps.htm"
)
SALESFORCE_API_DOCS_URL = (
    "https://developer.salesforce.com/docs/atlas.en-us.api_rest.meta/api_rest/"
    "intro_rest.htm"
)
SALESFORCE_TOKEN_ENDPOINT_HELP = [
    "Replace {my-domain} with your Salesforce My Domain name, for example:",
    "https://mycompany.my.salesforce.com/services/oauth2/token",
]


class SalesforceACProvider(AuthorizationCodeOAuthProvider):
    """Salesforce user OAuth provider using the web server flow."""

    id: ClassVar[str] = "salesforce"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(default=["api", "refresh_token"])
    metadata: ClassVar[ProviderMetadata] = ProviderMetadata(
        id="salesforce",
        name="Salesforce (User OAuth)",
        description=(
            "Connect a Salesforce user through an external client app or connected "
            "app to call Salesforce REST APIs."
        ),
        requires_config=True,
        enabled=True,
        api_docs_url=SALESFORCE_API_DOCS_URL,
        setup_guide_url=SALESFORCE_OAUTH_DOCS_URL,
        troubleshooting_url=SALESFORCE_OAUTH_DOCS_URL,
    )
    default_authorization_endpoint: ClassVar[str | None] = (
        SALESFORCE_AUTHORIZATION_ENDPOINT
    )
    default_token_endpoint: ClassVar[str | None] = SALESFORCE_TOKEN_ENDPOINT
    authorization_endpoint_help: ClassVar[str | list[str] | None] = [
        "Replace {my-domain} with your Salesforce My Domain name, for example:",
        "https://mycompany.my.salesforce.com/services/oauth2/authorize",
        "The app's callback URL must match Tracecat's OAuth redirect URI.",
    ]
    token_endpoint_help: ClassVar[str | list[str] | None] = (
        SALESFORCE_TOKEN_ENDPOINT_HELP
    )

    def _use_pkce(self) -> bool:
        # External client apps require PKCE for the web server flow by default.
        return True

    def _get_token_endpoint_auth_method(self) -> str | None:
        return "client_secret_post"


class SalesforceCCProvider(ClientCredentialsOAuthProvider):
    """Salesforce service OAuth provider using the client credentials flow."""

    id: ClassVar[str] = "salesforce"
    # The client credentials flow runs as the app's configured run-as user, whose
    # permissions decide access; Salesforce does not take scopes on this request.
    scopes: ClassVar[ProviderScopes] = ProviderScopes(default=[])
    metadata: ClassVar[ProviderMetadata] = ProviderMetadata(
        id="salesforce",
        name="Salesforce (Service OAuth)",
        description=(
            "Connect a Salesforce app with the client credentials flow enabled to "
            "call Salesforce REST APIs as its run-as user."
        ),
        requires_config=True,
        enabled=True,
        api_docs_url=SALESFORCE_API_DOCS_URL,
        setup_guide_url=SALESFORCE_OAUTH_DOCS_URL,
        troubleshooting_url=SALESFORCE_OAUTH_DOCS_URL,
    )
    # Client credentials only use the token endpoint. The base provider requires
    # both fields, so the unused authorization endpoint mirrors it.
    default_authorization_endpoint: ClassVar[str | None] = SALESFORCE_TOKEN_ENDPOINT
    default_token_endpoint: ClassVar[str | None] = SALESFORCE_TOKEN_ENDPOINT
    authorization_endpoint_help: ClassVar[str | list[str] | None] = [
        "Unused for service authentication. Keep it matching the token endpoint.",
    ]
    token_endpoint_help: ClassVar[str | list[str] | None] = [
        *SALESFORCE_TOKEN_ENDPOINT_HELP,
        "Enable the client credentials flow on the app and set its run-as user.",
    ]

    def _get_token_endpoint_auth_method(self) -> str | None:
        return "client_secret_post"
