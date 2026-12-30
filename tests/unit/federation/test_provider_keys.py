"""Workload identity provider keys exchange tokens as organization credentials do."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.federation.conftest import (
    ANTHROPIC_FEDERATED,
    OPENAI_FEDERATED,
)
from tests.unit.federation.conftest import (
    encryption_key as encryption_key,
)
from tracecat.agent.federation import credentials, internal_router
from tracecat.agent.federation.schemas import (
    FEDERATED_CREDENTIALS_PATH,
    FederatedCredentialsRequest,
)
from tracecat.agent.federation.types import ExchangedToken, FederationSettings
from tracecat.agent.provider_key.resolution import provider_credentials_role
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyCreate,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.auth.types import Role
from tracecat.db.models import AgentPreset, Workspace

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db", "encryption_key")]

SETTINGS: dict[str, dict[str, str]] = {
    "openai": OPENAI_FEDERATED,
    "anthropic": ANTHROPIC_FEDERATED,
    "azure_openai": {
        "AZURE_API_BASE": "https://synthetic.openai.azure.com",
        "AZURE_API_VERSION": "2025-01-01",
        "AZURE_TENANT_ID": "tenant",
        "AZURE_CLIENT_ID": "client",
    },
    "azure_ai": {
        "AZURE_API_BASE": "https://synthetic.services.ai.azure.com",
        "AZURE_TENANT_ID": "tenant",
        "AZURE_CLIENT_ID": "client",
    },
}


@pytest.fixture(autouse=True)
def route_uses_test_session(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def _test_session() -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        "tracecat.service.get_async_session_context_manager", _test_session
    )


async def _bind_workload_identity_key(
    session: AsyncSession, workspace: Workspace, provider: str
) -> uuid.UUID:
    """Create a workload identity key and bind it to a new preset; return the preset."""
    admin = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=workspace.organization_id,
        service_id="tracecat-api",
        scopes=frozenset({"*"}),
    )
    keys = AgentProviderKeyService(session, role=admin)
    key = await keys.create_key(
        AgentProviderKeyCreate.model_validate(
            {
                "provider": provider,
                "name": "federated",
                "auth_method": "workload_identity",
                "credentials": SETTINGS[provider],
            }
        )
    )
    preset = AgentPreset(
        workspace_id=workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="model",
        model_provider=provider,
    )
    session.add(preset)
    await session.flush()
    await keys.create_binding(
        AgentProviderKeyBindingCreate(
            key_id=key.id, workspace_id=workspace.id, preset_id=preset.id
        )
    )
    return preset.id


@pytest.mark.parametrize("provider", sorted(SETTINGS))
async def test_bound_workload_identity_key_exchanges_its_own_settings(
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    exchanged: list[tuple[FederationSettings, str]] = []

    async def _mint(*, organization_id: uuid.UUID, audience: str) -> str:
        return f"assertion:{organization_id}:{audience}"

    async def _exchange(settings: FederationSettings, assertion: str) -> ExchangedToken:
        exchanged.append((settings, assertion))
        return ExchangedToken(token=f"token-{provider}", expires_in=600)

    # Minting is covered by the issuer tests; this checks which settings exchange.
    monkeypatch.setattr(credentials, "mint_assertion", _mint)

    spec = credentials.FEDERATED_PROVIDERS[provider]
    monkeypatch.setitem(
        credentials.FEDERATED_PROVIDERS,
        provider,
        dataclasses.replace(spec, exchange=_exchange),
    )
    preset_id = await _bind_workload_identity_key(session, svc_workspace, provider)
    gateway = provider_credentials_role(
        workspace_id=svc_workspace.id, organization_id=svc_workspace.organization_id
    )

    response = await internal_router.exchange_federated_credentials(
        Request(
            {
                "type": "http",
                "method": "POST",
                "raw_path": FEDERATED_CREDENTIALS_PATH.encode(),
            }
        ),
        gateway,
        FederatedCredentialsRequest(provider=provider, preset_id=preset_id),
    )

    assert response.credentials == {spec.token_field: f"token-{provider}"}
    assert exchanged == [
        (
            spec.parse_settings(SETTINGS[provider]),
            f"assertion:{svc_workspace.organization_id}:{spec.audience}",
        )
    ]
