"""Microsoft Intune OAuth integration built on Microsoft Graph providers."""

from typing import ClassVar

from tracecat.integrations.providers.microsoft.graph.provider import (
    GRAPH_NATIONAL_CLOUD_SETUP_INSTRUCTIONS,
    MicrosoftGraphACProvider,
    MicrosoftGraphCCProvider,
    get_graph_ac_metadata,
    get_graph_cc_metadata,
)
from tracecat.integrations.schemas import ProviderMetadata, ProviderScopes

INTUNE_API_DOCS_URL = "https://learn.microsoft.com/en-us/graph/api/resources/intune-graph-overview?view=graph-rest-1.0"


class MicrosoftIntuneACProvider(MicrosoftGraphACProvider):
    """Microsoft Intune OAuth provider for delegated permissions."""

    id: ClassVar[str] = "microsoft_intune"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(
        default=[
            "offline_access",
            "https://graph.microsoft.com/DeviceManagementManagedDevices.ReadWrite.All",
            "https://graph.microsoft.com/DeviceManagementManagedDevices.PrivilegedOperations.All",
        ],
    )
    metadata: ClassVar[ProviderMetadata] = get_graph_ac_metadata(
        id="microsoft_intune",
        name="Microsoft Intune",
        api_docs_url=INTUNE_API_DOCS_URL,
        setup_instructions=GRAPH_NATIONAL_CLOUD_SETUP_INSTRUCTIONS,
    )


class MicrosoftIntuneCCProvider(MicrosoftGraphCCProvider):
    """Microsoft Intune OAuth provider for application permissions."""

    id: ClassVar[str] = "microsoft_intune"
    scopes: ClassVar[ProviderScopes] = ProviderScopes(
        default=["https://graph.microsoft.com/.default"],
    )
    metadata: ClassVar[ProviderMetadata] = get_graph_cc_metadata(
        id="microsoft_intune",
        name="Microsoft Intune",
        api_docs_url=INTUNE_API_DOCS_URL,
        setup_instructions=GRAPH_NATIONAL_CLOUD_SETUP_INSTRUCTIONS,
    )
