"""Tests for AgentProviderKeyService."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as tracecat_config
from tracecat.agent.exceptions import (
    ProviderKeyAlreadyBoundError,
    ProviderKeyAuthMethodMismatchError,
    ProviderKeyCheckError,
    ProviderKeyCheckErrorCode,
    ProviderKeyNameTakenError,
)
from tracecat.agent.federation.credentials import FEDERATED_PROVIDERS
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.provider_key import service as provider_key_service_module
from tracecat.agent.provider_key.enums import ProviderKeyAuthMethod
from tracecat.agent.provider_key.schemas import (
    AgentProviderKeyBindingCreate,
    AgentProviderKeyBindingUpdate,
    AgentProviderKeyCreate,
    AgentProviderKeyRead,
    AgentProviderKeyUpdate,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.service import AuditService
from tracecat.auth.types import Role
from tracecat.authz.scopes import ORG_MEMBER_SCOPES
from tracecat.db.errors import is_foreign_key_violation
from tracecat.db.models import (
    AgentPreset,
    AgentProviderKey,
    AgentProviderKeyBinding,
    Organization,
    Workspace,
)
from tracecat.db.rls import set_rls_context_from_role
from tracecat.exceptions import (
    ScopeDeniedError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import PageParams
from tracecat.secrets.encryption import encrypt_keyvalues
from tracecat.secrets.schemas import SecretKeyValue

pytestmark = pytest.mark.usefixtures("db")

CHECKED_KEYS: list[dict[str, str]] = []


@pytest.fixture(autouse=True)
def isolate_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )
    CHECKED_KEYS.clear()

    async def _check_provider_key(_provider: str, values: Mapping[str, str]) -> None:
        CHECKED_KEYS.append(dict(values))

    monkeypatch.setattr(
        provider_key_service_module, "check_provider_key", _check_provider_key
    )


@pytest.fixture
def service(session: AsyncSession, svc_workspace: Workspace) -> AgentProviderKeyService:
    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=svc_workspace.organization_id,
        service_id="tracecat-api",
        scopes=frozenset({"*"}),
    )
    return AgentProviderKeyService(session, role=role)


@pytest.fixture
async def other_workspace(session: AsyncSession, svc_workspace: Workspace) -> Workspace:
    workspace = Workspace(name="other", organization_id=svc_workspace.organization_id)
    session.add(workspace)
    await session.commit()
    return workspace


async def _preset(session: AsyncSession, workspace: Workspace) -> AgentPreset:
    preset = AgentPreset(
        workspace_id=workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="gpt-5",
        model_provider="openai",
    )
    session.add(preset)
    await session.commit()
    return preset


async def _key(
    service: AgentProviderKeyService, name: str, provider: str = "openai"
) -> AgentProviderKeyRead:
    field = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}[provider]
    return await service.create_key(
        AgentProviderKeyCreate(
            provider=provider,
            name=name,
            credentials={field: SecretStr(f"sk-{name}")},
        )
    )


def _bind_preset(
    key: AgentProviderKeyRead, preset: AgentPreset
) -> AgentProviderKeyBindingCreate:
    return AgentProviderKeyBindingCreate(
        key_id=key.id, workspace_id=preset.workspace_id, preset_id=preset.id
    )


@pytest.mark.anyio
async def test_create_and_list_never_return_values(
    session: AsyncSession, service: AgentProviderKeyService
) -> None:
    created = await service.create_key(
        AgentProviderKeyCreate(
            provider="openai",
            name="SOC budget",
            credentials={
                "OPENAI_API_KEY": SecretStr("sk-plaintext"),
                "OPENAI_BASE_URL": SecretStr("https://api.openai.com/v1"),
            },
        )
    )
    page = await service.list_keys(PageParams(), provider="openai")

    assert [key.id for key in page.items] == [created.id]
    assert page.items[0].credential_keys == ["OPENAI_API_KEY", "OPENAI_BASE_URL"]
    assert page.items[0].auth_method == "api_key"
    assert page.items[0].workload_identity is None
    assert "sk-plaintext" not in page.model_dump_json()
    stored = await session.get(AgentProviderKey, created.id)
    assert stored is not None and b"sk-plaintext" not in stored.encrypted_keys
    assert CHECKED_KEYS == [
        {
            "OPENAI_API_KEY": "sk-plaintext",
            "OPENAI_BASE_URL": "https://api.openai.com/v1",
        }
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "credentials", "message"),
    [
        ("nope", {"API_KEY": "x"}, "Unknown provider"),
        ("openai", {"OPENAI_API_KEY": "x", "EXTRA": "y"}, "Unknown credential"),
        ("openai", {"OPENAI_BASE_URL": "https://x"}, "requires an API key"),
    ],
)
async def test_create_rejects_credentials_outside_provider_config(
    service: AgentProviderKeyService,
    provider: str,
    credentials: dict[str, str],
    message: str,
) -> None:
    params = AgentProviderKeyCreate.model_validate(
        {"provider": provider, "name": "bad", "credentials": credentials}
    )
    with pytest.raises(TracecatValidationError, match=message):
        await service.create_key(params)
    assert CHECKED_KEYS == []


@pytest.mark.anyio
async def test_custom_model_provider_cannot_be_created_or_bound_as_a_key(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    credentials = {"CUSTOM_MODEL_PROVIDER_API_KEY": SecretStr("sk-x")}
    with pytest.raises(TracecatValidationError, match="per model in the catalog"):
        await service.create_key(
            AgentProviderKeyCreate(
                provider="custom-model-provider", name="c", credentials=credentials
            )
        )
    # A key stored before creation was rejected still cannot be bound.
    key = AgentProviderKey(
        organization_id=svc_workspace.organization_id,
        provider="custom-model-provider",
        name="c",
        encrypted_keys=b"unread",
    )
    session.add(key)
    await session.commit()
    with pytest.raises(TracecatValidationError, match="per model in the catalog"):
        await service.create_binding(
            AgentProviderKeyBindingCreate(key_id=key.id, workspace_id=svc_workspace.id)
        )


@pytest.mark.anyio
async def test_key_name_is_unique_per_provider(
    service: AgentProviderKeyService,
) -> None:
    await _key(service, "shared")
    await _key(service, "shared", provider="anthropic")

    with pytest.raises(ProviderKeyNameTakenError):
        await _key(service, "shared")


@pytest.mark.anyio
async def test_update_rotates_values_in_place(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    created = await service.create_key(
        AgentProviderKeyCreate(
            provider="openai",
            name="rotating",
            credentials={
                "OPENAI_API_KEY": SecretStr("sk-old"),
                "OPENAI_BASE_URL": SecretStr("https://proxy.example.com/v1"),
            },
        )
    )
    binding = await service.create_binding(
        AgentProviderKeyBindingCreate(key_id=created.id, workspace_id=svc_workspace.id)
    )

    # A blank value keeps the stored one.
    updated = await service.update_key(
        created.id,
        AgentProviderKeyUpdate(
            name="rotated",
            credentials={
                "OPENAI_API_KEY": SecretStr("sk-new"),
                "OPENAI_BASE_URL": SecretStr(""),
            },
        ),
    )
    stored = await session.get(AgentProviderKey, created.id)

    assert updated.id == created.id
    assert updated.name == "rotated"
    assert stored is not None
    expected = {
        "OPENAI_API_KEY": "sk-new",
        "OPENAI_BASE_URL": "https://proxy.example.com/v1",
    }
    assert provider_key_service_module.decrypt_provider_key_values(stored) == expected
    assert CHECKED_KEYS[-1] == expected
    assert [b.id for b in (await service.list_bindings(PageParams())).items] == [
        binding.id
    ]

    checks = len(CHECKED_KEYS)
    renamed = await service.update_key(created.id, AgentProviderKeyUpdate(name="r2"))
    assert renamed.name == "r2"
    assert len(CHECKED_KEYS) == checks


@pytest.mark.anyio
async def test_update_drops_omitted_fields_and_requires_the_rest(
    service: AgentProviderKeyService, session: AsyncSession
) -> None:
    created = await service.create_key(
        AgentProviderKeyCreate(
            provider="openai",
            name="replaced",
            credentials={
                "OPENAI_API_KEY": SecretStr("sk-old"),
                "OPENAI_BASE_URL": SecretStr("https://proxy.example.com/v1"),
            },
        )
    )

    await service.update_key(
        created.id,
        AgentProviderKeyUpdate(credentials={"OPENAI_API_KEY": SecretStr("")}),
    )
    stored = await session.get(AgentProviderKey, created.id)
    assert stored is not None
    assert provider_key_service_module.decrypt_provider_key_values(stored) == {
        "OPENAI_API_KEY": "sk-old"
    }

    with pytest.raises(TracecatValidationError, match="requires an API key"):
        await service.update_key(
            created.id,
            AgentProviderKeyUpdate(
                credentials={"OPENAI_BASE_URL": SecretStr("https://x")}
            ),
        )


WORKLOAD_IDENTITY_SETTINGS: dict[str, dict[str, str]] = {
    "openai": {
        "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
        "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
    },
    "anthropic": {
        "ANTHROPIC_ORGANIZATION_ID": "ant-org",
        "ANTHROPIC_FEDERATION_RULE_ID": "fdrl_1",
        "ANTHROPIC_SERVICE_ACCOUNT_ID": "svac_1",
    },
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
    "openrouter": {
        "OPENROUTER_FEDERATION_POLICY_ID": "4b2f7d1e-8c3a-4e5f-9a6b-1c2d3e4f5a6b",
        "OPENROUTER_BASE_URL": "https://openrouter.ai/api/v1",
        "OPENROUTER_PASSTHROUGH": "false",
    },
}


def _workload_identity_key(
    provider: str, name: str, settings: Mapping[str, str]
) -> AgentProviderKeyCreate:
    return AgentProviderKeyCreate.model_validate(
        {
            "provider": provider,
            "name": name,
            "auth_method": "workload_identity",
            "credentials": dict(settings),
        }
    )


@pytest.mark.anyio
@pytest.mark.parametrize("provider", sorted(WORKLOAD_IDENTITY_SETTINGS))
async def test_workload_identity_key_stores_settings_and_binds(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    provider: str,
) -> None:
    settings = WORKLOAD_IDENTITY_SETTINGS[provider]

    created = await service.create_key(
        _workload_identity_key(provider, "federated", settings)
    )
    binding = await service.create_binding(
        AgentProviderKeyBindingCreate(key_id=created.id, workspace_id=svc_workspace.id)
    )

    assert created.auth_method == "workload_identity"
    assert created.workload_identity is not None
    assert created.workload_identity.issuer_url.endswith("/oauth/workload-identity")
    assert created.workload_identity.subject == (
        f"organization:{svc_workspace.organization_id}"
    )
    assert created.workload_identity.audience == FEDERATED_PROVIDERS[provider].audience
    assert binding.key_id == created.id
    # Settings are not secrets, so the provider is not called to check them.
    assert CHECKED_KEYS == []
    stored = await session.get(AgentProviderKey, created.id)
    assert stored is not None
    values = provider_key_service_module.decrypt_provider_key_values(stored)
    assert settings.items() <= values.items()
    if provider.startswith("azure"):
        assert values["AZURE_USE_WORKLOAD_IDENTITY"] == "true"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "credentials", "message"),
    [
        ("gemini", {"GEMINI_API_KEY": "x"}, "does not support workload identity"),
        (
            "openai",
            {**WORKLOAD_IDENTITY_SETTINGS["openai"], "OPENAI_API_KEY": "sk-x"},
            "pass auth_method='api_key'",
        ),
        (
            "openai",
            {"OPENAI_IDENTITY_PROVIDER_ID": "idp_1"},
            "requires OPENAI_SERVICE_ACCOUNT_ID",
        ),
        (
            "openai",
            {
                **WORKLOAD_IDENTITY_SETTINGS["openai"],
                "OPENAI_BASE_URL": "https://proxy.example.com/v1",
            },
            "official base URL",
        ),
    ],
    ids=["unsupported-provider", "with-api-key", "incomplete", "unofficial-host"],
)
async def test_workload_identity_key_rejects_invalid_settings(
    service: AgentProviderKeyService,
    provider: str,
    credentials: dict[str, str],
    message: str,
) -> None:
    with pytest.raises(ProviderKeyCheckError, match=message) as exc_info:
        await service.create_key(_workload_identity_key(provider, "bad", credentials))
    assert exc_info.value.detail["code"] == ProviderKeyCheckErrorCode.FEDERATION_INVALID


@pytest.mark.anyio
async def test_api_key_rejects_workload_identity_fields(
    service: AgentProviderKeyService,
) -> None:
    params = AgentProviderKeyCreate.model_validate(
        {
            "provider": "openai",
            "name": "mixed",
            "credentials": {
                "OPENAI_API_KEY": "sk-x",
                "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
            },
        }
    )
    with pytest.raises(ProviderKeyCheckError, match="auth_method='workload_identity'"):
        await service.create_key(params)


@pytest.mark.anyio
async def test_update_switches_auth_method_only_with_new_credentials(
    service: AgentProviderKeyService, session: AsyncSession
) -> None:
    created = await _key(service, "switching")

    with pytest.raises(TracecatValidationError, match="requires its new credentials"):
        await service.update_key(
            created.id, AgentProviderKeyUpdate(auth_method="workload_identity")
        )

    settings = WORKLOAD_IDENTITY_SETTINGS["openai"]
    switched = await service.update_key(
        created.id,
        AgentProviderKeyUpdate.model_validate(
            {"auth_method": "workload_identity", "credentials": settings}
        ),
    )
    stored = await session.get(AgentProviderKey, created.id)

    assert switched.auth_method == "workload_identity"
    assert switched.credential_keys == sorted(settings)
    assert stored is not None
    assert provider_key_service_module.decrypt_provider_key_values(stored) == settings

    back = await service.update_key(
        created.id,
        AgentProviderKeyUpdate.model_validate(
            {"auth_method": "api_key", "credentials": {"OPENAI_API_KEY": "sk-back"}}
        ),
    )
    assert back.auth_method == "api_key"
    assert back.workload_identity is None
    assert CHECKED_KEYS[-1] == {"OPENAI_API_KEY": "sk-back"}


@pytest.mark.anyio
async def test_update_rejects_a_key_without_the_expected_auth_method(
    service: AgentProviderKeyService, session: AsyncSession
) -> None:
    created = await _key(service, "static")

    with pytest.raises(
        TracecatValidationError, match="is api_key, not workload_identity"
    ):
        await service.update_key(
            created.id,
            AgentProviderKeyUpdate.model_validate(
                {"credentials": WORKLOAD_IDENTITY_SETTINGS["openai"]}
            ),
            expected_auth_method=ProviderKeyAuthMethod.WORKLOAD_IDENTITY,
        )
    stored = await session.get(AgentProviderKey, created.id, populate_existing=True)

    assert stored is not None
    assert stored.auth_method == "api_key"


async def _corrupt(session: AsyncSession, key_id: uuid.UUID) -> None:
    """Re-encrypt the key's values under a key the service does not hold."""
    other_key = Fernet.generate_key().decode()
    await session.execute(
        sa.update(AgentProviderKey)
        .where(AgentProviderKey.id == key_id)
        .values(
            encrypted_keys=encrypt_keyvalues(
                [SecretKeyValue(key="OPENAI_API_KEY", value=SecretStr("sk-lost"))],
                key=other_key,
            )
        )
    )
    await session.commit()


