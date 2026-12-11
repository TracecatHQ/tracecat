"""Tests for resolving named LLM provider keys at runtime."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config as tracecat_config
from tracecat.agent.gateway_credentials import provider_credentials_role
from tracecat.agent.preset.activities import resolve_provider_runtime_config
from tracecat.agent.preset.types import ProviderRuntimeConfig
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.provider_key.service import AgentProviderKeyService
from tracecat.agent.service import AgentManagementService
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    AgentModelAccess,
    AgentPreset,
    AgentProviderKey,
    AgentProviderKeyBinding,
    AgentProviderKeyWorkspaceFallback,
    OrganizationSecret,
    Secret,
    Workspace,
)
from tracecat.db.rls import set_rls_context_from_role
from tracecat.db.tenant_rls import (
    enable_org_optional_workspace_table_rls,
    enable_org_table_rls,
)
from tracecat.exceptions import (
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotFoundError,
    AgentProviderCredentialsWorkspaceRequiredError,
)
from tracecat.integrations.aws_assume_role import build_workspace_external_id
from tracecat.secrets.encryption import encrypt_keyvalues
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import SecretKeyValue

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db")]

Source = ProviderCredentialSource


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__DB_ENCRYPTION_KEY", Fernet.generate_key().decode()
    )


def _encrypt(values: dict[str, str], key: str | None = None) -> bytes:
    return encrypt_keyvalues(
        [SecretKeyValue(key=k, value=SecretStr(v)) for k, v in values.items()],
        key=key or get_db_encryption_key(),
    )


def _values(name: str) -> dict[str, str]:
    return {"OPENAI_API_KEY": f"sk-{name}"}


def _resolved(source: Source) -> tuple[Source, dict[str, str]]:
    return source, _values(source.value)


def _shape(resolved: ResolvedProviderCredentials) -> tuple[Source, dict[str, str]]:
    """The source and values; a bound key's ID is checked on its own."""
    return resolved.source, resolved.values


async def _preset(session: AsyncSession, workspace: Workspace) -> AgentPreset:
    preset = AgentPreset(
        workspace_id=workspace.id,
        name="Triage",
        slug=f"triage-{uuid.uuid4().hex[:8]}",
        model_name="gpt-5",
        model_provider="openai",
    )
    session.add(preset)
    await session.flush()
    return preset


async def _bound_key(
    session: AsyncSession,
    workspace: Workspace,
    encrypted: bytes,
    *,
    preset: AgentPreset | None = None,
    provider: str = "openai",
) -> AgentProviderKey:
    key = AgentProviderKey(
        organization_id=workspace.organization_id,
        provider=provider,
        name=f"key-{uuid.uuid4().hex[:8]}",
        encrypted_keys=encrypted,
    )
    session.add(key)
    await session.flush()
    session.add(
        AgentProviderKeyBinding(
            organization_id=workspace.organization_id,
            key_id=key.id,
            provider=provider,
            preset_id=preset.id if preset is not None else None,
            workspace_id=workspace.id,
        )
    )
    await session.flush()
    return key


async def _catalog_row(
    session: AsyncSession,
    workspace: Workspace,
    *,
    provider: str = "openai",
    enabled: bool = True,
    encrypted_config: bytes | None = None,
    custom_provider_id: uuid.UUID | None = None,
) -> AgentCatalog:
    row = AgentCatalog(
        organization_id=workspace.organization_id,
        custom_provider_id=custom_provider_id,
        model_provider=provider,
        model_name=f"model-{uuid.uuid4().hex[:8]}",
        model_metadata={},
        encrypted_config=encrypted_config,
    )
    session.add(row)
    await session.flush()
    if enabled:
        access = AgentModelAccess(
            organization_id=workspace.organization_id, catalog_id=row.id
        )
        session.add(access)
        await session.flush()
    return row


