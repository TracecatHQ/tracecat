"""Tests for resolving named LLM provider keys at runtime."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.exceptions import ApplicationError

from tracecat import config as tracecat_config
from tracecat.agent.preset.activities import (
    resolve_custom_model_provider_config_activity,
)
from tracecat.agent.provider.types import (
    ProviderCredentialSource,
    ResolvedProviderCredentials,
)
from tracecat.agent.provider_key import resolution
from tracecat.agent.provider_key.resolution import (
    check_run_credentials,
    provider_credentials_role,
    resolve_provider_credentials,
)
from tracecat.agent.provider_key.service import (
    AgentProviderKeyService,
    decrypt_provider_key_values,
)
from tracecat.agent.provider_key.types import CredentialChecks
from tracecat.agent.workflow_schemas import AgentConfigPayload
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import Role
from tracecat.authz.scopes import SERVICE_PRINCIPAL_SCOPES
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    AgentModelAccess,
    AgentPreset,
    AgentProviderKey,
    AgentProviderKeyBinding,
    OrganizationSecret,
    Secret,
    Workspace,
)
from tracecat.db.rls import set_rls_context_from_role
from tracecat.exceptions import (
    AgentCatalogRowNotFoundError,
    AgentModelNotEnabledError,
    AgentProviderCredentialsNotConfiguredError,
    AgentProviderCredentialsNotFoundError,
    AgentProviderCredentialsWorkspaceRequiredError,
    AgentProviderKeyRequiredError,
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
    # A binding without a key blocks the default credentials on its target.
    for source, target in (("workspace_block", None), ("preset_block", preset)):
        if source in sources:
            session.add(
                AgentProviderKeyBinding(
                    organization_id=workspace.organization_id,
                    key_id=None,
                    provider=provider,
                    preset_id=target.id if target is not None else None,
                    workspace_id=workspace.id,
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
def role(svc_workspace: Workspace) -> Role:
    return provider_credentials_role(
        workspace_id=svc_workspace.id, organization_id=svc_workspace.organization_id
    )


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (
            {"preset_key", "workspace_key", "org_default", "workspace_secret"},
            Source.PRESET_KEY,
        ),
        ({"workspace_key", "org_default"}, Source.WORKSPACE_KEY),
        ({"org_default", "workspace_secret"}, Source.ORG_DEFAULT),
        ({"workspace_secret"}, None),
    ],
)
async def test_catalog_run_resolution_order(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, preset, sources)

    resolving = resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=preset.id,
        catalog_id=row.id,
        checks=CredentialChecks(),
    )
    if expected is None:
        await _assert_resolves(resolving, expected)
    else:
        resolved = await resolving
        assert _shape(resolved) == _resolved(expected)
        assert resolved.catalog_id == row.id


async def test_catalog_row_config_is_the_organization_default(
    session: AsyncSession, role: Role, svc_workspace: Workspace
) -> None:
    row = await _catalog_row(
        session, svc_workspace, encrypted_config=_encrypt(_values("catalog_config"))
    )
    await _given(session, svc_workspace, None, {"workspace_secret"})

    resolved = await resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=None,
        catalog_id=row.id,
        checks=CredentialChecks(),
    )

    assert _shape(resolved) == (Source.ORG_DEFAULT, _values("catalog_config"))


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
    role: Role,
    svc_workspace: Workspace,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    await _given(session, svc_workspace, preset, sources)

    await _assert_resolves(
        resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=preset.id,
            checks=CredentialChecks(),
        ),
        expected,
    )


async def test_bound_key_resolution_names_the_key(
    session: AsyncSession,
    role: Role,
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

    by_preset = await resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=preset.id,
        checks=CredentialChecks(),
    )
    by_workspace = await resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=None,
        checks=CredentialChecks(),
    )
    other_preset = await _preset(session, svc_workspace)
    await session.execute(
        sa.delete(AgentProviderKeyBinding).where(
            AgentProviderKeyBinding.key_id == workspace_key.id
        )
    )
    by_secret = await resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=other_preset.id,
        checks=CredentialChecks(),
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
    role: Role,
    svc_workspace: Workspace,
    stored: str,
) -> None:
    preset = await _preset(session, svc_workspace)
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, preset, {"workspace_key", "org_default"})
    lost_key = Fernet.generate_key().decode()
    encrypted = _encrypt({}) if stored == "empty" else _encrypt(_values("x"), lost_key)
    await _bound_key(session, svc_workspace, encrypted, preset=preset)

    with pytest.raises(
        AgentProviderCredentialsNotFoundError,
        match="openai key.*Ask an organization admin",
    ):
        await resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=preset.id,
            catalog_id=row.id,
            checks=CredentialChecks(),
        )


async def test_unrelated_value_error_while_reading_is_not_reported_as_unreadable(
    session: AsyncSession,
    svc_workspace: Workspace,
    role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, None, {"org_default"})

    async def _fails(*_args: object, **_kwargs: object) -> dict[str, str]:
        raise ValueError("synthetic unrelated failure")

    monkeypatch.setattr(resolution, "read_catalog_row_credentials", _fails)

    with pytest.raises(ValueError, match="synthetic unrelated failure"):
        await resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=None,
            catalog_id=row.id,
            checks=CredentialChecks(),
        )


async def test_resolution_without_a_workspace_fails_typed(
    session: AsyncSession, svc_workspace: Workspace
) -> None:
    await _given(session, svc_workspace, None, {"org_default"})
    role = provider_credentials_role(
        workspace_id=None, organization_id=svc_workspace.organization_id
    )

    with pytest.raises(AgentProviderCredentialsWorkspaceRequiredError):
        await resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=None,
            checks=CredentialChecks(),
        )


@pytest.mark.parametrize(
    ("case", "provider", "expected"),
    [
        ("disabled", "openai", AgentModelNotEnabledError),
        ("missing", "openai", AgentCatalogRowNotFoundError),
        # Older releases ignored the provider on the catalog path; the row's wins.
        ("enabled", "anthropic", Source.ORG_DEFAULT),
        ("enabled", None, Source.ORG_DEFAULT),
        ("custom_provider", "openai", Source.CUSTOM_PROVIDER),
    ],
)
async def test_catalog_row_must_be_enabled_and_names_the_provider(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    case: str,
    provider: str | None,
    expected: Source | type[Exception],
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
    resolving = resolve_provider_credentials(
        session,
        role=role,
        provider=provider,
        preset_id=None,
        catalog_id=uuid.uuid4() if case == "missing" else row.id,
        checks=CredentialChecks(),
    )

    if isinstance(expected, Source):
        assert (await resolving).source is expected
    else:
        with pytest.raises(expected):
            await resolving


@pytest.mark.parametrize("source", ["workspace_secret", "workspace_key", "org_default"])
async def test_bedrock_external_id_is_overwritten_only_for_the_workspace_secret(
    session: AsyncSession,
    role: Role,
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

    resolved = await resolve_provider_credentials(
        session,
        role=role,
        provider="bedrock",
        preset_id=None,
        catalog_id=row.id if source == "org_default" else None,
        checks=CredentialChecks(),
    )

    # Workspace members can edit the legacy secret, so its external ID never wins.
    assert resolved.values["TRACECAT_AWS_EXTERNAL_ID"] == (
        build_workspace_external_id(svc_workspace.id)
        if source == "workspace_secret"
        else "stored-external-id"
    )


async def test_provider_credentials_role_is_the_gateway_service_principal(
    svc_workspace: Workspace,
) -> None:
    role = provider_credentials_role(
        workspace_id=svc_workspace.id, organization_id=svc_workspace.organization_id
    )

    assert (role.type, role.user_id, role.service_id) == (
        "service",
        None,
        "tracecat-llm-gateway",
    )
    assert role.scopes == SERVICE_PRINCIPAL_SCOPES["tracecat-llm-gateway"]


@pytest.mark.parametrize(
    ("row_state", "sources", "expected"),
    [
        ("missing", {"preset_key", "workspace_secret"}, Source.PRESET_KEY),
        ("missing", {"workspace_secret"}, Source.WORKSPACE_SECRET),
        ("present", {"workspace_secret"}, Source.WORKSPACE_SECRET),
        ("present", {"workspace_secret", "workspace_block"}, None),
        # Fallback off never reaches the organization's default on a preset run.
        ("present", {"org_default", "workspace_secret", "workspace_block"}, None),
        ("disabled", {"workspace_secret", "org_default"}, None),
    ],
)
async def test_catalog_preset_missing_its_row_or_org_key_drops_the_row(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    row_state: str,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    row = await _catalog_row(session, svc_workspace, enabled=row_state != "disabled")
    catalog_id = uuid.uuid4() if row_state == "missing" else row.id
    await _given(session, svc_workspace, preset, sources)

    resolving = resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=preset.id,
        catalog_id=catalog_id,
        checks=CredentialChecks(),
        preset_run=True,
    )

    if expected is not None:
        resolved = await resolving
        assert (_shape(resolved), resolved.catalog_id) == (_resolved(expected), None)
    elif row_state == "disabled":
        with pytest.raises(AgentModelNotEnabledError):
            await resolving
    else:
        with pytest.raises(AgentProviderKeyRequiredError):
            await resolving


async def test_config_not_built_from_a_preset_keeps_its_unconfigured_row(
    session: AsyncSession, role: Role, svc_workspace: Workspace
) -> None:
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, None, {"workspace_secret"})

    with pytest.raises(AgentProviderCredentialsNotConfiguredError):
        await resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=None,
            catalog_id=row.id,
            checks=CredentialChecks(),
        )


async def test_catalog_run_with_a_workspace_block_never_uses_the_legacy_secret(
    session: AsyncSession, role: Role, svc_workspace: Workspace
) -> None:
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, None, {"workspace_secret", "workspace_block"})

    with pytest.raises(
        AgentProviderKeyRequiredError, match="Ask an organization admin"
    ):
        await resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=None,
            catalog_id=row.id,
            checks=CredentialChecks(),
        )


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        # The preset's binding is found first, so its block beats the workspace key.
        ({"preset_block", "workspace_key", "org_default"}, None),
        ({"preset_key", "workspace_block", "org_default"}, Source.PRESET_KEY),
        ({"preset_block", "org_default"}, None),
    ],
)
async def test_catalog_run_stops_at_the_first_binding_found(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    sources: set[str],
    expected: Source | None,
) -> None:
    preset = await _preset(session, svc_workspace)
    row = await _catalog_row(session, svc_workspace)
    await _given(session, svc_workspace, preset, sources)

    resolving = resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=preset.id,
        catalog_id=row.id,
        checks=CredentialChecks(),
    )

    if expected is None:
        with pytest.raises(
            AgentProviderKeyRequiredError,
            match=(
                "This agent preset blocks the workspace's and the organization's "
                "OpenAI credentials. Ask an organization admin to bind a key for "
                "OpenAI to this agent preset."
            ),
        ):
            await resolving
    else:
        assert _shape(await resolving) == _resolved(expected)


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ({"preset_block", "workspace_secret"}, Source.WORKSPACE_SECRET),
        # Blocks guard only the organization's default, so they hide no key here.
        ({"preset_block", "workspace_key", "workspace_secret"}, Source.WORKSPACE_KEY),
        ({"workspace_block", "workspace_secret"}, Source.WORKSPACE_SECRET),
    ],
)
async def test_run_without_a_catalog_row_ignores_blocks(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    sources: set[str],
    expected: Source,
) -> None:
    preset = await _preset(session, svc_workspace)
    await _given(session, svc_workspace, preset, sources)

    resolved = await resolve_provider_credentials(
        session,
        role=role,
        provider="openai",
        preset_id=preset.id,
        checks=CredentialChecks(),
    )

    assert _shape(resolved) == _resolved(expected)


@pytest.mark.parametrize(
    ("sources", "has_key", "blocks"),
    [
        (set(), False, False),
        ({"workspace_block"}, False, True),
        ({"workspace_key"}, True, False),
    ],
)
async def test_bound_key_lookup_reads_bindings_in_one_statement(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    sources: set[str],
    has_key: bool,
    blocks: bool,
) -> None:
    await _given(session, svc_workspace, None, sources)
    statements: list[str] = []

    def record(*args: object) -> None:
        # The test session's savepoints are not the lookup's.
        if not str(args[2]).startswith("SAVEPOINT"):
            statements.append(str(args[2]))

    engine = session.sync_session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        bound_keys = await AgentProviderKeyService(session, role=role).get_bound_keys(
            workspace_id=svc_workspace.id,
            preset_ids=frozenset(),
            providers=frozenset({"openai"}),
        )
        bound = bound_keys.lookup(preset_id=None, provider="openai")
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len(statements) == 1
    assert (bound.key is not None, bound.blocks_default_credentials) == (
        has_key,
        blocks,
    )


async def test_preparation_checks_read_bound_keys_once_and_load_each_source_once(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, child, bound_child = [await _preset(session, svc_workspace) for _ in range(3)]
    await _bound_key(session, svc_workspace, _encrypt(_values("workspace_key")))
    await _bound_key(
        session, svc_workspace, _encrypt(_values("preset_key")), preset=bound_child
    )
    minted: list[dict[str, str]] = []
    augment = resolution.augment_runtime_provider_credentials

    async def mint(
        provider: str, values: dict[str, str], *, workspace_id: uuid.UUID | None
    ) -> dict[str, str]:
        minted.append(values)
        return await augment(provider, values, workspace_id=workspace_id)

    monkeypatch.setattr(resolution, "augment_runtime_provider_credentials", mint)
    statements: list[str] = []

    def record(*args: object) -> None:
        if not str(args[2]).startswith("SAVEPOINT"):
            statements.append(str(args[2]))

    configs = [
        AgentConfigPayload(
            model_name="gpt-5", model_provider="openai", retries=3, preset_id=p.id
        )
        for p in (root, child, bound_child)
    ]
    checks = CredentialChecks.covering(configs)
    engine = session.sync_session.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        resolved = [
            (
                await check_run_credentials(
                    session, role=role, config=config, preset_run=True, checks=checks
                )
            )[1]
            for config in configs
        ]
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert [_shape(r) for r in resolved] == [
        _resolved(Source.WORKSPACE_KEY),
        _resolved(Source.WORKSPACE_KEY),
        _resolved(Source.PRESET_KEY),
    ]
    assert len(statements) == 1
    assert minted == [_values("workspace_key"), _values("preset_key")]


@pytest.mark.parametrize("preset_kind", ["other_workspace", "deleted"])
async def test_foreign_or_deleted_token_preset_falls_back_to_the_workspace_key(
    session: AsyncSession,
    role: Role,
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
        await resolve_provider_credentials(
            session,
            role=role,
            provider="openai",
            preset_id=preset_id,
            checks=CredentialChecks(),
        )
    ) == _resolved(Source.WORKSPACE_KEY)


async def test_workspace_role_resolves_only_its_bound_key_under_enforced_rls(
    session: AsyncSession,
    role: Role,
    svc_workspace: Workspace,
    enforced_db_role: str,
) -> None:
    other = Workspace(name="other", organization_id=svc_workspace.organization_id)
    session.add(other)
    await session.flush()
    await _bound_key(session, svc_workspace, _encrypt(_values("mine")))
    await _bound_key(session, other, _encrypt(_values("theirs")))
    key_service = AgentProviderKeyService(session, role=role)

    await session.execute(text(f'SET ROLE "{enforced_db_role}"'))
    try:
        await set_rls_context_from_role(session, role)
        mine = (
            await key_service.get_bound_keys(
                workspace_id=svc_workspace.id,
                preset_ids=frozenset(),
                providers=frozenset({"openai"}),
            )
        ).lookup(preset_id=None, provider="openai")
        assert mine.key is not None
        assert decrypt_provider_key_values(mine.key) == _values("mine")
        # The workspace context hides the other workspace's binding too.
        theirs = (
            await key_service.get_bound_keys(
                workspace_id=other.id,
                preset_ids=frozenset(),
                providers=frozenset({"openai"}),
            )
        ).lookup(preset_id=None, provider="openai")
        assert theirs.key is None
    finally:
        await session.execute(text("RESET ROLE"))


@pytest.mark.parametrize("names_preset", [True, False], ids=["preset", "no-preset"])
async def test_gateway_subagent_check_uses_its_preset_key_when_defaults_are_blocked(
    session: AsyncSession,
    svc_workspace: Workspace,
    role: Role,
    monkeypatch: pytest.MonkeyPatch,
    names_preset: bool,
) -> None:
    """A subagent whose only key is bound to its preset passes the gateway check."""
    preset = await _preset(session, svc_workspace)
    await _given(
        session,
        svc_workspace,
        preset,
        {"preset_key", "workspace_block"},
        provider="ollama",
        values={"OLLAMA_BASE_URL": "http://ollama.example.invalid:11434"},
    )

    @asynccontextmanager
    async def _with_session(_role: Role) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(session=session)

    monkeypatch.setattr(
        "tracecat.agent.preset.activities.AgentManagementService.with_session",
        _with_session,
    )
    checking = resolve_custom_model_provider_config_activity(
        role, None, False, "ollama", preset.id if names_preset else None
    )

    if names_preset:
        assert (await checking).base_url == "http://ollama.example.invalid:11434"
    else:
        with pytest.raises(ApplicationError):
            await checking