@pytest.mark.anyio
async def test_undecryptable_key_lists_and_is_repaired_by_full_replacement(
    service: AgentProviderKeyService, session: AsyncSession
) -> None:
    healthy, broken = await _key(service, "healthy"), await _key(service, "broken")
    await _corrupt(session, broken.id)

    listed = {key.id: key for key in (await service.list_keys(PageParams())).items}
    assert listed[broken.id].credential_keys == []
    assert listed[broken.id].is_corrupted
    assert listed[healthy.id].credential_keys == ["OPENAI_API_KEY"]
    assert not listed[healthy.id].is_corrupted

    with pytest.raises(TracecatValidationError, match="cannot be decrypted"):
        await service.update_key(
            broken.id,
            AgentProviderKeyUpdate(
                credentials={
                    "OPENAI_API_KEY": SecretStr("sk-new"),
                    "OPENAI_BASE_URL": SecretStr(""),
                }
            ),
        )

    repaired = await service.update_key(
        broken.id,
        AgentProviderKeyUpdate(credentials={"OPENAI_API_KEY": SecretStr("sk-new")}),
    )
    assert repaired.credential_keys == ["OPENAI_API_KEY"]
    assert not repaired.is_corrupted
    stored = await session.get(AgentProviderKey, broken.id)
    assert stored is not None
    assert provider_key_service_module.decrypt_provider_key_values(stored) == {
        "OPENAI_API_KEY": "sk-new"
    }


