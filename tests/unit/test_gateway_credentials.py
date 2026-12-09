"""Parity and import-isolation tests for tracecat.agent.gateway_credentials."""

from __future__ import annotations

import subprocess
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import orjson
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as tracecat_config
from tracecat.agent import gateway_credentials
from tracecat.agent.service import AgentManagementService
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    AgentModelAccess,
    Organization,
    OrganizationSecret,
    Secret,
    Workspace,
)
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    ScopeDeniedError,
    TracecatAuthorizationError,
)
from tracecat.secrets.constants import DEFAULT_SECRETS_ENVIRONMENT
from tracecat.secrets.encryption import encrypt_keyvalues, encrypt_value
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import SecretKeyValue


@pytest.fixture
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", key)
    return key


def _gateway_role(org: Organization, workspace: Workspace | None = None) -> Role:
    return Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=workspace.id if workspace is not None else None,
        organization_id=org.id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"],
    )


def _encrypt_kv(values: dict[str, str], key: str) -> bytes:
    return encrypt_keyvalues(
        [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in values.items()],
        key=key,
    )


async def _seed_org_secret(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    values: dict[str, str],
    encryption_key: str,
) -> None:
    session.add(
        OrganizationSecret(
            organization_id=org_id,
            name=name,
            type=SecretType.CUSTOM.value,
            encrypted_keys=_encrypt_kv(values, encryption_key),
        )
    )
    await session.flush()


async def _seed_workspace_secret(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    name: str,
    values: dict[str, str],
    encryption_key: str,
) -> None:
    session.add(
        Secret(
            workspace_id=workspace_id,
            name=name,
            environment=DEFAULT_SECRETS_ENVIRONMENT,
            type=SecretType.CUSTOM.value,
            encrypted_keys=_encrypt_kv(values, encryption_key),
        )
    )
    await session.flush()


async def _seed_catalog(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    provider: str,
    model_name: str,
    metadata: dict[str, object] | None = None,
    encrypted_config: bytes | None = None,
    custom_provider_id: uuid.UUID | None = None,
) -> AgentCatalog:
    row = AgentCatalog(
        organization_id=org_id,
        custom_provider_id=custom_provider_id,
        model_provider=provider,
        model_name=model_name,
        model_metadata=metadata or {},
        encrypted_config=encrypted_config,
    )
    session.add(row)
    await session.flush()
    return row


async def _grant_access(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    catalog_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
) -> None:
    session.add(
        AgentModelAccess(
            organization_id=org_id,
            workspace_id=workspace_id,
            catalog_id=catalog_id,
        )
    )
    await session.flush()


async def _seed_custom_provider(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    base_url: str | None = "https://llm.example.com/v1",
    passthrough: bool = False,
    encrypted_config: bytes | None = None,
) -> AgentCustomProvider:
    row = AgentCustomProvider(
        organization_id=org_id,
        display_name="Synthetic Provider",
        base_url=base_url,
        passthrough=passthrough,
        encrypted_config=encrypted_config,
    )
    session.add(row)
    await session.flush()
    return row


def test_gateway_import_excludes_heavy_modules() -> None:
    """Importing gateway and gateway_credentials never pulls AgentManagementService or heavy SDKs."""
    script = """
import sys
import tracecat.agent.gateway

forbidden = (
    "tracecat.agent.service",
    "tracecat.cases.service",
    "polyfile",
    "fickling",
    "azure.identity",
    "google.oauth2",
    "tracecat_ee.secrets.resolver",
)
loaded = [
    m for m in sys.modules
    if any(m == prefix or m.startswith(prefix + ".") for prefix in forbidden)
]
assert not loaded, f"Unexpected modules loaded by gateway: {loaded}"
"""
    subprocess.run([sys.executable, "-c", script], check=True)


