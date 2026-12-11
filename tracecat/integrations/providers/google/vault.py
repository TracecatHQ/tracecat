"""Google Vault OAuth providers."""

from typing import ClassVar

from tracecat.integrations.providers.google.common import (
    GoogleAuthorizationCodeOAuthProvider,
    get_google_ac_metadata,
    get_google_cc_metadata,
)
from tracecat.integrations.providers.google.service_account import (
    GoogleServiceAccountOAuthProvider,
)
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes

VAULT_API_DOCS_URL = "https://developers.google.com/workspace/vault/reference/rest"
VAULT_TROUBLESHOOT_URL = "https://developers.google.com/workspace/vault/support"
VAULT_SCOPES = ["https://www.googleapis.com/auth/ediscovery"]


class GoogleVaultACProvider(GoogleAuthorizationCodeOAuthProvider):
    """Google Vault provider using the authorization code flow for user access."""

    id: ClassVar[str] = "google_vault"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(default=VAULT_SCOPES)
    metadata: ClassVar[ProviderMetadata] = get_google_ac_metadata(
        id="google_vault",
        name="Google Vault",
        description=(
            "Connect a Google Workspace account with Vault privileges with OAuth to "
            "call the Vault API as that user."
        ),
        api_docs_url=VAULT_API_DOCS_URL,
        troubleshooting_url=VAULT_TROUBLESHOOT_URL,
    )


class GoogleVaultCCProvider(GoogleServiceAccountOAuthProvider):
    """Google Vault provider using service account credentials."""

    id: ClassVar[str] = "google_vault"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(default=VAULT_SCOPES)
    metadata: ClassVar[ProviderMetadata] = get_google_cc_metadata(
        id="google_vault",
        name="Google Vault",
        description=(
            "Authenticate to the Vault API with a service account JSON key. Set a "
            "subject with Vault privileges to use domain-wide delegation."
        ),
        api_docs_url=VAULT_API_DOCS_URL,
        troubleshooting_url=VAULT_TROUBLESHOOT_URL,
    )