@pytest.mark.anyio
async def test_key_whose_values_disagree_with_its_auth_method_lists_as_corrupted(
    service: AgentProviderKeyService, session: AsyncSession
) -> None:
    created = await service.create_key(
        _workload_identity_key(
            "openai", "federated", WORKLOAD_IDENTITY_SETTINGS["openai"]
        )
    )
    await session.execute(
        sa.update(AgentProviderKey)
        .where(AgentProviderKey.id == created.id)
        .values(auth_method=ProviderKeyAuthMethod.API_KEY)
    )
    await session.commit()

    (listed,) = (await service.list_keys(PageParams())).items
    assert listed.is_corrupted
    stored = await session.get(AgentProviderKey, created.id)
    assert stored is not None
    with pytest.raises(ProviderKeyAuthMethodMismatchError):
        provider_key_service_module.decrypt_provider_key_values(stored)


@pytest.mark.anyio
async def test_target_holds_one_key_per_provider(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    # A failed bind rolls back and expires loaded rows, so keep plain IDs.
    preset_id, workspace_id = (
        (await _preset(session, svc_workspace)).id,
        svc_workspace.id,
    )
    first, second = await _key(service, "first"), await _key(service, "second")
    other_provider = await _key(service, "claude", provider="anthropic")
    for preset in (preset_id, None):
        for key in (first, other_provider):
            await service.create_binding(
                AgentProviderKeyBindingCreate(
                    key_id=key.id, workspace_id=workspace_id, preset_id=preset
                )
            )
        with pytest.raises(ProviderKeyAlreadyBoundError):
            await service.create_binding(
                AgentProviderKeyBindingCreate(
                    key_id=second.id, workspace_id=workspace_id, preset_id=preset
                )
            )

    page = await service.list_bindings(PageParams(), key_id=first.id)
    # A preset binding carries its preset's workspace.
    assert {(b.preset_id, b.workspace_id) for b in page.items} == {
        (preset_id, workspace_id),
        (None, workspace_id),
    }


@pytest.mark.anyio
async def test_replacing_a_binding_key_keeps_its_target(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    preset = await _preset(session, svc_workspace)
    first, second = await _key(service, "first"), await _key(service, "second")
    claude = await _key(service, "claude", provider="anthropic")
    binding = await service.create_binding(_bind_preset(first, preset))

    replaced = await service.replace_binding_key(
        binding.id, AgentProviderKeyBindingUpdate(key_id=second.id)
    )

    assert (replaced.id, replaced.key_id) == (binding.id, second.id)
    assert (replaced.preset_id, replaced.workspace_id, replaced.provider) == (
        preset.id,
        svc_workspace.id,
        "openai",
    )
    with pytest.raises(TracecatValidationError):
        await service.replace_binding_key(
            binding.id, AgentProviderKeyBindingUpdate(key_id=claude.id)
        )
    for binding_id, key_id in ((uuid.uuid4(), first.id), (binding.id, uuid.uuid4())):
        with pytest.raises(TracecatNotFoundError):
            await service.replace_binding_key(
                binding_id, AgentProviderKeyBindingUpdate(key_id=key_id)
            )
    page = await service.list_bindings(PageParams(), preset_id=preset.id)
    assert [(b.id, b.key_id) for b in page.items] == [(binding.id, second.id)]


@pytest.mark.anyio
async def test_replacing_a_binding_key_switches_between_key_and_block(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    key = await _key(service, "first")
    binding = await service.create_binding(
        AgentProviderKeyBindingCreate(key_id=key.id, workspace_id=svc_workspace.id)
    )

    blocked = await service.replace_binding_key(
        binding.id, AgentProviderKeyBindingUpdate(key_id=None)
    )
    assert (blocked.id, blocked.key_id, blocked.provider) == (
        binding.id,
        None,
        "openai",
    )

    rebound = await service.replace_binding_key(
        binding.id, AgentProviderKeyBindingUpdate(key_id=key.id)
    )
    assert (rebound.id, rebound.key_id) == (binding.id, key.id)


@pytest.mark.anyio
async def test_preset_binds_only_when_live_in_the_given_workspace(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    other_workspace: Workspace,
) -> None:
    preset = await _preset(session, svc_workspace)
    deleted = await _preset(session, svc_workspace)
    workspace_role = service.role.model_copy(update={"workspace_id": svc_workspace.id})
    await AgentPresetService(session, role=workspace_role).delete_preset(deleted)
    key = await _key(service, "scoped")

    for params in (
        AgentProviderKeyBindingCreate(
            key_id=key.id, workspace_id=other_workspace.id, preset_id=preset.id
        ),
        AgentProviderKeyBindingCreate(
            key_id=key.id, workspace_id=svc_workspace.id, preset_id=uuid.uuid4()
        ),
        _bind_preset(key, deleted),
        AgentProviderKeyBindingCreate(key_id=key.id, workspace_id=uuid.uuid4()),
        AgentProviderKeyBindingCreate(
            key_id=uuid.uuid4(), workspace_id=svc_workspace.id
        ),
    ):
        with pytest.raises(TracecatNotFoundError):
            await service.create_binding(params)

    binding = await service.create_binding(_bind_preset(key, preset))
    await service.delete_binding(binding.id)
    assert (await service.list_bindings(PageParams())).items == []
    with pytest.raises(TracecatNotFoundError):
        await service.delete_binding(binding.id)


@pytest.mark.anyio
async def test_bind_maps_a_vanished_reference_to_not_found(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    other_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preset = await _preset(session, svc_workspace)
    key = await _key(service, "raced")

    # Simulates the preset moving or going away after the liveness check.
    monkeypatch.setattr(service, "_lock_live_preset", AsyncMock())
    with pytest.raises(TracecatNotFoundError):
        await service.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key.id, workspace_id=other_workspace.id, preset_id=preset.id
            )
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", ["bind-workspace", "bind-preset", "replace", "unbind"], ids=str
)
async def test_binding_requires_org_level_agent_update(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    operation: str,
) -> None:
    preset = await _preset(session, svc_workspace)
    key = await _key(service, "guarded")
    binding = await service.create_binding(_bind_preset(key, preset))
    # Org members lack org-level agent:update.
    member = AgentProviderKeyService(
        session, role=service.role.model_copy(update={"scopes": ORG_MEMBER_SCOPES})
    )
    calls = {
        "bind-workspace": lambda: member.create_binding(
            AgentProviderKeyBindingCreate(key_id=key.id, workspace_id=svc_workspace.id)
        ),
        "bind-preset": lambda: member.create_binding(_bind_preset(key, preset)),
        "replace": lambda: member.replace_binding_key(
            binding.id, AgentProviderKeyBindingUpdate(key_id=key.id)
        ),
        "unbind": lambda: member.delete_binding(binding.id),
    }

    with pytest.raises(ScopeDeniedError):
        await calls[operation]()


@pytest.mark.anyio
async def test_bindings_under_enforced_rls_stay_in_their_workspace(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    enforced_db_role: str,
    other_workspace: Workspace,
) -> None:
    other_workspace_id = other_workspace.id
    preset = await _preset(session, svc_workspace)
    preset_id = preset.id
    key = await _key(service, "enforced")
    preset_visible = sa.select(AgentPreset.id).where(AgentPreset.id == preset_id)
    visible_bindings = sa.select(AgentProviderKeyBinding.id)

    async def visible_in(workspace_id: uuid.UUID) -> set[uuid.UUID]:
        role = service.role.model_copy(update={"workspace_id": workspace_id})
        await set_rls_context_from_role(session, role)
        try:
            return set((await session.scalars(visible_bindings)).all())
        finally:
            await set_rls_context_from_role(session, service.role)

    await session.execute(text(f'SET ROLE "{enforced_db_role}"'))
    try:
        await set_rls_context_from_role(session, service.role)
        assert await session.scalar(preset_visible) is None

        # The org context binds a preset it cannot read directly.
        preset_binding = await service.create_binding(_bind_preset(key, preset))
        assert await session.scalar(preset_visible) is None
        other_binding = await service.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key.id, workspace_id=other_workspace_id
            )
        )

        assert {b.id for b in (await service.list_bindings(PageParams())).items} == {
            preset_binding.id,
            other_binding.id,
        }
        assert await visible_in(svc_workspace.id) == {preset_binding.id}
        assert await visible_in(other_workspace_id) == {other_binding.id}
        # The org context turns bindings in every workspace into blocks.
        await service.delete_key(key.id)
        assert {
            (b.id, b.key_id) for b in (await service.list_bindings(PageParams())).items
        } == {(preset_binding.id, None), (other_binding.id, None)}
        await service.delete_binding(preset_binding.id)
        await service.delete_binding(other_binding.id)
        assert (await service.list_bindings(PageParams())).items == []
    finally:
        await session.execute(text("RESET ROLE"))


