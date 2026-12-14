"""DB-backed unit tests for AgentManagementService workload identity flows."""

from __future__ import annotations

import httpx
import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncSession

from tests.unit.federation.conftest import OPENAI_FEDERATED
from tests.unit.test_agent_management_service import (
    _db_role,
    _db_service,
    _encrypt,
    _grant_access,
    _seed_catalog,
    _seed_org_secret,
    _stored_provider_credentials,
)
from tracecat.agent import service as agent_service
from tracecat.agent.config import PROVIDER_CREDENTIAL_CONFIGS
from tracecat.agent.exceptions import (
    ProviderFederationSettingsError,
    ProviderKeyCheckError,
    ProviderKeyCheckErrorCode,
)
from tracecat.agent.federation import credentials as credentials_module
from tracecat.agent.federation import exchange as exchange_module
from tracecat.agent.federation import issuer, keys
from tracecat.agent.schemas import (
    JwksPasteFormat,
    ModelCredentialCreate,
    ModelCredentialUpdate,
    ProviderAuthMethod,
)
from tracecat.agent.service import AgentManagementService
from tracecat.db.models import AgentCatalog, Organization, Workspace
from tracecat.exceptions import TracecatNotFoundError
from tracecat.secrets.encryption import decrypt_keyvalues

_AZURE_DIALOG_BLANKS = {
    "AZURE_API_VERSION": "",
    "AZURE_API_KEY": "",
    "AZURE_AD_TOKEN": "",
    "AZURE_CLIENT_SECRET": "",
}
_AZURE_IDENTITY = {"AZURE_TENANT_ID": "tenant", "AZURE_CLIENT_ID": "client"}