@pytest.mark.anyio
async def test_get_catalog_credentials_enforces_agent_read_scope() -> None:
    role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"case:read"}),
    )
    with pytest.raises(ScopeDeniedError):
        await gateway_credentials.get_catalog_credentials(
            AsyncMock(spec=AsyncSession),
            role=role,
            catalog_id=uuid.uuid4(),
        )


@pytest.mark.anyio
async def test_workspace_credentials_enforces_agent_read_scope_and_workspace_context() -> (
    None
):
    no_scope_role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset(),
    )
    with pytest.raises(ScopeDeniedError):
        await gateway_credentials.get_workspace_runtime_provider_credentials(
            AsyncMock(spec=AsyncSession),
            role=no_scope_role,
            provider="openai",
        )

    no_workspace_role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=None,
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )
    with pytest.raises(TracecatAuthorizationError):
        await gateway_credentials.get_workspace_runtime_provider_credentials(
            AsyncMock(spec=AsyncSession),
            role=no_workspace_role,
            provider="openai",
        )


@pytest.mark.anyio
async def test_partial_azure_entra_credentials_raise_value_error() -> None:
    with pytest.raises(
        ValueError,
        match="AZURE_TENANT_ID, AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET",
    ):
        await gateway_credentials._augment_runtime_provider_credentials(
            "azure_openai",
            {"AZURE_TENANT_ID": "tenant-only"},
            workspace_id=uuid.uuid4(),
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_catalog_credentials_parity_across_row_shapes(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    """Helper and AgentManagementService return identical credentials for every catalog shape."""
    role = _gateway_role(svc_organization, svc_workspace)
    service = AgentManagementService(session=session, role=role)

    # 1. Direct/platform row backed by org secret
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-openai-credentials",
        values={"OPENAI_API_KEY": "sk-synthetic-openai"},
        encryption_key=encryption_key,
    )
    direct_catalog = await _seed_catalog(
        session,
        org_id=None,
        provider="openai",
        model_name="gpt-4.1",
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=direct_catalog.id
    )

    # 2. Cloud catalog row (Bedrock) with role ARN + metadata target keys
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-bedrock-credentials",
        values={
            "AWS_ROLE_ARN": "arn:aws:iam::111122223333:role/synthetic-bedrock",
            "AWS_REGION": "us-east-1",
        },
        encryption_key=encryption_key,
    )
    bedrock_meta_catalog = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider="bedrock",
        model_name="Claude Sonnet",
        metadata={
            "inference_profile_id": "us.anthropic.claude-sonnet-4",
            "use_converse": True,
        },
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=bedrock_meta_catalog.id
    )

    # 3. Cloud catalog row with migrated encrypted_config target fallback
    bedrock_fallback_catalog = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider="bedrock",
        model_name="Claude Haiku",
        encrypted_config=_encrypt_kv(
            {"AWS_MODEL_ID": "anthropic.claude-3-haiku-20240307-v1:0"},
            encryption_key,
        ),
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=bedrock_fallback_catalog.id
    )

    # 4. Custom provider row (CRUD JSON blob)
    crud_blob = encrypt_value(
        orjson.dumps({"api_key": "sk-crud-custom"}),
        key=encryption_key,
    )
    crud_provider = await _seed_custom_provider(
        session,
        org_id=svc_organization.id,
        base_url="https://crud.example.com/v1",
        passthrough=True,
        encrypted_config=crud_blob,
    )
    crud_catalog = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider="custom-model-provider",
        model_name="synthetic/model-a",
        custom_provider_id=crud_provider.id,
    )
    await _grant_access(session, org_id=svc_organization.id, catalog_id=crud_catalog.id)

    # 5. Custom provider legacy backfill placeholder row ("custom")
    legacy_blob = _encrypt_kv(
        {
            "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://legacy.example.com/v1",
            "CUSTOM_MODEL_PROVIDER_API_KEY": "sk-legacy-custom",
            "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "provider/upstream-model",
        },
        encryption_key,
    )
    legacy_provider = await _seed_custom_provider(
        session,
        org_id=svc_organization.id,
        base_url=None,
        passthrough=False,
        encrypted_config=legacy_blob,
    )
    legacy_catalog = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider="custom-model-provider",
        model_name="custom",
        custom_provider_id=legacy_provider.id,
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=legacy_catalog.id
    )

    # 6. Non-cloud row with direct encrypted_config
    encrypted_direct_catalog = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider="anthropic",
        model_name="claude-sonnet-4-5",
        encrypted_config=_encrypt_kv(
            {"ANTHROPIC_API_KEY": "sk-ant-row"},
            encryption_key,
        ),
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=encrypted_direct_catalog.id
    )

    await session.commit()

    for catalog_row in (
        direct_catalog,
        bedrock_meta_catalog,
        bedrock_fallback_catalog,
        crud_catalog,
        legacy_catalog,
        encrypted_direct_catalog,
    ):
        expected = await service.get_catalog_credentials(catalog_row.id)
        actual = await gateway_credentials.get_catalog_credentials(
            session,
            role=role,
            catalog_id=catalog_row.id,
        )
        assert actual is not None
        assert actual == expected

    # Missing catalog row -> both return None
    missing_id = uuid.uuid4()
    assert await service.get_catalog_credentials(missing_id) is None
    assert (
        await gateway_credentials.get_catalog_credentials(
            session, role=role, catalog_id=missing_id
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_catalog_credentials_disabled_row_raises_same_error(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    role = _gateway_role(svc_organization, svc_workspace)
    service = AgentManagementService(session=session, role=role)

    disabled_catalog = await _seed_catalog(
        session,
        org_id=None,
        provider="openai",
        model_name="gpt-4.1-mini",
    )
    allowed_catalog = await _seed_catalog(
        session,
        org_id=None,
        provider="anthropic",
        model_name="claude-sonnet-4-5",
    )
    excluded_by_override = await _seed_catalog(
        session,
        org_id=None,
        provider="openai",
        model_name="gpt-4.1",
    )
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-anthropic-credentials",
        values={"ANTHROPIC_API_KEY": "sk-override-allowed"},
        encryption_key=encryption_key,
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=allowed_catalog.id
    )
    await _grant_access(
        session, org_id=svc_organization.id, catalog_id=excluded_by_override.id
    )
    # Workspace override narrows org set to only allowed_catalog.
    await _grant_access(
        session,
        org_id=svc_organization.id,
        workspace_id=svc_workspace.id,
        catalog_id=allowed_catalog.id,
    )
    await session.commit()

    for blocked in (disabled_catalog, excluded_by_override):
        with pytest.raises(AgentModelNotEnabledError):
            await service.get_catalog_credentials(blocked.id)
        with pytest.raises(AgentModelNotEnabledError):
            await gateway_credentials.get_catalog_credentials(
                session, role=role, catalog_id=blocked.id
            )

    expected = await service.get_catalog_credentials(allowed_catalog.id)
    actual = await gateway_credentials.get_catalog_credentials(
        session, role=role, catalog_id=allowed_catalog.id
    )
    assert actual == expected == {"ANTHROPIC_API_KEY": "sk-override-allowed"}


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_workspace_provider_credentials_parity(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    role = _gateway_role(svc_organization, svc_workspace)
    service = AgentManagementService(session=session, role=role)

    await _seed_workspace_secret(
        session,
        workspace_id=svc_workspace.id,
        name="amazon_bedrock",
        values={
            "AWS_ROLE_ARN": "arn:aws:iam::111122223333:role/ws-bedrock",
            "AWS_REGION": "us-west-2",
        },
        encryption_key=encryption_key,
    )
    await session.commit()

    expected = await service.get_workspace_runtime_provider_credentials("bedrock")
    actual = await gateway_credentials.get_workspace_runtime_provider_credentials(
        session, role=role, provider="bedrock"
    )
    assert actual is not None
    assert actual == expected
    assert "TRACECAT_AWS_EXTERNAL_ID" in actual

    assert await service.get_workspace_runtime_provider_credentials("openai") is None
    assert (
        await gateway_credentials.get_workspace_runtime_provider_credentials(
            session, role=role, provider="openai"
        )
        is None
    )


@pytest.mark.anyio
async def test_workspace_external_secret_commits_session_before_remote_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External workspace secrets check entitlement and release the DB session before remote fetch."""
    events: list[str] = []
    store_id = uuid.uuid4()
    secret_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    org_id = uuid.uuid4()
    role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=workspace_id,
        organization_id=org_id,
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"],
    )

    store = MagicMock()
    store.id = store_id
    store.provider = "aws_secrets_manager"
    store.enabled = True
    store.config = {
        "provider": "aws_secrets_manager",
        "region": "us-east-1",
        "external_id": "synthetic-ext-id",
    }
    store.encrypted_access_token = None

    secret = MagicMock(spec=Secret)
    secret.id = secret_id
    secret.name = "openai"
    secret.environment = DEFAULT_SECRETS_ENVIRONMENT
    secret.source = "aws_secrets_manager"
    secret.store = store
    secret.remote_reference = "prod/openai"
    secret.remote_key_mapping = {"mode": "whole_string", "keys": ["OPENAI_API_KEY"]}

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [secret]
    exec_result = MagicMock()
    exec_result.scalars.return_value = scalars_mock

    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = exec_result

    async def _commit() -> None:
        events.append("commit")

    session.commit.side_effect = _commit

    async def _check_entitlement(*args: object, **kwargs: object) -> None:
        del args, kwargs
        events.append("entitlement")

    async def _resolve_external(refs: list[object]) -> dict[str, dict[str, str]]:
        assert len(refs) == 1
        events.append("resolve")
        return {"openai": {"OPENAI_API_KEY": "sk-external"}}

    monkeypatch.setattr(gateway_credentials, "check_entitlement", _check_entitlement)
    with patch(
        "tracecat_ee.secrets.resolver.resolve_external_references",
        side_effect=_resolve_external,
    ):
        creds = await gateway_credentials.get_workspace_runtime_provider_credentials(
            session, role=role, provider="openai"
        )

    assert creds == {"OPENAI_API_KEY": "sk-external"}
    assert events == ["entitlement", "commit", "resolve"]


@pytest.mark.anyio
async def test_gateway_get_provider_credentials_dispatches_legacy_workspace_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When catalog_id is None, gateway.get_provider_credentials binds ctx_role and uses workspace helper."""
    from contextlib import asynccontextmanager

    from tracecat.agent import gateway
    from tracecat.contexts import ctx_role

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def _session():
        captured["ctx_role_at_session_open"] = ctx_role.get()
        yield "fake-session"

    async def _fake_ws_creds(
        session: object,
        *,
        role: Role,
        provider: str,
    ) -> dict[str, str]:
        captured["session"] = session
        captured["role"] = role
        captured["provider"] = provider
        return {"OPENAI_API_KEY": "sk-ws-legacy"}

    monkeypatch.setattr(gateway, "get_async_session_context_manager", _session)
    monkeypatch.setattr(
        gateway, "get_workspace_runtime_provider_credentials", _fake_ws_creds
    )

    before_role = ctx_role.get()
    ws_id = uuid.uuid4()
    org_id = uuid.uuid4()
    creds = await gateway.get_provider_credentials(
        workspace_id=ws_id,
        organization_id=org_id,
        provider="openai",
        catalog_id=None,
    )

    assert creds == {"OPENAI_API_KEY": "sk-ws-legacy"}
    assert captured["session"] == "fake-session"
    assert captured["provider"] == "openai"
    role = captured["role"]
    assert isinstance(role, Role)
    assert captured["ctx_role_at_session_open"] == role
    assert ctx_role.get() is before_role
    assert role.service_id == "tracecat-llm-gateway"
    assert role.workspace_id == ws_id
    assert role.organization_id == org_id
