"""Unit and security-gate tests for tracecat.agent.gateway_credentials."""

from __future__ import annotations

import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import orjson
import pytest
from cryptography.fernet import Fernet
from litellm.proxy._types import ProxyException
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as tracecat_config
from tracecat.agent import gateway, gateway_credentials
from tracecat.agent.exceptions import ProviderFederationSettingsError
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.contexts import ctx_role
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
    ScopeDeniedError,
    TracecatAuthorizationError,
    TracecatValidationError,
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


def test_gateway_import_excludes_heavy_modules() -> None:
    """Importing tracecat.agent.gateway never pulls AgentManagementService or heavy SDKs."""
    script = """
import sys
import tracecat.agent.gateway

forbidden = (
    "tracecat.agent.service",
    "tracecat.agent.access.service",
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
@pytest.mark.usefixtures("db")
async def test_catalog_scope_gates_match_main_per_row_shape(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    """Custom-provider and direct-encrypted rows require no agent:read (matching main); org-secret rows require agent:read."""
    custom_provider = AgentCustomProvider(
        organization_id=svc_organization.id,
        display_name="Synthetic Custom",
        base_url="https://custom.example.com/v1",
        passthrough=False,
        encrypted_config=encrypt_value(
            orjson.dumps({"api_key": "sk-custom-no-scope"}),
            key=encryption_key,
        ),
    )
    session.add(custom_provider)
    await session.flush()

    custom_catalog = AgentCatalog(
        organization_id=svc_organization.id,
        custom_provider_id=custom_provider.id,
        model_provider="custom-model-provider",
        model_name="synthetic/model",
        model_metadata={},
    )
    direct_encrypted_catalog = AgentCatalog(
        organization_id=svc_organization.id,
        model_provider="anthropic",
        model_name="claude-sonnet-4-5",
        model_metadata={},
        encrypted_config=encrypt_keyvalues(
            [SecretKeyValue(key="ANTHROPIC_API_KEY", value=SecretStr("sk-direct-row"))],
            key=encryption_key,
        ),
    )
    platform_catalog = AgentCatalog(
        organization_id=None,
        model_provider="openai",
        model_name="gpt-4.1",
        model_metadata={},
    )
    session.add_all([custom_catalog, direct_encrypted_catalog, platform_catalog])
    await session.flush()
    for row in (custom_catalog, direct_encrypted_catalog, platform_catalog):
        session.add(
            AgentModelAccess(
                organization_id=svc_organization.id,
                workspace_id=None,
                catalog_id=row.id,
            )
        )
    await session.commit()

    role_without_agent_read = Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        workspace_id=svc_workspace.id,
        organization_id=svc_organization.id,
        scopes=frozenset({"case:read"}),
    )

    custom_creds = await gateway_credentials.get_catalog_credentials(
        session, role=role_without_agent_read, catalog_id=custom_catalog.id
    )
    assert custom_creds == {
        "CUSTOM_MODEL_PROVIDER_API_KEY": "sk-custom-no-scope",
        "CUSTOM_MODEL_PROVIDER_BASE_URL": "https://custom.example.com/v1",
        "CUSTOM_MODEL_PROVIDER_PASSTHROUGH": "false",
        "CUSTOM_MODEL_PROVIDER_MODEL_NAME": "synthetic/model",
    }

    direct_creds = await gateway_credentials.get_catalog_credentials(
        session, role=role_without_agent_read, catalog_id=direct_encrypted_catalog.id
    )
    assert direct_creds == {"ANTHROPIC_API_KEY": "sk-direct-row"}

    with pytest.raises(ScopeDeniedError) as exc_info:
        await gateway_credentials.get_catalog_credentials(
            session, role=role_without_agent_read, catalog_id=platform_catalog.id
        )
    assert "agent:read" in exc_info.value.missing_scopes


@pytest.mark.anyio
async def test_org_provider_credentials_denies_agent_read_without_org_secret_read(
    encryption_key: str,
) -> None:
    """A role with agent:read but without org:secret:read is denied on the org-provider path."""
    del encryption_key
    role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=frozenset({"agent:read"}),
    )
    session = AsyncMock(spec=AsyncSession)

    with pytest.raises(ScopeDeniedError) as exc_info:
        await gateway_credentials.get_org_provider_credentials(
            session,
            role=role,
            provider="openai",
        )

    assert "org:secret:read" in exc_info.value.missing_scopes
    session.execute.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_catalog_org_provider_path_denies_without_org_secret_read(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    """Platform and cloud catalog rows deny a caller lacking org:secret:read."""
    session.add(
        OrganizationSecret(
            organization_id=svc_organization.id,
            name="agent-openai-credentials",
            type=SecretType.CUSTOM.value,
            encrypted_keys=encrypt_keyvalues(
                [SecretKeyValue(key="OPENAI_API_KEY", value=SecretStr("sk-synthetic"))],
                key=encryption_key,
            ),
        )
    )
    catalog = AgentCatalog(
        organization_id=None,
        model_provider="openai",
        model_name="gpt-4.1",
        model_metadata={},
    )
    session.add(catalog)
    await session.flush()
    session.add(
        AgentModelAccess(
            organization_id=svc_organization.id,
            workspace_id=None,
            catalog_id=catalog.id,
        )
    )
    await session.commit()

    agent_read_only_role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=svc_workspace.id,
        organization_id=svc_organization.id,
        scopes=frozenset({"agent:read"}),
    )

    with pytest.raises(ScopeDeniedError) as exc_info:
        await gateway_credentials.get_catalog_credentials(
            session,
            role=agent_read_only_role,
            catalog_id=catalog.id,
        )
    assert "org:secret:read" in exc_info.value.missing_scopes


@pytest.mark.anyio
async def test_workspace_credentials_enforces_agent_read_scope_and_workspace_context(
    encryption_key: str,
) -> None:
    del encryption_key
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
@pytest.mark.parametrize(
    "bad_blob",
    [
        pytest.param("not-json", id="invalid-json"),
        pytest.param('"a-string-scalar"', id="string-scalar"),
        pytest.param("123", id="number-scalar"),
        pytest.param("true", id="bool-scalar"),
        pytest.param("null", id="null-scalar"),
        pytest.param("[1, 2, 3]", id="json-array"),
        pytest.param("{}", id="empty-object"),
    ],
)
async def test_vertex_malformed_service_account_json_raises_validation_error(
    bad_blob: str,
) -> None:
    """Non-object or invalid Vertex GOOGLE_API_CREDENTIALS raises non-retryable TracecatValidationError."""
    with pytest.raises(
        TracecatValidationError,
        match="Invalid Vertex AI service account credentials JSON",
    ):
        await gateway_credentials.augment_runtime_provider_credentials(
            "vertex_ai",
            {"GOOGLE_API_CREDENTIALS": bad_blob},
            workspace_id=uuid.uuid4(),
        )


@pytest.mark.anyio
async def test_gateway_maps_vertex_validation_error_to_config_error_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def _session():
        yield AsyncMock(spec=AsyncSession)

    async def _raise_validation_error(
        session: object, *, role: object, catalog_id: uuid.UUID
    ) -> None:
        del session, role, catalog_id
        raise TracecatValidationError(
            "Vertex AI GOOGLE_API_CREDENTIALS must be a JSON object."
        )

    monkeypatch.setattr(gateway, "get_async_session_context_manager", _session)
    monkeypatch.setattr(gateway, "get_catalog_credentials", _raise_validation_error)

    with pytest.raises(ProxyException) as exc_info:
        await gateway.get_provider_credentials(
            workspace_id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            provider="vertex_ai",
            catalog_id=uuid.uuid4(),
        )

    assert exc_info.value.code == "400"
    assert exc_info.value.to_dict()["type"] == "config_error"


@pytest.mark.anyio
async def test_partial_azure_entra_credentials_raise_validation_error() -> None:
    with pytest.raises(
        TracecatValidationError,
        match="AZURE_TENANT_ID, AZURE_CLIENT_ID, and AZURE_CLIENT_SECRET",
    ):
        await gateway_credentials.augment_runtime_provider_credentials(
            "azure_openai",
            {"AZURE_TENANT_ID": "tenant-only"},
            workspace_id=uuid.uuid4(),
        )


@pytest.mark.anyio
async def test_workspace_external_secret_commits_session_before_remote_resolve(
    monkeypatch: pytest.MonkeyPatch,
    encryption_key: str,
) -> None:
    """External workspace secrets check entitlement and release the DB session before remote fetch."""
    del encryption_key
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

    with patch(
        "tracecat_ee.secrets.resolver.resolve_external_references",
        side_effect=_resolve_external,
    ):
        creds = await gateway_credentials.get_workspace_runtime_provider_credentials(
            session,
            role=role,
            provider="openai",
            check_entitlement_fn=_check_entitlement,
        )

    assert creds == {"OPENAI_API_KEY": "sk-external"}
    assert events == ["entitlement", "commit", "resolve"]


@pytest.mark.anyio
async def test_gateway_get_provider_credentials_binds_ctx_role_and_dispatches_legacy_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When catalog_id is None, gateway.get_provider_credentials binds ctx_role and uses workspace helper."""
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