async def _given(
    session: AsyncSession,
    workspace: Workspace,
    preset: AgentPreset | None,
    sources: set[str],
    *,
    provider: str = "openai",
    values: dict[str, str] | None = None,
) -> None:
    """Store the named credential sources; by default each OpenAI value names its source."""

    def stored(name: str) -> bytes:
        return _encrypt(values or _values(name))

    if "preset_key" in sources:
        await _bound_key(
            session, workspace, stored("preset_key"), preset=preset, provider=provider
        )
    if "workspace_key" in sources:
        await _bound_key(session, workspace, stored("workspace_key"), provider=provider)
    if "workspace_secret" in sources:
        legacy_name = "amazon_bedrock" if provider == "bedrock" else provider
        session.add(
            Secret(
                workspace_id=workspace.id,
                name=legacy_name,
                encrypted_keys=stored("workspace_secret"),
            )
        )
    if "org_default" in sources:
        session.add(
            OrganizationSecret(
                organization_id=workspace.organization_id,
                name=f"agent-{provider}-credentials",
                type=SecretType.CUSTOM.value,
                encrypted_keys=stored("org_default"),
            )
        )
    if "fallback_off" in sources:
        session.add(
            AgentProviderKeyWorkspaceFallback(
                organization_id=workspace.organization_id,
                workspace_id=workspace.id,
                allow_default_provider_credentials=False,
            )
        )
    await session.flush()


async def _assert_resolves(
    resolving: Awaitable[ResolvedProviderCredentials], expected: Source | None
) -> None:
    if expected is None:
        with pytest.raises(AgentProviderCredentialsNotFoundError):
            await resolving
    else:
        assert _shape(await resolving) == _resolved(expected)


@pytest.fixture
def agents(session: AsyncSession, svc_workspace: Workspace) -> AgentManagementService:
    role = provider_credentials_role(
        workspace_id=svc_workspace.id, organization_id=svc_workspace.organization_id
    )
    return AgentManagementService(session, role=role)


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (
            {"preset_key", "workspace_key", "org_default", "workspace_secret"},
            Source.PRESET_KEY,
        ),
        ({"workspace_key", "org_default"}, Source.WORKSPACE_KEY),
        ({"org_default", "workspace_secret"}, Source.ORG_DEFAULT),
        ({"catalog_config", "workspace_secret"}, Source.CATALOG_CONFIG),
        ({"workspace_secret"}, None),
    ],
)
async def test_catalog_run_resolution_order(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    config = (
        _encrypt(_values("catalog_config")) if "catalog_config" in sources else None
    )
    row = await _catalog_row(session, svc_workspace, encrypted_config=config)
    await _given(session, svc_workspace, preset, sources)

    await _assert_resolves(
        agents.resolve_provider_credentials(
            "openai", preset_id=preset.id, catalog_id=row.id
        ),
        expected,
    )


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (
            {"preset_key", "workspace_key", "workspace_secret", "org_default"},
            Source.PRESET_KEY,
        ),
        ({"workspace_key", "workspace_secret", "org_default"}, Source.WORKSPACE_KEY),
        ({"workspace_secret", "org_default"}, Source.WORKSPACE_SECRET),
        ({"org_default"}, None),
    ],
)
async def test_no_catalog_run_resolution_order_never_uses_org_credentials(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    await _given(session, svc_workspace, preset, sources)

    await _assert_resolves(
        agents.resolve_provider_credentials("openai", preset_id=preset.id), expected
    )


async def test_bound_key_resolution_names_the_key(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
) -> None:
    preset = await _preset(session, svc_workspace)
    preset_key = await _bound_key(
        session, svc_workspace, _encrypt(_values("preset_key")), preset=preset
    )
    workspace_key = await _bound_key(
        session, svc_workspace, _encrypt(_values("workspace_key"))
    )
    await _given(session, svc_workspace, preset, {"workspace_secret"})

    by_preset = await agents.resolve_provider_credentials("openai", preset_id=preset.id)
    by_workspace = await agents.resolve_provider_credentials("openai", preset_id=None)
    other_preset = await _preset(session, svc_workspace)
    await session.execute(
        sa.delete(AgentProviderKeyBinding).where(
            AgentProviderKeyBinding.key_id == workspace_key.id
        )
    )
    by_secret = await agents.resolve_provider_credentials(
        "openai", preset_id=other_preset.id
    )

    assert (by_preset.source, by_preset.key_id) == (Source.PRESET_KEY, preset_key.id)
    assert (by_workspace.source, by_workspace.key_id) == (
        Source.WORKSPACE_KEY,
        workspace_key.id,
    )
    assert (by_secret.source, by_secret.key_id) == (Source.WORKSPACE_SECRET, None)


@pytest.mark.parametrize("stored", ["undecryptable", "empty"])
async def test_unusable_bound_key_raises_instead_of_falling_back(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    stored: str,
) -> None:
    preset = await _preset(session, svc_workspace)
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, preset, {"workspace_key", "org_default"})
    lost_key = Fernet.generate_key().decode()
    encrypted = _encrypt({}) if stored == "empty" else _encrypt(_values("x"), lost_key)
    await _bound_key(session, svc_workspace, encrypted, preset=preset)

    with pytest.raises(AgentProviderCredentialsNotFoundError, match="openai key"):
        await agents.resolve_provider_credentials(
            "openai", preset_id=preset.id, catalog_id=row.id
        )


