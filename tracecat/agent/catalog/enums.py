from enum import StrEnum


class PricingSource(StrEnum):
    """Origin of an ``agent_catalog_pricing`` row."""

    LIST = "list"
    CUSTOMER = "customer"
