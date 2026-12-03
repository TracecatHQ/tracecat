"""HubSpot OAuth provider for CRM REST API access."""

from typing import ClassVar

from tracecat.integrations.providers.base import AuthorizationCodeOAuthProvider
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes

HUBSPOT_AUTHORIZATION_ENDPOINT = "https://app.hubspot.com/oauth/authorize"
HUBSPOT_TOKEN_ENDPOINT = "https://api.hubapi.com/oauth/v3/token"
HUBSPOT_API_DOCS_URL = (
    "https://developers.hubspot.com/docs/api-reference/latest/overview"
)
HUBSPOT_SETUP_GUIDE_URL = (
    "https://developers.hubspot.com/docs/apps/developer-platform/build-apps/"
    "authentication/oauth/working-with-oauth"
)


class HubSpotOAuthProvider(AuthorizationCodeOAuthProvider):
    """HubSpot user OAuth provider using a HubSpot app."""

    id: ClassVar[str] = "hubspot"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(
        default=[
            "oauth",
            "crm.objects.contacts.read",
            "crm.objects.contacts.write",
            "crm.objects.companies.read",
            "crm.objects.companies.write",
            "crm.objects.deals.read",
            "crm.objects.deals.write",
            "crm.objects.tickets.read",
            "crm.objects.tickets.write",
            "crm.objects.owners.read",
        ]
    )
    metadata: ClassVar[ProviderMetadata] = ProviderMetadata(
        id="hubspot",
        name="HubSpot",
        description=("Connect a HubSpot app with OAuth to call HubSpot CRM REST APIs."),
        requires_config=True,
        enabled=True,
        api_docs_url=HUBSPOT_API_DOCS_URL,
        setup_guide_url=HUBSPOT_SETUP_GUIDE_URL,
        troubleshooting_url=HUBSPOT_SETUP_GUIDE_URL,
    )
    default_authorization_endpoint: ClassVar[str | None] = (
        HUBSPOT_AUTHORIZATION_ENDPOINT
    )
    default_token_endpoint: ClassVar[str | None] = HUBSPOT_TOKEN_ENDPOINT

    def _get_token_endpoint_auth_method(self) -> str | None:
        """HubSpot expects client credentials in the token request body."""
        if self.client_secret:
            return "client_secret_post"
        return super()._get_token_endpoint_auth_method()
