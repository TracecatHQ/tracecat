"""DB-backed unit tests for AgentManagementService workload identity flows."""

from __future__ import annotations

import uuid

import pytest
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as tracecat_config
from tracecat.agent import service as agent_service
from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS
from tracecat.agent.exceptions import (
    ProviderFederationSettingsError,
    ProviderKeyCheckError,
    ProviderKeyCheckErrorCode,
)
from tracecat.agent.federation import exchange as exchange_module
from tracecat.agent.federation import issuer, keys
from tracecat.agent.schemas import (
    JwksPasteFormat,
    ModelCredentialCreate,
    ModelCredentialUpdate,
)
from tracecat.agent.service import AgentManagementService
from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentCatalog,
    AgentModelAccess,
    Organization,
    OrganizationSecret,
    Workspace,
)
from tracecat.exceptions import TracecatNotFoundError
from tracecat.secrets.encryption import decrypt_keyvalues, encrypt_keyvalues
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import SecretKeyValue


def _db_role(org: Organization, workspace: Workspace | None = None) -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        workspace_id=workspace.id if workspace is not None else None,
        organization_id=org.id,
        service_id="tracecat-api",
        scopes=frozenset({"*"}),
    )


def _db_service(
    session: AsyncSession, org: Organization, workspace: Workspace
) -> AgentManagementService:
    return AgentManagementService(session=session, role=_db_role(org, workspace))