async def test_resolution_without_a_workspace_fails_typed(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    await _given(session, svc_workspace, None, {"org_default"})
    role = provider_credentials_role(
        workspace_id=None, organization_id=svc_workspace.organization_id
    )
    service = AgentManagementService(session, role=role)

    with pytest.raises(AgentProviderCredentialsWorkspaceRequiredError):
        await service.resolve_provider_credentials("openai", preset_id=None)


@pytest.mark.parametrize(
    ("case", "provider", "expected"),
    [
        ("disabled", "openai", None),
        ("missing", "openai", None),
        ("enabled", "anthropic", None),
        ("enabled", "", Source.ORG_DEFAULT),
        ("custom_provider", "openai", Source.CUSTOM_PROVIDER),
    ],
)
async def test_catalog_row_must_be_enabled_and_of_the_provider(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    case: str,
    provider: str,
    expected: Source | None,
) -> None:
    await _given(session, svc_workspace, None, {"org_default"})
    custom = AgentCustomProvider(
        organization_id=svc_workspace.organization_id,
        display_name="Internal",
        base_url="https://llm.example.com/v1",
        passthrough=False,
        encrypted_config=_encrypt({}),
    )
    session.add(custom)
    await session.flush()
    is_custom = case == "custom_provider"
    row = await _catalog_row(
        session,
        svc_workspace,
        provider="custom-model-provider" if is_custom else "openai",
        enabled=case != "disabled",
        custom_provider_id=custom.id if is_custom else None,
    )
    resolving = agents.resolve_provider_credentials(
        provider,
        preset_id=None,
        catalog_id=uuid.uuid4() if case == "missing" else row.id,
    )

    if expected is None:
        with pytest.raises(AgentModelNotEnabledError):
            await resolving
    else:
        assert (await resolving).source is expected


@pytest.mark.parametrize("source", ["workspace_secret", "workspace_key", "org_default"])
async def test_bedrock_external_id_is_overwritten_only_for_the_workspace_secret(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    source: str,
) -> None:
    values = {
        "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/bedrock",
        "AWS_REGION": "us-east-1",
        "TRACECAT_AWS_EXTERNAL_ID": "stored-external-id",
    }
    row = await _catalog_row(session, svc_workspace, provider="bedrock")
    await _given(
        session, svc_workspace, None, {source}, provider="bedrock", values=values
    )

    resolved = await agents.resolve_provider_credentials(
        "bedrock",
        preset_id=None,
        catalog_id=row.id if source == "org_default" else None,
    )

    # Workspace members can edit the legacy secret, so its external ID never wins.
    assert resolved.values["TRACECAT_AWS_EXTERNAL_ID"] == (
        build_workspace_external_id(svc_workspace.id)
        if source == "workspace_secret"
        else "stored-external-id"
    )


async def test_provider_credentials_role_is_a_least_privilege_service_role(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    role = provider_credentials_role(
        workspace_id=svc_workspace.id, organization_id=svc_workspace.organization_id
    )

    assert (role.type, role.user_id) == ("service", None)
    scopes = frozenset({"agent:read", "org:secret:read"})
    assert role.scopes == scopes
    assert scopes <= SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"]

    # Preflight resolves with it, whatever scopes the caller holds.
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, None, {"org_default"})
    caller = role.model_copy(
        update={"service_id": "tracecat-api", "scopes": frozenset({"workflow:execute"})}
    )
    assert await resolve_provider_runtime_config(
        session, caller, catalog_id=row.id, model_provider="openai", preset_id=None
    ) == ProviderRuntimeConfig(catalog_id=row.id, endpoint=None)


@pytest.mark.parametrize(
    ("row_state", "sources", "expected"),
    [
        ("missing", {"preset_key", "workspace_secret"}, Source.PRESET_KEY),
        ("missing", {"workspace_secret"}, Source.WORKSPACE_SECRET),
        ("no_org_key", {"workspace_secret"}, Source.WORKSPACE_SECRET),
        ("no_org_key", {"workspace_secret", "fallback_off"}, None),
        ("disabled", {"workspace_secret", "org_default"}, None),
    ],
)
async def test_catalog_preset_missing_its_row_or_org_key_drops_the_row(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    row_state: str,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    row = await _catalog_row(session, svc_workspace, enabled=row_state != "disabled")
    catalog_id = uuid.uuid4() if row_state == "missing" else row.id
    await _given(session, svc_workspace, preset, sources)

    resolving = agents.resolve_preset_provider_credentials(
        "openai", preset_id=preset.id, catalog_id=catalog_id
    )

    if expected is not None:
        resolved, kept_catalog_id = await resolving
        assert (_shape(resolved), kept_catalog_id) == (_resolved(expected), None)
    elif row_state == "disabled":
        with pytest.raises(AgentModelNotEnabledError):
            await resolving
    else:
        with pytest.raises(AgentProviderCredentialsNotFoundError, match="not allow"):
            await resolving


async def test_catalog_run_with_fallback_off_never_uses_the_legacy_secret(
    session: AsyncSession, agents: AgentManagementService, svc_workspace: Workspace
) -> None:
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, None, {"workspace_secret", "fallback_off"})

    with pytest.raises(AgentProviderCredentialsNotFoundError, match="not allow"):
        await agents.resolve_provider_credentials(
            "openai", preset_id=None, catalog_id=row.id
        )


@pytest.mark.parametrize("preset_kind", ["other_workspace", "deleted"])
async def test_foreign_or_deleted_token_preset_falls_back_to_the_workspace_key(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    preset_kind: str,
) -> None:
    await _given(session, svc_workspace, None, {"workspace_key"})
    preset_id = uuid.uuid4()
    if preset_kind == "other_workspace":
        other = Workspace(name="other", organization_id=svc_workspace.organization_id)
        session.add(other)
        await session.flush()
        foreign = await _preset(session, other)
        await _bound_key(session, other, _encrypt(_values("x")), preset=foreign)
        preset_id = foreign.id

    assert _shape(
        await agents.resolve_provider_credentials("openai", preset_id=preset_id)
    ) == _resolved(Source.WORKSPACE_KEY)


async def test_older_custom_model_provider_binding_is_skipped(
    session: AsyncSession, agents: AgentManagementService, svc_workspace: Workspace
) -> None:
    values = {"CUSTOM_MODEL_PROVIDER_API_KEY": "sk-bound"}
    await _bound_key(
        session, svc_workspace, _encrypt(values), provider="custom-model-provider"
    )

    with pytest.raises(AgentProviderCredentialsNotFoundError):
        await agents.resolve_provider_credentials(
            "custom-model-provider", preset_id=None
        )


async def test_workspace_role_resolves_only_its_bound_key_under_enforced_rls(
    session: AsyncSession,
    agents: AgentManagementService,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = Workspace(name="other", organization_id=svc_workspace.organization_id)
    session.add(other)
    await session.flush()
    await _bound_key(session, svc_workspace, _encrypt(_values("mine")))
    await _bound_key(session, other, _encrypt(_values("theirs")))
    await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for script in (
        enable_org_table_rls("agent_provider_key"),
        enable_org_optional_workspace_table_rls("agent_provider_key_binding"),
        enable_org_optional_workspace_table_rls(
            "agent_provider_key_workspace_fallback"
        ),
    ):
        for statement in filter(str.strip, script.split(";")):
            await session.execute(text(statement))
    db_role = f"rls_key_resolution_{uuid.uuid4().hex[:12]}"
    await session.execute(text(f'CREATE ROLE "{db_role}" NOSUPERUSER NOBYPASSRLS'))
    await session.execute(text(f'GRANT USAGE ON SCHEMA public TO "{db_role}"'))
    await session.execute(
        text(f'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{db_role}"')
    )
    monkeypatch.setattr(
        tracecat_config, "TRACECAT__RLS_MODE", tracecat_config.RLSMode.ENFORCE
    )
    key_service = AgentProviderKeyService(session, role=agents.role)

    await session.execute(text(f'SET ROLE "{db_role}"'))
    try:
        await set_rls_context_from_role(session, agents.role)
        mine = await key_service.resolve_bound_credentials(
            workspace_id=svc_workspace.id, preset_id=None, provider="openai"
        )
        assert mine is not None and mine.values == _values("mine")
        # The workspace context hides the other workspace's binding too.
        assert (
            await key_service.resolve_bound_credentials(
                workspace_id=other.id, preset_id=None, provider="openai"
            )
            is None
        )
    finally:
        await session.execute(text("RESET ROLE"))
