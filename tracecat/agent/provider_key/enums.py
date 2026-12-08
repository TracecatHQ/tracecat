"""Enums for named LLM provider keys."""

from enum import StrEnum


class ProviderKeyAuthMethod(StrEnum):
    """How a provider key authenticates with its provider."""

    STATIC = "static"
    """A stored API key or credential set."""