@pytest.mark.anyio
async def test_preset_lock_rejects_a_workspace_from_another_org(
    service: AgentProviderKeyService,
    session: AsyncSession,
    enforced_db_role: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_org = Organization(
        name="Other", slug=f"other-{uuid.uuid4().hex[:8]}", is_active=True
    )
    session.add(other_org)
    await session.flush()
    foreign_workspace = Workspace(name="foreign", organization_id=other_org.id)
    session.add(foreign_workspace)
    await session.commit()
    foreign_workspace_id = foreign_workspace.id
    foreign_preset_id = (await _preset(session, foreign_workspace)).id
    key = await _key(service, "fenced")
    foreign_preset_visible = sa.select(AgentPreset.id).where(
        AgentPreset.id == foreign_preset_id
    )

    # Skips the workspace check so the lock alone must reject the foreign preset.
    monkeypatch.setattr(service, "_require_workspace", AsyncMock())

    await session.execute(text(f'SET ROLE "{enforced_db_role}"'))
    try:
        await set_rls_context_from_role(session, service.role)
        with pytest.raises(TracecatNotFoundError):
            await service._lock_live_preset(foreign_preset_id, foreign_workspace_id)
        with pytest.raises(TracecatNotFoundError):
            await service.create_binding(
                AgentProviderKeyBindingCreate(
                    key_id=key.id,
                    workspace_id=foreign_workspace_id,
                    preset_id=foreign_preset_id,
                )
            )
        # The org context is back: the foreign workspace's presets are hidden again.
        assert await session.scalar(foreign_preset_visible) is None
        assert (await service.list_bindings(PageParams())).items == []
    finally:
        await session.execute(text("RESET ROLE"))


@pytest.mark.anyio
async def test_soft_deleting_a_preset_removes_only_its_bindings(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    preset = await _preset(session, svc_workspace)
    key = await _key(service, "doomed")
    await service.create_binding(_bind_preset(key, preset))
    workspace_binding = await service.create_binding(
        AgentProviderKeyBindingCreate(key_id=key.id, workspace_id=svc_workspace.id)
    )
    workspace_role = service.role.model_copy(update={"workspace_id": svc_workspace.id})

    await AgentPresetService(session, role=workspace_role).delete_preset(preset)

    assert preset.deleted_at is not None
    assert [b.id for b in (await service.list_bindings(PageParams())).items] == [
        workspace_binding.id
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "unbound"])
async def test_deleting_a_preset_audits_its_binding_removal_once(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
    bound: bool,
) -> None:
    preset = await _preset(session, svc_workspace)
    if bound:
        await service.create_binding(
            _bind_preset(await _key(service, "openai-key"), preset)
        )
        await service.create_binding(
            _bind_preset(await _key(service, "anthropic-key", "anthropic"), preset)
        )
    create_event = AsyncMock()
    monkeypatch.setattr(AuditService, "create_event", create_event)
    workspace_role = service.role.model_copy(update={"workspace_id": svc_workspace.id})

    await AgentPresetService(session, role=workspace_role).delete_preset(preset)

    binding_events = [
        (call.kwargs["action"], call.kwargs["resource_id"], call.kwargs["status"])
        for call in create_event.await_args_list
        if call.kwargs["resource_type"] == "agent_provider_key_binding"
    ]
    expected = [
        ("delete", preset.id, AuditEventStatus.ATTEMPT),
        ("delete", preset.id, AuditEventStatus.SUCCESS),
    ]
    assert binding_events == (expected if bound else [])


@pytest.mark.anyio
async def test_database_pins_the_workspace_and_provider(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    other_workspace: Workspace,
) -> None:
    preset = await _preset(session, svc_workspace)
    key = await _key(service, "checked")
    for overrides in (
        {"workspace_id": None},
        {"workspace_id": svc_workspace.id, "provider": "anthropic"},
    ):
        values = {
            "organization_id": svc_workspace.organization_id,
            "key_id": key.id,
            "provider": "openai",
        } | overrides
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                session.add(AgentProviderKeyBinding(**values))

    with pytest.raises(IntegrityError) as excinfo:
        async with session.begin_nested():
            session.add(
                AgentProviderKeyBinding(
                    organization_id=svc_workspace.organization_id,
                    key_id=key.id,
                    provider="openai",
                    preset_id=preset.id,
                    workspace_id=other_workspace.id,
                )
            )
    assert is_foreign_key_violation(
        excinfo.value, "fk_agent_provider_key_binding_preset"
    )


@pytest.mark.anyio
async def test_bindings_cascade_with_their_preset_and_workspace(
    service: AgentProviderKeyService,
    session: AsyncSession,
    svc_workspace: Workspace,
    other_workspace: Workspace,
) -> None:
    preset = await _preset(session, svc_workspace)
    key, kept = await _key(service, "cascade"), await _key(service, "kept")
    for params in (
        _bind_preset(key, preset),
        AgentProviderKeyBindingCreate(key_id=key.id, workspace_id=other_workspace.id),
        AgentProviderKeyBindingCreate(key_id=kept.id, workspace_id=svc_workspace.id),
    ):
        await service.create_binding(params)

    await session.execute(sa.delete(AgentPreset).where(AgentPreset.id == preset.id))
    await session.execute(
        sa.delete(Workspace).where(Workspace.id == other_workspace.id)
    )
    assert [b.key_id for b in (await service.list_bindings(PageParams())).items] == [
        kept.id
    ]


@pytest.mark.anyio
async def test_deleting_a_key_leaves_its_targets_blocked(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    preset_id, workspace_id = (
        (await _preset(session, svc_workspace)).id,
        svc_workspace.id,
    )
    key = await _key(service, "deleted")
    other = await _key(service, "other", "anthropic")
    for preset in (preset_id, None):
        await service.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key.id, workspace_id=workspace_id, preset_id=preset
            )
        )
    await service.create_binding(
        AgentProviderKeyBindingCreate(key_id=other.id, workspace_id=workspace_id)
    )

    await service.delete_key(key.id)

    # Never back on the organization's default credentials.
    bindings = (await service.list_bindings(PageParams())).items
    assert {(b.key_id, b.provider, b.preset_id) for b in bindings} == {
        (None, "openai", preset_id),
        (None, "openai", None),
        (other.id, "anthropic", None),
    }
    assert [k.id for k in (await service.list_keys(PageParams())).items] == [other.id]