def _record_key_checks(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    checked: list[dict[str, str]] = []

    async def _accept(_provider: str, credentials: dict[str, str]) -> None:
        checked.append(dict(credentials))

    monkeypatch.setattr(agent_service, "check_provider_key", _accept)
    return checked


def _decrypt_catalog_config(row: AgentCatalog, encryption_key: str) -> dict[str, str]:
    assert row.encrypted_config is not None
    return {
        kv.key: kv.value.get_secret_value()
        for kv in decrypt_keyvalues(row.encrypted_config, key=encryption_key)
    }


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
@pytest.mark.parametrize(
    ("provider", "seeded", "update_creds", "auth_method", "expected", "expect_check"),
    [
        (
            "openai",
            {"OPENAI_API_KEY": "sk-stored", "OPENAI_BASE_URL": ""},
            {"OPENAI_API_KEY": "", **OPENAI_FEDERATED},
            "workload_identity",
            OPENAI_FEDERATED,
            False,
        ),
        (
            "openai",
            OPENAI_FEDERATED,
            {"OPENAI_IDENTITY_PROVIDER_ID": "", "OPENAI_SERVICE_ACCOUNT_ID": "sa_2"},
            None,
            {**OPENAI_FEDERATED, "OPENAI_SERVICE_ACCOUNT_ID": "sa_2"},
            False,
        ),
        (
            "anthropic",
            {
                "ANTHROPIC_ORGANIZATION_ID": "ant-org",
                "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
                "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
                "ANTHROPIC_WORKSPACE_ID": "wrkspc_1",
            },
            {
                "ANTHROPIC_API_KEY": "sk-ant",
                "ANTHROPIC_BASE_URL": "",
                "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_2",
            },
            "api_key",
            {"ANTHROPIC_API_KEY": "sk-ant", "ANTHROPIC_BASE_URL": ""},
            True,
        ),
        (
            "azure_openai",
            {
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "https://old.openai.azure.com",
                "AZURE_CLIENT_SECRET": "old-secret",
            },
            {
                **_AZURE_IDENTITY,
                "AZURE_TENANT_ID": "",
                "AZURE_API_BASE": "https://new.openai.azure.com",
                "AZURE_API_VERSION": "",
            },
            "workload_identity",
            {
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "https://new.openai.azure.com",
                "AZURE_API_VERSION": "",
                "AZURE_USE_WORKLOAD_IDENTITY": "true",
            },
            False,
        ),
        (
            "azure_openai",
            {
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "https://new.openai.azure.com",
                "AZURE_API_VERSION": "",
                "AZURE_USE_WORKLOAD_IDENTITY": "true",
            },
            {
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "https://new.openai.azure.com",
                "AZURE_API_VERSION": "",
                "AZURE_API_KEY": "azure-key",
                "AZURE_AD_TOKEN": "",
            },
            "api_key",
            {
                **_AZURE_IDENTITY,
                "AZURE_API_BASE": "https://new.openai.azure.com",
                "AZURE_API_VERSION": "",
                "AZURE_API_KEY": "azure-key",
                "AZURE_AD_TOKEN": "",
                "AZURE_USE_WORKLOAD_IDENTITY": "false",
            },
            True,
        ),
    ],
)
async def test_update_provider_credentials_switches_and_preserves_auth_method(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    seeded: dict[str, str],
    update_creds: dict[str, str],
    auth_method: ProviderAuthMethod | None,
    expected: dict[str, str],
    expect_check: bool,
) -> None:
    await _seed_org_secret(
        session,
        org_id=svc_organization.id,
        name=f"agent-{provider}-credentials",
        values=seeded,
        encryption_key=encryption_key,
    )
    await session.commit()
    checked = _record_key_checks(monkeypatch)
    service = _db_service(session, svc_organization, svc_workspace)

    await service.update_provider_credentials(
        provider,
        ModelCredentialUpdate(credentials=update_creds, auth_method=auth_method),
    )

    assert checked == ([expected] if expect_check else [])
    assert await _stored_provider_credentials(service, provider) == expected


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
async def test_updating_or_deleting_provider_credentials_invalidates_cached_token(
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
        values=OPENAI_FEDERATED,
        encryption_key=encryption_key,
    )
    await session.commit()
    exchanges = 0

    def _handler(_: httpx.Request) -> httpx.Response:
        nonlocal exchanges
        exchanges += 1
        return httpx.Response(
            200, json={"access_token": f"tok-{exchanges}", "expires_in": 3600}
        )

    async def _mint(**_: object) -> str:
        return "jwt"

    monkeypatch.setattr(credentials_module, "mint_assertion", _mint)
    monkeypatch.setattr(
        exchange_module,
        "create_outbound_http_client",
        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    spec = credentials_module.require_federated_provider("openai")
    service = _db_service(session, svc_organization, svc_workspace)

    first = await spec.resolve(
        "openai",
        OPENAI_FEDERATED,
        organization_id=svc_organization.id,
        workspace_id=svc_workspace.id,
    )
    assert first.credentials == {"OPENAI_API_KEY": "tok-1"}
    assert exchanges == 1

    # Updating settings drops the cached token immediately.
    await service.update_provider_credentials(
        "openai",
        ModelCredentialUpdate(
            credentials=OPENAI_FEDERATED, auth_method="workload_identity"
        ),
    )
    after_update = await spec.resolve(
        "openai",
        OPENAI_FEDERATED,
        organization_id=svc_organization.id,
        workspace_id=svc_workspace.id,
    )
    assert after_update.credentials == {"OPENAI_API_KEY": "tok-2"}
    assert exchanges == 2

    # Deleting credentials also drops the cached token.
    await service.delete_provider_credentials("openai")
    after_delete = await spec.resolve(
        "openai",
        OPENAI_FEDERATED,
        organization_id=svc_organization.id,
        workspace_id=svc_workspace.id,
    )
    assert after_delete.credentials == {"OPENAI_API_KEY": "tok-3"}
    assert exchanges == 3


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
        encrypted_config=_encrypt(stored, encryption_key),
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
    _record_key_checks(monkeypatch)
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
        "openai": ("OPENAI_API_KEY", OPENAI_FEDERATED),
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
        ("openai", OPENAI_FEDERATED, "workload_identity"),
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
        values=OPENAI_FEDERATED,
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
        values=OPENAI_FEDERATED,
        encryption_key=other_key,
    )
    await session.commit()
    service = _db_service(session, svc_organization, svc_workspace)

    config = await service.get_provider_credential_config("openai")
    assert config.auth_method is None

    with pytest.raises(InvalidToken):
        await service.update_provider_credentials(
            "openai",
            ModelCredentialUpdate(credentials={"OPENAI_API_KEY": "sk-new"}),
        )