async def _seed_org_secret(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    name: str,
    values: dict[str, str],
    encryption_key: str,
) -> None:
    encrypted_keys = encrypt_keyvalues(
        [
            SecretKeyValue(key=key, value=SecretStr(value))
            for key, value in values.items()
        ],
        key=encryption_key,
    )
    session.add(
        OrganizationSecret(
            organization_id=org_id,
            name=name,
            type=SecretType.CUSTOM.value,
            encrypted_keys=encrypted_keys,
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


@pytest.fixture
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", key)
    return key


def _encrypt(values: dict[str, str], key: str) -> bytes:
    return encrypt_keyvalues(
        [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in values.items()],
        key=key,
    )


async def _stored_provider_credentials(
    service: AgentManagementService, provider: str
) -> dict[str, str] | None:
    service.secrets_service.session.expire_all()
    return await service.get_provider_credentials(provider)


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("provider", "audience", "paste_format"),
    [
        ("openai", exchange_module.OPENAI_AUDIENCE, "document"),
        ("anthropic", exchange_module.ANTHROPIC_AUDIENCE, "keys_array"),
        ("azure_openai", exchange_module.AZURE_AUDIENCE, "document"),
        ("azure_ai", exchange_module.AZURE_AUDIENCE, "document"),
    ],
)
async def test_workload_identity_setup_matches_registry_and_assertions(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    provider: str,
    audience: str,
    paste_format: JwksPasteFormat,
) -> None:
    setup = await _db_service(
        session, svc_organization, svc_workspace
    ).get_workload_identity_setup(provider)

    assert setup.issuer_url == issuer.get_issuer_url()
    assert setup.subject == f"organization:{svc_organization.id}"
    assert setup.audience == audience
    assert setup.jwks_keys == list(await keys.get_published_jwks())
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
        await _db_service(
            session, svc_organization, svc_workspace
        ).get_workload_identity_setup(provider)


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_switching_to_workload_identity_drops_stored_api_key(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-openai-credentials",
        values={"OPENAI_API_KEY": "sk-stored", "OPENAI_BASE_URL": ""},
        encryption_key=encryption_key,
    )
    await session.commit()
    checked: list[dict[str, str]] = []

    async def accept(provider: str, credentials: dict[str, str]) -> None:
        checked.append(dict(credentials))

    monkeypatch.setattr(agent_service, "check_provider_key", accept)
    service = _db_service(session, svc_organization, svc_workspace)
    federated = {
        "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
        "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
    }

    await service.update_provider_credentials(
        "openai",
        ModelCredentialUpdate(
            credentials={"OPENAI_API_KEY": "", **federated},
            auth_method="workload_identity",
        ),
    )

    # No static key remains, so there is nothing to live-check.
    assert checked == []
    assert await _stored_provider_credentials(service, "openai") == federated


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_update_without_auth_method_keeps_the_stored_method(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    federated = {
        "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
        "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
    }
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-openai-credentials",
        values=federated,
        encryption_key=encryption_key,
    )
    await session.commit()
    checked: list[dict[str, str]] = []

    async def accept(provider: str, credentials: dict[str, str]) -> None:
        checked.append(dict(credentials))

    monkeypatch.setattr(agent_service, "check_provider_key", accept)
    service = _db_service(session, svc_organization, svc_workspace)

    await service.update_provider_credentials(
        "openai",
        ModelCredentialUpdate(
            credentials={
                "OPENAI_IDENTITY_PROVIDER_ID": "",
                "OPENAI_SERVICE_ACCOUNT_ID": "sa_2",
            }
        ),
    )

    assert checked == []
    assert await _stored_provider_credentials(service, "openai") == {
        **federated,
        "OPENAI_SERVICE_ACCOUNT_ID": "sa_2",
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_workload_identity_with_blank_ids_names_the_first_missing_id(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    service = _db_service(session, svc_organization, svc_workspace)

    with pytest.raises(ProviderKeyCheckError) as exc_info:
        await service.create_provider_credentials(
            ModelCredentialCreate(
                provider="anthropic",
                credentials={
                    "ANTHROPIC_ORGANIZATION_ID": "",
                    "ANTHROPIC_FEDERATION_RULE_ID": "",
                    "ANTHROPIC_SERVICE_ACCOUNT_ID": "",
                },
                auth_method="workload_identity",
            )
        )

    assert exc_info.value.detail["code"] == ProviderKeyCheckErrorCode.FEDERATION_INVALID
    assert exc_info.value.detail["field"] == "ANTHROPIC_ORGANIZATION_ID"
    assert await _stored_provider_credentials(service, "anthropic") is None


_AZURE_DIALOG_BLANKS = {
    "AZURE_API_VERSION": "",
    "AZURE_API_KEY": "",
    "AZURE_AD_TOKEN": "",
    "AZURE_CLIENT_SECRET": "",
}
_AZURE_IDENTITY = {"AZURE_TENANT_ID": "tenant", "AZURE_CLIENT_ID": "client"}


def _decrypt_catalog_config(row: AgentCatalog, encryption_key: str) -> dict[str, str]:
    assert row.encrypted_config is not None
    return {
        kv.key: kv.value.get_secret_value()
        for kv in decrypt_keyvalues(row.encrypted_config, key=encryption_key)
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_switching_azure_to_workload_identity_drops_catalog_secret_copies(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    stored = {
        "AZURE_API_BASE": "https://example.openai.azure.com",
        "AZURE_API_KEY": "azure-key",
        "AZURE_DEPLOYMENT_NAME": "gpt-deployment",
    }
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-azure_openai-credentials",
        values=stored,
        encryption_key=encryption_key,
    )
    row = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider="azure_openai",
        model_name="azure_openai",
        encrypted_config=encrypt_keyvalues(
            [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in stored.items()],
            key=encryption_key,
        ),
    )
    await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    await service.update_provider_credentials(
        "azure_openai",
        ModelCredentialUpdate(
            credentials={
                **_AZURE_DIALOG_BLANKS,
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "",
            },
            auth_method="workload_identity",
        ),
    )

    await session.refresh(row)
    assert _decrypt_catalog_config(row, encryption_key) == {
        "AZURE_API_BASE": "https://example.openai.azure.com",
        "AZURE_DEPLOYMENT_NAME": "gpt-deployment",
    }


async def _accept_any_key(provider: str, credentials: dict[str, str]) -> None:
    return None


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_explicit_auth_method_switches_azure_both_ways(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-azure_openai-credentials",
        values={
            **_AZURE_IDENTITY,
            "AZURE_API_BASE": "https://old.openai.azure.com",
            "AZURE_CLIENT_SECRET": "old-secret",
        },
        encryption_key=encryption_key,
    )
    await session.commit()
    monkeypatch.setattr(agent_service, "check_provider_key", _accept_any_key)
    service = _db_service(session, svc_organization, svc_workspace)
    shared = {
        **_AZURE_IDENTITY,
        "AZURE_API_BASE": "https://new.openai.azure.com",
        "AZURE_API_VERSION": "",
    }

    # Blank shared fields keep stored values; the stored client secret is dropped.
    await service.update_provider_credentials(
        "azure_openai",
        ModelCredentialUpdate(
            credentials={**shared, "AZURE_TENANT_ID": ""},
            auth_method="workload_identity",
        ),
    )

    stored = await _stored_provider_credentials(service, "azure_openai")
    assert stored == {
        **shared,
        "AZURE_USE_WORKLOAD_IDENTITY": "true",
    }

    await service.update_provider_credentials(
        "azure_openai",
        ModelCredentialUpdate(
            credentials={**shared, "AZURE_API_KEY": "azure-key", "AZURE_AD_TOKEN": ""},
            auth_method="api_key",
        ),
    )

    stored = await _stored_provider_credentials(service, "azure_openai")
    assert stored == {
        **shared,
        "AZURE_API_KEY": "azure-key",
        "AZURE_AD_TOKEN": "",
        "AZURE_USE_WORKLOAD_IDENTITY": "false",
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_explicit_api_key_method_drops_stored_federation_ids(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-anthropic-credentials",
        values={
            "ANTHROPIC_ORGANIZATION_ID": "ant-org",
            "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
            "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
            "ANTHROPIC_WORKSPACE_ID": "wrkspc_1",
        },
        encryption_key=encryption_key,
    )
    await session.commit()
    checked: list[dict[str, str]] = []

    async def accept(provider: str, credentials: dict[str, str]) -> None:
        checked.append(dict(credentials))

    monkeypatch.setattr(agent_service, "check_provider_key", accept)
    service = _db_service(session, svc_organization, svc_workspace)
    # Federation IDs a client still sends are dropped with the stored ones.
    edit = {
        "ANTHROPIC_API_KEY": "sk-ant",
        "ANTHROPIC_BASE_URL": "",
        "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_2",
    }

    await service.update_provider_credentials(
        "anthropic", ModelCredentialUpdate(credentials=edit, auth_method="api_key")
    )

    expected = {"ANTHROPIC_API_KEY": "sk-ant", "ANTHROPIC_BASE_URL": ""}
    assert checked == [expected]
    assert await _stored_provider_credentials(service, "anthropic") == expected


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_explicit_workload_identity_method_on_create(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    service = _db_service(session, svc_organization, svc_workspace)

    await service.create_provider_credentials(
        ModelCredentialCreate(
            provider="azure_ai",
            credentials={
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "https://example.services.ai.azure.com/anthropic",
                "AZURE_API_KEY": "",
            },
            auth_method="workload_identity",
        )
    )

    assert await _stored_provider_credentials(service, "azure_ai") == {
        **_AZURE_IDENTITY,
        "AZURE_API_BASE": "https://example.services.ai.azure.com/anthropic",
        "AZURE_USE_WORKLOAD_IDENTITY": "true",
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_auth_method_on_provider_without_workload_identity(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_service, "check_provider_key", _accept_any_key)
    service = _db_service(session, svc_organization, svc_workspace)

    with pytest.raises(ProviderKeyCheckError) as exc_info:
        await service.create_provider_credentials(
            ModelCredentialCreate(
                provider="gemini",
                credentials={"GEMINI_API_KEY": "key"},
                auth_method="workload_identity",
            )
        )
    assert exc_info.value.detail["code"] == ProviderKeyCheckErrorCode.FEDERATION_INVALID
    assert await _stored_provider_credentials(service, "gemini") is None

    await service.create_provider_credentials(
        ModelCredentialCreate(
            provider="gemini",
            credentials={"GEMINI_API_KEY": "key"},
            auth_method="api_key",
        )
    )
    assert await _stored_provider_credentials(service, "gemini") == {
        "GEMINI_API_KEY": "key"
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_switching_direct_provider_to_workload_identity_reads_live_secret(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    provider: str,
) -> None:
    api_key_field, federated = {
        "openai": (
            "OPENAI_API_KEY",
            {
                "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
                "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
            },
        ),
        "anthropic": (
            "ANTHROPIC_API_KEY",
            {
                "ANTHROPIC_ORGANIZATION_ID": "ant-org",
                "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
                "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
            },
        ),
    }[provider]
    stored = {api_key_field: "copied-key"}
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name=f"agent-{provider}-credentials",
        values=stored,
        encryption_key=encryption_key,
    )
    row = await _seed_catalog(
        session,
        org_id=svc_organization.id,
        provider=provider,
        model_name=f"{provider}-model",
        encrypted_config=_encrypt(stored, encryption_key),
    )
    await _grant_access(session, org_id=svc_organization.id, catalog_id=row.id)
    await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    await service.update_provider_credentials(
        provider,
        ModelCredentialUpdate(
            credentials={api_key_field: "", **federated},
            auth_method="workload_identity",
        ),
    )

    await session.refresh(row)
    assert row.encrypted_config is None
    assert await service.get_catalog_credentials(row.id) == federated


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(
    ("provider", "stored", "expected"),
    [
        ("openai", None, None),
        ("openai", {"OPENAI_API_KEY": "sk-1"}, "api_key"),
        (
            "openai",
            {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1", "OPENAI_SERVICE_ACCOUNT_ID": "sa"},
            "workload_identity",
        ),
        (
            "azure_openai",
            {**_AZURE_IDENTITY, "AZURE_USE_WORKLOAD_IDENTITY": "true"},
            "workload_identity",
        ),
        ("azure_openai", {**_AZURE_IDENTITY, "AZURE_CLIENT_SECRET": "s"}, "api_key"),
    ],
)
async def test_provider_config_reports_stored_auth_method(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    provider: str,
    stored: dict[str, str] | None,
    expected: str | None,
) -> None:
    if stored is not None:
        await _seed_org_secret(
            session,
            org_id=svc_organization.id,
            name=f"agent-{provider}-credentials",
            values=stored,
            encryption_key=encryption_key,
        )
        await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    config = await service.get_provider_credential_config(provider)

    assert config.supports_workload_identity
    assert config.auth_method == expected
    assert [field.key for field in config.fields] == [
        field.key for field in PROVIDER_CREDENTIAL_CONFIGS[provider].fields
    ]


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_provider_config_without_workload_identity_has_no_auth_method(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-gemini-credentials",
        values={"GEMINI_API_KEY": "key"},
        encryption_key=encryption_key,
    )
    await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    config = await service.get_provider_credential_config("gemini")

    assert not config.supports_workload_identity
    assert config.auth_method is None


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_provider_config_without_secret_read_scope_has_no_auth_method(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-openai-credentials",
        values={"OPENAI_API_KEY": "sk-1"},
        encryption_key=encryption_key,
    )
    await session.commit()
    role = _db_role(svc_organization, svc_workspace).model_copy(
        update={"scopes": frozenset({"agent:read"})}
    )
    service = AgentManagementService(session=session, role=role)

    config = await service.get_provider_credential_config("openai")

    assert config.supports_workload_identity
    assert config.auth_method is None


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_update_without_auth_method_rejects_static_key_when_workload_identity_stored(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-openai-credentials",
        values={
            "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
            "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
        },
        encryption_key=encryption_key,
    )
    await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    with pytest.raises(ProviderKeyCheckError) as exc_info:
        await service.update_provider_credentials(
            "openai",
            ModelCredentialUpdate(
                credentials={
                    "OPENAI_API_KEY": "sk-new",
                    "OPENAI_IDENTITY_PROVIDER_ID": "",
                    "OPENAI_SERVICE_ACCOUNT_ID": "",
                }
            ),
        )

    assert exc_info.value.detail["code"] is ProviderKeyCheckErrorCode.FEDERATION_INVALID
    assert exc_info.value.detail["field"] == "OPENAI_API_KEY"


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_update_without_auth_method_fails_loudly_on_corrupt_secret(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
) -> None:
    other_key = Fernet.generate_key().decode()
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name="agent-openai-credentials",
        values={
            "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
            "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
        },
        encryption_key=other_key,
    )
    await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    # Read-only dialog config still degrades gracefully so admin can reopen it.
    config = await service.get_provider_credential_config("openai")
    assert config.auth_method is None

    # Update without explicit auth_method must fail loudly, not silently pick api_key.
    with pytest.raises(InvalidToken):
        await service.update_provider_credentials(
            "openai",
            ModelCredentialUpdate(
                credentials={"OPENAI_API_KEY": "sk-new"},
            ),
        )
