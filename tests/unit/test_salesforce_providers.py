"""Pure unit tests for the Salesforce OAuth providers."""

from tracecat.integrations.enums import OAuthGrantType
from tracecat.integrations.providers import PROVIDER_REGISTRY
from tracecat.integrations.providers.salesforce import (
    SalesforceACProvider,
    SalesforceCCProvider,
)
from tracecat.integrations.schemas import ProviderKey


def test_salesforce_registers_user_and_service_grants() -> None:
    """Salesforce registers both grants under one provider id."""
    assert {
        key: PROVIDER_REGISTRY[key]
        for key in PROVIDER_REGISTRY
        if key.id == "salesforce"
    } == {
        ProviderKey(
            id="salesforce", grant_type=OAuthGrantType.AUTHORIZATION_CODE
        ): SalesforceACProvider,
        ProviderKey(
            id="salesforce", grant_type=OAuthGrantType.CLIENT_CREDENTIALS
        ): SalesforceCCProvider,
    }
    for cls in (SalesforceACProvider, SalesforceCCProvider):
        assert cls.id == cls.metadata.id == "salesforce"


def test_salesforce_scopes() -> None:
    """User OAuth requests API access and refresh; service OAuth requests none."""
    assert SalesforceACProvider.scopes.default == ["api", "refresh_token"]
    assert SalesforceCCProvider.scopes.default == []
