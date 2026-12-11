"""Zoom Server-to-Server OAuth provider for Zoom REST API access."""

from typing import ClassVar

from tracecat.integrations.providers.base import ClientCredentialsOAuthProvider
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes
from tracecat.integrations.types import TokenResponse

ZOOM_TOKEN_ENDPOINT = "https://zoom.us/oauth/token?account_id={account-id}"
ZOOM_S2S_OAUTH_DOCS_URL = "https://developers.zoom.us/docs/internal-apps/s2s-oauth/"
ZOOM_API_DOCS_URL = "https://developers.zoom.us/docs/api/"


class ZoomServerToServerOAuthProvider(ClientCredentialsOAuthProvider):
    """Zoom Server-to-Server OAuth app using the account credentials grant."""

    id: ClassVar[str] = "zoom"
    # Server-to-Server OAuth scopes are granted on the Marketplace app, not requested.
    scopes: ClassVar[ProviderScopes] = ProviderScopes(default=[])
    metadata: ClassVar[ProviderMetadata] = ProviderMetadata(
        id="zoom",
        name="Zoom (Server-to-Server OAuth)",
        description=(
            "Connect a Zoom Server-to-Server OAuth app to call Zoom REST APIs "
            "for the account."
        ),
        requires_config=True,
        enabled=True,
        api_docs_url=ZOOM_API_DOCS_URL,
        setup_guide_url=ZOOM_S2S_OAUTH_DOCS_URL,
        troubleshooting_url=ZOOM_S2S_OAUTH_DOCS_URL,
    )
    # Account credentials only use the token endpoint. The base provider requires
    # both fields, so the unused authorization endpoint mirrors it.
    default_authorization_endpoint: ClassVar[str | None] = ZOOM_TOKEN_ENDPOINT
    default_token_endpoint: ClassVar[str | None] = ZOOM_TOKEN_ENDPOINT
    authorization_endpoint_help: ClassVar[str | list[str] | None] = [
        "Unused for Server-to-Server OAuth. Keep it matching the token endpoint.",
    ]
    token_endpoint_help: ClassVar[str | list[str] | None] = [
        "Replace {account-id} with the Account ID shown on the Server-to-Server "
        "OAuth app's credentials page, for example:",
        "https://zoom.us/oauth/token?account_id=AbCdEf123456",
        "Add the granular scopes the actions need on the app's Scopes page.",
    ]

    def _get_token_endpoint_auth_method(self) -> str | None:
        return "client_secret_basic"

    async def get_client_credentials_token(self) -> TokenResponse:
        """Get an account token with Zoom's ``account_credentials`` grant."""
        token = TokenResponse.from_oauth_response(
            await self.client.fetch_token(
                self.token_endpoint,
                grant_type="account_credentials",
                **self._get_additional_token_params(),
            ),
            default_scope=" ".join(self.requested_scopes),
        )
        self.logger.info(
            "Successfully acquired account credentials token", provider=self.id
        )
        return token
