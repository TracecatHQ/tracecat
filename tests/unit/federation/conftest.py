"""Shared fixtures and helpers for federation unit tests."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import jwt
import pytest

from tracecat.agent.federation import issuer
from tracecat.agent.federation.types import OpenAIFederation
from tracecat.auth.signing_keys import SigningAlgorithm, clear_signing_key_caches
from tracecat.auth.types import InternalServiceID, Role

ORG_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
WORKSPACE_ID = uuid.UUID("00000000-0000-4000-8000-000000000002")

OPENAI_FEDERATED: dict[str, str] = {
    "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
    "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
}
OPENAI_SETTINGS = OpenAIFederation(
    identity_provider_id="idp_1", service_account_id="sa_1"
)
ANTHROPIC_FEDERATED: dict[str, str] = {
    "ANTHROPIC_ORGANIZATION_ID": "ant-org",
    "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
    "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
}
AZURE_FEDERATED: dict[str, str] = {
    "AZURE_USE_WORKLOAD_IDENTITY": "true",
    "AZURE_TENANT_ID": "tenant",
    "AZURE_CLIENT_ID": "client",
}


@pytest.fixture(autouse=True)
def _stable_secret(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        "tracecat.auth.signing_keys.get_user_auth_secret", lambda: "test-secret"
    )
    yield
    clear_signing_key_caches()


def decode_assertion(
    token: str, audience: str, algorithm: SigningAlgorithm = "ES256"
) -> dict[str, Any]:
    return jwt.decode(
        token,
        key=issuer.get_signing_key(algorithm).private_key.public_key(),
        algorithms=[algorithm],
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
