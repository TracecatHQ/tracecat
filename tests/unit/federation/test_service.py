"""DB-backed unit tests for AgentManagementService workload identity setup."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.exceptions import ProviderFederationSettingsError
from tracecat.agent.federation import exchange as exchange_module
from tracecat.agent.federation import issuer
from tracecat.agent.schemas import JwksPasteFormat
from tracecat.agent.service import AgentManagementService
from tracecat.auth.signing_keys import SigningAlgorithm
from tracecat.auth.types import Role
from tracecat.db.models import Organization, Workspace
from tracecat.exceptions import TracecatNotFoundError


def _service(
    session: AsyncSession, organization: Organization, workspace: Workspace
) -> AgentManagementService:
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=organization.id,
        workspace_id=workspace.id,
        scopes=frozenset({"agent:read", "agent:update"}),
    )
    return AgentManagementService(session=session, role=role)


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("provider", "audience", "algorithm", "paste_format"),
    [
        ("openai", exchange_module.OPENAI_AUDIENCE, "ES256", "document"),
        ("anthropic", exchange_module.ANTHROPIC_AUDIENCE, "ES256", "keys_array"),
        ("azure_openai", exchange_module.AZURE_AUDIENCE, "RS256", "document"),
        ("azure_ai", exchange_module.AZURE_AUDIENCE, "RS256", "document"),
    ],
)
async def test_workload_identity_setup_matches_registry_and_assertions(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    provider: str,
    audience: str,
    algorithm: SigningAlgorithm,
    paste_format: JwksPasteFormat,
) -> None:
    setup = await _service(
        session, svc_organization, svc_workspace
    ).get_workload_identity_setup(provider)

    assert setup.issuer_url == issuer.get_issuer_url()
    assert setup.subject == f"organization:{svc_organization.id}"
    assert setup.audience == audience
    assert setup.jwks_keys == [issuer.get_signing_key(algorithm).public_jwk]
    assert setup.jwks_paste_format == paste_format
    assert setup.registration_hint


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("provider", "error"),
    [
        ("gemini", ProviderFederationSettingsError),
        ("not-a-provider", TracecatNotFoundError),
    ],
)
async def test_workload_identity_setup_rejects_other_providers(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    provider: str,
    error: type[Exception],
) -> None:
    with pytest.raises(error):
        await _service(
            session, svc_organization, svc_workspace
        ).get_workload_identity_setup(provider)
