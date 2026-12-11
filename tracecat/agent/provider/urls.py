"""Pure URL validation helpers for first-class LLM providers."""

from __future__ import annotations

import httpx

from tracecat.agent.config import PROVIDER_KEY_CHECKS
from tracecat.agent.provider.types import ProviderKeyCheck


def key_check_base_url(check: ProviderKeyCheck, base_url: str | None) -> str | None:
    """Return the ``/models`` base URL to check, or None for a non-provider host."""
    if not base_url:
        return check.models_base_url
    try:
        url = httpx.URL(base_url.strip())
    except httpx.InvalidURL:
        return None
    host = url.host.lower()
    if url.scheme != "https" or url.port is not None or not host:
        return None
    if not any(
        host == allowed or (allowed.startswith("*.") and host.endswith(allowed[1:]))
        for allowed in check.official_hosts
    ):
        return None
    # Keep the provider's path so a user-entered path can't redirect the check.
    return str(httpx.URL(check.models_base_url).copy_with(host=host))


def is_official_provider_base_url(provider: str, base_url: str) -> bool:
    """Return whether ``base_url`` points at the provider's own API host."""
    if (check := PROVIDER_KEY_CHECKS.get(provider)) is None:
        return False
    return key_check_base_url(check, base_url) is not None
