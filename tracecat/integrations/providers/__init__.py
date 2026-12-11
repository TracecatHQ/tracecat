from typing import Final

from tracecat.integrations.providers.atlassian.oauth import AtlassianOAuthProvider
from tracecat.integrations.providers.base import BaseOAuthProvider
from tracecat.integrations.providers.cribl.oauth import CriblOAuthProvider
from tracecat.integrations.providers.databricks import (
    DatabricksACProvider,
    DatabricksCCProvider,
)
from tracecat.integrations.providers.github.app import (
    GitHubAppInstallationProvider,
    GitHubAppUserProvider,
)
from tracecat.integrations.providers.github.mcp import GitHubMCPProvider
from tracecat.integrations.providers.github.oauth import GitHubOAuthProvider
from tracecat.integrations.providers.google import (
    GoogleAdminACProvider,
    GoogleAdminCCProvider,
    GoogleChronicleACProvider,
    GoogleChronicleCCProvider,
    GoogleCloudLoggingACProvider,
    GoogleCloudLoggingCCProvider,
    GoogleDocsACProvider,
    GoogleDocsCCProvider,
    GoogleDriveACProvider,
    GoogleDriveCCProvider,
    GoogleFormsACProvider,
    GoogleFormsCCProvider,
    GoogleGmailACProvider,
    GoogleGmailCCProvider,
    GoogleServiceAccountOAuthProvider,
    GoogleSheetsACProvider,
    GoogleSheetsCCProvider,
    GoogleSlidesACProvider,
    GoogleSlidesCCProvider,
    GoogleVaultACProvider,
    GoogleVaultCCProvider,
)
from tracecat.integrations.providers.hubspot import HubSpotOAuthProvider
from tracecat.integrations.providers.jamf.oauth import JamfOAuthProvider
from tracecat.integrations.providers.jira.mcp import JiraMCPProvider
from tracecat.integrations.providers.linear.mcp import LinearMCPProvider
from tracecat.integrations.providers.microsoft import (
    AzureDevOpsACProvider,
    AzureDevOpsCCProvider,
    AzureLogAnalyticsACProvider,
    AzureLogAnalyticsCCProvider,
    AzureManagementACProvider,
    AzureManagementCCProvider,
    MicrosoftDefenderEndpointACProvider,
    MicrosoftDefenderEndpointCCProvider,
    MicrosoftDefenderXDRACProvider,
    MicrosoftDefenderXDRCCProvider,
    MicrosoftEntraACProvider,
    MicrosoftEntraCCProvider,
    MicrosoftGraphACProvider,
    MicrosoftGraphCCProvider,
    MicrosoftGraphSecurityACProvider,
    MicrosoftGraphSecurityCCProvider,
    MicrosoftIntuneACProvider,
    MicrosoftIntuneCCProvider,
    MicrosoftOneDriveACProvider,
    MicrosoftOneDriveCCProvider,
    MicrosoftOutlookACProvider,
    MicrosoftOutlookCCProvider,
    MicrosoftSentinelACProvider,
    MicrosoftSentinelCCProvider,
    MicrosoftTeamsACProvider,
    MicrosoftTeamsCCProvider,
)
from tracecat.integrations.providers.notion.mcp import NotionMCPProvider
from tracecat.integrations.providers.paloalto.oauth import PaloAltoSCMOAuthProvider
from tracecat.integrations.providers.perplexity.mcp import PerplexityMCPProvider
from tracecat.integrations.providers.proofpoint.oauth import (
    ProofpointThreatProtectionOAuthProvider,
)
from tracecat.integrations.providers.runreveal.mcp import RunRevealMCPProvider
from tracecat.integrations.providers.salesforce import (
    SalesforceACProvider,
    SalesforceCCProvider,
)
from tracecat.integrations.providers.secureannex.mcp import SecureAnnexMCPProvider
from tracecat.integrations.providers.sentry.mcp import SentryMCPProvider
from tracecat.integrations.providers.servicenow.oauth import ServiceNowOAuthProvider
from tracecat.integrations.providers.slack.oauth import SlackOAuthProvider
from tracecat.integrations.providers.snowflake import (
    SnowflakeACProvider,
    SnowflakeCCProvider,
)
from tracecat.integrations.providers.wiz.mcp import WizMCPProvider
from tracecat.integrations.providers.workday import WorkdayOAuthProvider
from tracecat.integrations.providers.zendesk import ZendeskOAuthProvider
from tracecat.integrations.providers.zoom import ZoomServerToServerOAuthProvider
from tracecat.integrations.schemas import ProviderKey