@pytest.mark.anyio
async def test_workspace_credentials_reject_federation_in_gateway_credentials() -> None:
    """Workspace-scoped provider secrets cannot opt into workload identity."""
    role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"],
    )
    fake_secret = MagicMock(
        encrypted_keys="encrypted",
        store_id=None,
        external_reference=None,
    )
    fake_secrets_service = MagicMock()
    fake_secrets_service.search_secrets = AsyncMock(return_value=[fake_secret])
    fake_secrets_service.decrypt_keys.return_value = [
        SecretKeyValue(key="OPENAI_IDENTITY_PROVIDER_ID", value=SecretStr("idp_1")),
        SecretKeyValue(key="OPENAI_SERVICE_ACCOUNT_ID", value=SecretStr("sa_1")),
    ]

    with pytest.raises(ProviderFederationSettingsError):
        await gateway_credentials.get_workspace_provider_credentials(
            MagicMock(),
            role=role,
            provider="openai",
            secrets_service=fake_secrets_service,
        )


@pytest.mark.anyio
async def test_augment_runtime_credentials_skips_azure_client_secret_when_federated() -> (
    None
):
    """Federated Azure credentials skip ClientSecretCredential augmentation."""
    called = False

    async def _should_not_run(creds: dict[str, str]) -> dict[str, str]:
        nonlocal called
        called = True
        return creds

    federated = {
        "AZURE_USE_WORKLOAD_IDENTITY": "true",
        "AZURE_TENANT_ID": "tenant-1",
        "AZURE_CLIENT_ID": "client-1",
    }

    result = await gateway_credentials.augment_runtime_provider_credentials(
        "azure_openai",
        federated,
        workspace_id=uuid.uuid4(),
        resolve_azure_ad_token_fn=_should_not_run,
    )

    assert result == federated
    assert not called


@pytest.mark.anyio
async def test_get_catalog_credentials_rejects_mismatched_expected_provider() -> None:
    """Passing expected_provider rejects a catalog row belonging to another provider."""
    role = Role(
        type="service",
        user_id=None,
        service_id="tracecat-llm-gateway",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"],
    )
    catalog_row = MagicMock(
        id=uuid.uuid4(),
        model_provider="azure_openai",
        custom_provider_id=None,
        encrypted_config=None,
    )
    execute_result = MagicMock()
    execute_result.scalar_one_or_none.return_value = catalog_row
    fake_session = MagicMock()
    fake_session.execute = AsyncMock(return_value=execute_result)

    with pytest.raises(TracecatValidationError, match="azure_openai"):
        await gateway_credentials.get_catalog_credentials(
            fake_session,
            role=role,
            catalog_id=catalog_row.id,
            expected_provider="azure_ai",
        )
