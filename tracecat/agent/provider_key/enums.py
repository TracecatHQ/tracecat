"""Enums for named LLM provider keys."""

from enum import StrEnum


class ProviderKeyAuthMethod(StrEnum):
    """How a provider key authenticates with its provider."""

    API_KEY = "api_key"
    """A stored API key or credential set."""
    WORKLOAD_IDENTITY = "workload_identity"
    """Federation settings exchanged for a short-lived token; stores no secret."""
