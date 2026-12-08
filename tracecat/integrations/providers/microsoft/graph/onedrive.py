"""Microsoft OneDrive OAuth integration built on Microsoft Graph providers."""

from typing import ClassVar

from tracecat.integrations.providers.microsoft.graph.provider import (
    GRAPH_NATIONAL_CLOUD_SETUP_INSTRUCTIONS,
    MicrosoftGraphACProvider,
    MicrosoftGraphCCProvider,
    get_graph_ac_metadata,
    get_graph_cc_metadata,
)
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes

ONEDRIVE_API_DOCS_URL = (
    "https://learn.microsoft.com/en-us/graph/api/resources/onedrive?view=graph-rest-1.0"
)


class MicrosoftOneDriveACProvider(MicrosoftGraphACProvider):
    """Microsoft OneDrive OAuth provider for delegated permissions."""

    id: ClassVar[str] = "microsoft_onedrive"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(
        default=[
            "offline_access",
            "https://graph.microsoft.com/Files.ReadWrite.All",
        ],
    )
    metadata: ClassVar[ProviderMetadata] = get_graph_ac_metadata(
        id="microsoft_onedrive",
        name="Microsoft OneDrive",
        api_docs_url=ONEDRIVE_API_DOCS_URL,
        setup_instructions=GRAPH_NATIONAL_CLOUD_SETUP_INSTRUCTIONS,
    )


class MicrosoftOneDriveCCProvider(MicrosoftGraphCCProvider):
    """Microsoft OneDrive OAuth provider for application permissions."""

    id: ClassVar[str] = "microsoft_onedrive"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(
        default=["https://graph.microsoft.com/.default"],
    )
    metadata: ClassVar[ProviderMetadata] = get_graph_cc_metadata(
        id="microsoft_onedrive",
        name="Microsoft OneDrive",
        api_docs_url=ONEDRIVE_API_DOCS_URL,
        setup_instructions=GRAPH_NATIONAL_CLOUD_SETUP_INSTRUCTIONS,
    )
