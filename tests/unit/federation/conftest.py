"""Shared fixtures and helpers for federation unit tests."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import jwt
import orjson
import pytest
from aiocache import Cache
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt.algorithms import RSAAlgorithm

from tests.unit.test_agent_management_service import (
    encryption_key as encryption_key,
)
from tracecat.agent.federation import credentials, issuer, keys
from tracecat.agent.federation.types import OpenAIFederation
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.auth.types import InternalServiceID, Role
from tracecat.concurrency import KeyedSingleFlight

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
WORKSPACE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")

OPENAI_FEDERATED: dict[str, str] = {
    "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
    "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
}


def resolved_credentials(
    provider: str, values: dict[str, str]
) -> ResolvedProviderCredentials:
    """Org default credentials for a provider, as resolution returns them."""
    return ResolvedProviderCredentials(
        source=ProviderCredentialSource.ORG_DEFAULT,
        provider=provider,
        values=dict(values),
    )


OPENAI_SETTINGS = OpenAIFederation(
    identity_provider_id="idp_1", service_account_id="sa_1"
)
ANTHROPIC_FEDERATED: dict[str, str] = {
    "ANTHROPIC_ORGANIZATION_ID": "ant-org",
    "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
}
OPENROUTER_FEDERATED: dict[str, str] = {
    "OPENROUTER_FEDERATION_POLICY_ID": "4b2f7d1e-8c3a-4e5f-9a6b-1c2d3e4f5a6b",
}
AZURE_FEDERATED: dict[str, str] = {
    "AZURE_USE_WORKLOAD_IDENTITY": "true",
    "AZURE_TENANT_ID": "tenant",
    "AZURE_CLIENT_ID": "client",
}


@pytest.fixture(autouse=True)
def _clear_federation_caches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    keys.clear_signing_key_cache()
    token_cache = Cache(Cache.MEMORY)
    monkeypatch.setattr(credentials, "_token_cache", token_cache)
    monkeypatch.setattr(credentials, "_inflight_tokens", KeyedSingleFlight())
    yield
    keys.clear_signing_key_cache()


async def decode_assertion(token: str, audience: str) -> dict[str, Any]:
    """Verify ``token`` against the matching JWK currently published by the issuer."""
    header = jwt.get_unverified_header(token)
    published = await keys.get_published_jwks()
    jwk = next(item for item in published if item["kid"] == header["kid"])
    public_key = RSAAlgorithm.from_jwk(orjson.dumps(jwk).decode())
    assert isinstance(public_key, RSAPublicKey)
    return jwt.decode(
        token,
        key=public_key,
        algorithms=["RS256"],
        audience=audience,
        issuer=issuer.get_issuer_url(),
    )


def gateway_role(service_id: InternalServiceID = "tracecat-llm-gateway") -> Role:
    return Role(
        type="service",
        service_id=service_id,
        workspace_id=WORKSPACE_ID,
        organization_id=ORG_ID,
    )