@pytest.mark.anyio
async def test_binding_without_a_key_blocks_its_provider_on_its_target(
    service: AgentProviderKeyService, session: AsyncSession, svc_workspace: Workspace
) -> None:
    # A failed bind rolls back and expires loaded rows, so keep plain IDs.
    preset_id, workspace_id = (
        (await _preset(session, svc_workspace)).id,
        svc_workspace.id,
    )
    key = await _key(service, "openai")
    for preset in (preset_id, None):
        blocked = await service.create_binding(
            AgentProviderKeyBindingCreate(
                provider="openai", workspace_id=workspace_id, preset_id=preset
            )
        )
        assert (blocked.key_id, blocked.provider) == (None, "openai")
        await service.create_binding(
            AgentProviderKeyBindingCreate(
                provider="anthropic", workspace_id=workspace_id, preset_id=preset
            )
        )
        # One binding per provider per target, with or without a key.
        with pytest.raises(ProviderKeyAlreadyBoundError):
            await service.create_binding(
                AgentProviderKeyBindingCreate(
                    key_id=key.id, workspace_id=workspace_id, preset_id=preset
                )
            )
        await service.delete_binding(blocked.id)
        bound = await service.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key.id,
                provider="openai",
                workspace_id=workspace_id,
                preset_id=preset,
            )
        )
        assert bound.key_id == key.id

    rows = (await session.execute(sa.select(AgentProviderKeyBinding))).scalars().all()
    assert {(r.provider, r.key_id is None, r.preset_id) for r in rows} == {
        ("anthropic", True, preset_id),
        ("anthropic", True, None),
        ("openai", False, preset_id),
        ("openai", False, None),
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"provider": "not-a-provider"},
        {"provider": "custom-model-provider"},
        {"key": True, "provider": "anthropic"},
    ],
    ids=["neither", "unknown-provider", "custom-provider", "key-of-another-provider"],
)
async def test_binding_needs_a_key_or_a_known_provider_that_matches_it(
    service: AgentProviderKeyService, svc_workspace: Workspace, params: dict[str, Any]
) -> None:
    key_id = (await _key(service, "openai")).id if params.pop("key", False) else None
    with pytest.raises(TracecatValidationError):
        await service.create_binding(
            AgentProviderKeyBindingCreate(
                key_id=key_id, workspace_id=svc_workspace.id, **params
            )
        )
    assert (await service.list_bindings(PageParams())).items == []


@pytest.mark.anyio
async def test_key_whose_provider_stopped_federating_still_lists(
    service: AgentProviderKeyService, monkeypatch: pytest.MonkeyPatch
) -> None:
    await service.create_key(
        _workload_identity_key(
            "openrouter", "federated", WORKLOAD_IDENTITY_SETTINGS["openrouter"]
        )
    )
    monkeypatch.delitem(FEDERATED_PROVIDERS, "openrouter")

    (listed,) = (await service.list_keys(PageParams())).items
    assert listed.workload_identity is None