_PROVIDER_CLASSES: list[type[BaseOAuthProvider]] = [
    AtlassianOAuthProvider,
    GitHubOAuthProvider,
    GitHubAppInstallationProvider,
    GitHubAppUserProvider,
    GitHubMCPProvider,
    CriblOAuthProvider,
    DatabricksACProvider,
    DatabricksCCProvider,
    GoogleAdminACProvider,
    GoogleAdminCCProvider,
    GoogleChronicleACProvider,
    GoogleChronicleCCProvider,
    GoogleCloudLoggingACProvider,
    GoogleCloudLoggingCCProvider,
    GoogleDocsACProvider,
    GoogleDocsCCProvider,
    GoogleDriveACProvider,
    GoogleDriveCCProvider,
    GoogleFormsACProvider,
    GoogleFormsCCProvider,
    GoogleGmailACProvider,
    GoogleGmailCCProvider,
    GoogleServiceAccountOAuthProvider,
    GoogleSheetsACProvider,
    GoogleSheetsCCProvider,
    GoogleSlidesACProvider,
    GoogleSlidesCCProvider,
    GoogleVaultACProvider,
    GoogleVaultCCProvider,
    JamfOAuthProvider,
    PaloAltoSCMOAuthProvider,
    ProofpointThreatProtectionOAuthProvider,
    JiraMCPProvider,
    LinearMCPProvider,
    NotionMCPProvider,
    PerplexityMCPProvider,
    RunRevealMCPProvider,
    SecureAnnexMCPProvider,
    SentryMCPProvider,
    WizMCPProvider,
    AzureManagementACProvider,
    AzureManagementCCProvider,
    MicrosoftSentinelACProvider,
    MicrosoftSentinelCCProvider,
    AzureLogAnalyticsACProvider,
    AzureLogAnalyticsCCProvider,
    AzureDevOpsACProvider,
    AzureDevOpsCCProvider,
    MicrosoftDefenderEndpointACProvider,
    MicrosoftDefenderEndpointCCProvider,
    MicrosoftDefenderXDRACProvider,
    MicrosoftDefenderXDRCCProvider,
    MicrosoftEntraACProvider,
    MicrosoftEntraCCProvider,
    MicrosoftIntuneACProvider,
    MicrosoftIntuneCCProvider,
    MicrosoftOneDriveACProvider,
    MicrosoftOneDriveCCProvider,
    MicrosoftGraphACProvider,
    MicrosoftGraphCCProvider,
    MicrosoftGraphSecurityACProvider,
    MicrosoftGraphSecurityCCProvider,
    MicrosoftOutlookACProvider,
    MicrosoftOutlookCCProvider,
    MicrosoftTeamsACProvider,
    MicrosoftTeamsCCProvider,
    SlackOAuthProvider,
    SnowflakeACProvider,
    SnowflakeCCProvider,
    ServiceNowOAuthProvider,
    ZoomServerToServerOAuthProvider,
    ZendeskOAuthProvider,
    WorkdayOAuthProvider,
    HubSpotOAuthProvider,
    SalesforceACProvider,
    SalesforceCCProvider,
]


def _build_provider_registry() -> dict[ProviderKey, type[BaseOAuthProvider]]:
    """Build provider registry with duplicate detection."""
    registry: dict[ProviderKey, type[BaseOAuthProvider]] = {}
    for cls in _PROVIDER_CLASSES:
        if not getattr(cls, "_include_in_registry", True):
            continue
        key = ProviderKey(id=cls.id, grant_type=cls.grant_type)
        if key in registry:
            raise ValueError(
                f"Duplicate provider key {key} for {cls.__name__} "
                f"(already registered by {registry[key].__name__})"
            )
        registry[key] = cls
    return registry


PROVIDER_REGISTRY: Final[dict[ProviderKey, type[BaseOAuthProvider]]] = (
    _build_provider_registry()
)


def get_provider_class(key: ProviderKey) -> type[BaseOAuthProvider] | None:
    """Return the provider class matching *key*, or ``None``."""
    return PROVIDER_REGISTRY.get(key)


def all_providers() -> list[type[BaseOAuthProvider]]:
    """Return all registered provider classes."""
    return list(PROVIDER_REGISTRY.values())
