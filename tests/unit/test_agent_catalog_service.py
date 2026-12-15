"""Tests for AgentCatalogService."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.bedrock import (
    BedrockDiscoveredModel,
    BedrockSubscription,
    BedrockSubscriptionStatus,
)
from tracecat.agent.catalog import model_lookup
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.match_service import AgentCatalogMatchService
from tracecat.agent.catalog.schemas import (
    BedrockCatalogUpdate,
)
from tracecat.agent.catalog.service import AgentCatalogService
from tracecat.agent.catalog.types import (
    CatalogModelFacts,
    ModelKey,
    ModelLifecycle,
    ModelReplacement,
    ModelSelection,
)
from tracecat.agent.common.types import SandboxAgentConfig
from tracecat.auth.types import Role
from tracecat.contexts import ctx_role
from tracecat.db.models import (
    AgentCatalog,
    AgentCustomProvider,
    AgentModelAccess,
    Organization,
    OrganizationSetting,
)
from tracecat.exceptions import (
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.pagination import CursorPaginationParams

pytestmark = pytest.mark.usefixtures("db")


def _enable(
    *,
    org_id: uuid.UUID,
    catalog_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
) -> AgentModelAccess:
    """Build an AgentModelAccess row (org-level when workspace_id is None)."""
    return AgentModelAccess(
        organization_id=org_id,
        workspace_id=workspace_id,
        catalog_id=catalog_id,
    )


def _user_role(organization_id: uuid.UUID) -> Role:
    return Role(
        type="user",
        organization_id=organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"*"}),
    )


@contextmanager
def _acting_as(organization_id: uuid.UUID) -> Iterator[None]:
    token = ctx_role.set(_user_role(organization_id))
    try:
        yield
    finally:
        ctx_role.reset(token)


def _catalog(
    org_id: uuid.UUID | None,
    model_provider: str = "anthropic",
    model_name: str = "claude-opus-4-8",
    *,
    custom_provider_id: uuid.UUID | None = None,
    metadata: dict[str, object] | None = None,
) -> AgentCatalog:
    return AgentCatalog(
        organization_id=org_id,
        custom_provider_id=custom_provider_id,
        model_provider=model_provider,
        model_name=model_name,
        model_metadata=metadata or {},
    )


async def _other_org(session: AsyncSession) -> Organization:
    other_org_id = uuid.uuid4()
    other_org = Organization(
        id=other_org_id,
        name="Other Org",
        slug=f"other-org-{other_org_id.hex[:8]}",
        is_active=True,
    )
    session.add(other_org)
    await session.flush()
    return other_org


async def _custom_provider(
    session: AsyncSession,
    org_id: uuid.UUID,
    display_name: str = "Provider",
    base_url: str = "https://api.example.com",
) -> AgentCustomProvider:
    provider = AgentCustomProvider(
        organization_id=org_id,
        display_name=display_name,
        base_url=base_url,
    )
    session.add(provider)
    await session.flush()
    return provider


async def _provider_model_names(
    session: AsyncSession, custom_provider_id: uuid.UUID
) -> set[str]:
    result = await session.execute(
        select(AgentCatalog.model_name).where(
            AgentCatalog.custom_provider_id == custom_provider_id
        )
    )
    return set(result.scalars().all())


@pytest.mark.anyio
async def test_get_catalog_entry_returns_platform_row_and_404_when_missing(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """Platform rows (org_id NULL) are visible via org lookup; unknown IDs raise."""
    service = AgentCatalogService(session=session)
    with pytest.raises(TracecatNotFoundError):
        await service.get_catalog_entry(
            org_id=svc_organization.id, catalog_id=uuid.uuid4()
        )

    platform_row = _catalog(None, "openai", "gpt-4o")
    session.add(platform_row)
    await session.commit()
    fetched = await service.get_catalog_entry(
        org_id=svc_organization.id, catalog_id=platform_row.id
    )
    assert fetched.id == platform_row.id
    assert fetched.organization_id is None


@pytest.mark.anyio
async def test_list_catalog_filters_by_provider(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    for provider in ("openai", "anthropic", "openai"):
        session.add(
            AgentCatalog(
                organization_id=svc_organization.id,
                custom_provider_id=None,
                model_provider=provider,
                model_name=f"{provider}-model-{uuid.uuid4()}",
                model_metadata={},
            )
        )
    await session.commit()

    items, next_cursor = await service.list_catalog(
        org_id=svc_organization.id,
        provider_filter="openai",
        cursor_params=CursorPaginationParams(limit=10),
    )

    assert next_cursor is None
    assert len(items) == 2
    assert all(item.model_provider == "openai" for item in items)


@pytest.mark.anyio
async def test_list_platform_catalog_excludes_org_rows(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    session.add_all(
        [
            _catalog(None, "openai", "platform-model"),
            _catalog(svc_organization.id, "openai", "org-model"),
        ]
    )
    await session.commit()

    items, next_cursor = await service.list_platform_catalog(
        cursor_params=CursorPaginationParams(limit=10),
    )

    assert next_cursor is None
    assert {item.model_name for item in items} == {"platform-model"}


@pytest.mark.anyio
async def test_upsert_catalog_entry_platform_refresh_and_custom_provider(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    first = await service.upsert_catalog_entry(
        org_id=None,
        custom_provider_id=None,
        model_provider="openai",
        model_name="gpt-4o",
        metadata={"max_input_tokens": 128_000},
    )
    assert (
        first.id is not None
        and first.organization_id is None
        and first.custom_provider_id is None
        and first.model_name == "gpt-4o"
    )
    second = await service.upsert_catalog_entry(
        org_id=None,
        custom_provider_id=None,
        model_provider="openai",
        model_name="gpt-4o",
        metadata={"max_input_tokens": 200_000, "mode": "chat"},
    )
    assert first.id == second.id
    assert second.model_metadata == {"max_input_tokens": 200_000, "mode": "chat"}

    provider = await _custom_provider(session, svc_organization.id, "Custom Provider")
    custom = await service.upsert_catalog_entry(
        org_id=svc_organization.id,
        custom_provider_id=provider.id,
        model_provider="custom-model-provider",
        model_name="custom-model",
    )
    assert custom.id is not None
    assert custom.custom_provider_id == provider.id
    assert custom.organization_id == svc_organization.id


@pytest.mark.anyio
async def test_upsert_discovered_models_lifecycle(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    provider = await _custom_provider(session, svc_organization.id)

    assert (
        await service.upsert_discovered_models(
            org_id=svc_organization.id,
            custom_provider_id=provider.id,
            model_provider="custom-model-provider",
            models=[
                {"id": "model-a", "context_window": 8192},
                {"id": "model-b", "context_window": 16384},
                {"id": "model-c"},
            ],
        )
        == 3
    )
    assert await _provider_model_names(session, provider.id) == {
        "model-a",
        "model-b",
        "model-c",
    }

    assert (
        await service.upsert_discovered_models(
            org_id=svc_organization.id,
            custom_provider_id=provider.id,
            model_provider="custom-model-provider",
            models=[{"id": "model-b"}, {"id": "model-d"}],
        )
        == 2
    )
    assert await _provider_model_names(session, provider.id) == {"model-b", "model-d"}

    assert (
        await service.upsert_discovered_models(
            org_id=svc_organization.id,
            custom_provider_id=provider.id,
            model_provider="custom-model-provider",
            models=[],
        )
        == 0
    )
    assert await _provider_model_names(session, provider.id) == set()


@pytest.mark.anyio
async def test_get_catalog_entry_rejects_other_org(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """Rows owned by a different org surface as not found."""
    other_org = await _other_org(session)
    other_row = _catalog(other_org.id, "bedrock", "claude-cross-org")
    session.add(other_row)
    await session.commit()

    service = AgentCatalogService(session=session)
    with pytest.raises(TracecatNotFoundError):
        await service.get_catalog_entry(
            org_id=svc_organization.id,
            catalog_id=other_row.id,
        )


@pytest.mark.anyio
async def test_query_selected_model_facts_resolves_the_selected_row(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    other_org = await _other_org(session)
    provider = await _custom_provider(session, svc_organization.id)
    platform_row = _catalog(
        None,
        "openai",
        "synthetic-platform-model",
        metadata={"max_input_tokens": 400_000},
    )
    org_row = _catalog(
        svc_organization.id,
        "openai",
        "synthetic-platform-model",
        custom_provider_id=provider.id,
        metadata={"max_input_tokens": 32_768},
    )
    other_row = _catalog(other_org.id, "bedrock", "synthetic-other-model")
    session.add_all([platform_row, org_row, other_row])
    await session.commit()

    async def window(
        catalog_id: uuid.UUID | None, model_name: str = "synthetic-platform-model"
    ) -> int | None:
        [facts] = await model_lookup.query_selected_model_facts(
            session,
            org_id=svc_organization.id,
            selections=[ModelSelection(catalog_id, "openai", model_name)],
        )
        return facts.max_input_tokens

    assert await window(org_row.id) == 32_768
    assert await window(platform_row.id) == 400_000
    # Without a catalog ID only the platform row matches, never an org's row.
    assert await window(None) == 400_000
    assert await window(None, "synthetic-unknown-model") is None
    assert await window(other_row.id) is None


@pytest.mark.anyio
async def test_load_selected_model_facts_keeps_selection_order(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def use_test_session(**_: object) -> AsyncIterator[AsyncSession]:
        yield session

    monkeypatch.setattr(
        model_lookup, "get_async_session_tenant_context_manager", use_test_session
    )
    small = _catalog(
        None, "openai", "synthetic-small-model", metadata={"max_input_tokens": 8_000}
    )
    large = _catalog(
        None,
        "openai",
        "synthetic-large-model",
        metadata={
            "max_input_tokens": 400_000,
            "max_output_tokens": 64_000,
            "supports_reasoning": True,
        },
    )
    session.add_all([small, large])
    await session.commit()

    lookups: list[int] = []
    lookup = model_lookup.query_selected_model_facts

    async def counted_lookup(
        session: AsyncSession, **kwargs: Any
    ) -> list[CatalogModelFacts]:
        lookups.append(len(kwargs["selections"]))
        return await lookup(session, **kwargs)

    monkeypatch.setattr(model_lookup, "query_selected_model_facts", counted_lookup)
    large_selection = SandboxAgentConfig(
        model_name="synthetic-large-model",
        model_provider="openai",
        catalog_id=large.id,
    )

    facts = await model_lookup.load_selected_model_facts(
        svc_organization.id,
        [
            large_selection,
            SandboxAgentConfig(model_name="synthetic-unknown", model_provider="openai"),
            SandboxAgentConfig(
                model_name="synthetic-small-model", model_provider="openai"
            ),
            large_selection,
        ],
    )

    assert facts == [
        CatalogModelFacts(
            max_input_tokens=400_000, max_output_tokens=64_000, supports_reasoning=True
        ),
        CatalogModelFacts(),
        CatalogModelFacts(max_input_tokens=8_000),
        CatalogModelFacts(
            max_input_tokens=400_000, max_output_tokens=64_000, supports_reasoning=True
        ),
    ]
    # Every agent's model comes from one lookup.
    assert lookups == [4]


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param(
            {
                "max_input_tokens": 200_000,
                "max_output_tokens": 64_000,
                "supports_reasoning": True,
                "supports_vision": False,
                "reasoning_levels": ["off", "high"],
            },
            CatalogModelFacts(
                max_input_tokens=200_000,
                max_output_tokens=64_000,
                supports_reasoning=True,
                supports_vision=False,
                reasoning_levels=(ReasoningLevel.OFF, ReasoningLevel.HIGH),
            ),
            id="all",
        ),
        pytest.param(
            {"max_input_tokens": 128_000},
            CatalogModelFacts(max_input_tokens=128_000),
            id="window-only",
        ),
        pytest.param(
            {
                "max_input_tokens": "128000",
                "max_output_tokens": True,
                "supports_reasoning": "yes",
                "reasoning_levels": ["bogus"],
            },
            CatalogModelFacts(),
            id="wrong-types",
        ),
        pytest.param(
            {"max_input_tokens": 0, "max_output_tokens": -1},
            CatalogModelFacts(),
            id="non-positive",
        ),
        pytest.param(None, CatalogModelFacts(), id="no-row"),
    ],
)
def test_catalog_model_facts_from_metadata(
    metadata: dict[str, object] | None, expected: CatalogModelFacts
) -> None:
    assert CatalogModelFacts.from_metadata(metadata) == expected


@pytest.mark.anyio
async def test_org_catalog_entry_crud_lifecycle(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    service = AgentCatalogService(session=session)
    with _acting_as(org_id):
        row = await service.create_catalog_entry(
            org_id=org_id,
            model_provider="azure_openai",
            model_name="gpt-4o-deploy",
            metadata={
                "deployment_name": "gpt-4o",
                "display_name": "Customer GPT-4o",
            },
        )
        assert row.organization_id == org_id and row.custom_provider_id is None
        assert row.model_metadata is not None
        assert row.model_metadata["base_model"] == "openai/gpt-4o"
        assert row.model_metadata["max_input_tokens"] > 0

        # Duplicate creation rejected
        with pytest.raises(TracecatValidationError):
            await service.create_catalog_entry(
                org_id=org_id,
                model_provider="azure_openai",
                model_name="gpt-4o-deploy",
                metadata={"deployment_name": "gpt-4o"},
            )
        await session.refresh(row)

        # Partial update preserves user metadata while clearing stale derived facts on retarget
        updated = await service.update_catalog_entry(
            row,
            org_id=org_id,
            expected_provider="azure_openai",
            metadata={"deployment_name": "gpt-4o-updated"},
        )
        assert updated.model_metadata == {
            "deployment_name": "gpt-4o-updated",
            "display_name": "Customer GPT-4o",
        }

        # Provider mismatch rejected
        with pytest.raises(TracecatValidationError):
            await service.update_catalog_entry(
                updated,
                org_id=org_id,
                expected_provider="bedrock",
                metadata={"model_id": "nope"},
            )

        # Delete removes row
        row_id = updated.id
        await service.delete_catalog_entry(updated, org_id=org_id)

    assert (
        await session.execute(select(AgentCatalog).where(AgentCatalog.id == row_id))
    ).scalar_one_or_none() is None


@pytest.mark.anyio
async def test_update_and_delete_catalog_entry_reject_platform_row(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    platform_row = _catalog(None, "openai", "gpt-platform")
    session.add(platform_row)
    await session.commit()

    with _acting_as(svc_organization.id):
        with pytest.raises(TracecatNotFoundError):
            await service.update_catalog_entry(
                platform_row,
                org_id=svc_organization.id,
                expected_provider="openai",
                metadata={},
            )
        with pytest.raises(TracecatNotFoundError):
            await service.delete_catalog_entry(
                platform_row,
                org_id=svc_organization.id,
            )


# --- BedrockCatalogUpdate validator ---


def test_bedrock_update_validator() -> None:
    update = BedrockCatalogUpdate(model_provider="bedrock", use_converse=True)
    assert update.use_converse is True
    assert update.inference_profile_id is None and update.model_id is None

    with pytest.raises(ValueError, match="at most one"):
        BedrockCatalogUpdate(
            model_provider="bedrock",
            inference_profile_id="us.anthropic.claude-3-haiku",
            model_id="anthropic.claude-3-haiku-20240307-v1:0",
        )
    with pytest.raises(ValueError, match="At least one"):
        BedrockCatalogUpdate(
            model_provider="bedrock", inference_profile_id=None, model_id=None
        )


@pytest.mark.anyio
async def test_resolve_catalog_id_by_model_precedence_and_enabled_filtering(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace,
) -> None:
    """Enabled org row beats platform; disabled org row falls back to enabled platform."""
    service = AgentCatalogService(session=session)
    platform_a = _catalog(None, "anthropic", "claude-opus-4-8")
    org_a = _catalog(svc_organization.id, "anthropic", "claude-opus-4-8")
    platform_b = _catalog(None, "openai", "gpt-4.1")
    disabled_org = _catalog(svc_organization.id, "openai", "gpt-4.1")
    disabled_only = _catalog(svc_organization.id, "mistral", "mistral-large")
    session.add_all([platform_a, org_a, platform_b, disabled_org, disabled_only])
    await session.flush()
    session.add_all(
        [
            _enable(org_id=svc_organization.id, catalog_id=platform_a.id),
            _enable(org_id=svc_organization.id, catalog_id=org_a.id),
            _enable(org_id=svc_organization.id, catalog_id=platform_b.id),
        ]
    )
    await session.commit()

    # Both enabled -> org row wins over platform row.
    assert (
        await service.resolve_catalog_id_by_model(
            org_id=svc_organization.id,
            model_provider="anthropic",
            model_name="claude-opus-4-8",
        )
        == org_a.id
    )
    # Disabled org row + enabled platform row -> picks enabled platform row.
    assert (
        await service.resolve_catalog_id_by_model(
            org_id=svc_organization.id,
            model_provider="openai",
            model_name="gpt-4.1",
            workspace_id=svc_workspace.id,
        )
        == platform_b.id
    )
    # Disabled-only row -> None.
    assert (
        await service.resolve_catalog_id_by_model(
            org_id=svc_organization.id,
            model_provider="mistral",
            model_name="mistral-large",
        )
        is None
    )


@pytest.mark.anyio
async def test_resolve_catalog_id_by_model_workspace_subset_narrows_org(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace,
) -> None:
    """A workspace subset narrows the org-level enabled set."""
    service = AgentCatalogService(session=session)
    row_a = _catalog(svc_organization.id)
    row_b = _catalog(svc_organization.id, "openai", "gpt-4.1")
    session.add_all([row_a, row_b])
    await session.flush()
    # Org level enables both; the workspace subset keeps only B.
    session.add(_enable(org_id=svc_organization.id, catalog_id=row_a.id))
    session.add(_enable(org_id=svc_organization.id, catalog_id=row_b.id))
    session.add(
        _enable(
            org_id=svc_organization.id,
            catalog_id=row_b.id,
            workspace_id=svc_workspace.id,
        )
    )
    await session.commit()

    # A is org-enabled but the workspace override hides it.
    assert (
        await service.resolve_catalog_id_by_model(
            org_id=svc_organization.id,
            model_provider="anthropic",
            model_name="claude-opus-4-8",
            workspace_id=svc_workspace.id,
        )
        is None
    )
    # B is enabled via the override.
    assert (
        await service.resolve_catalog_id_by_model(
            org_id=svc_organization.id,
            model_provider="openai",
            model_name="gpt-4.1",
            workspace_id=svc_workspace.id,
        )
        == row_b.id
    )


@pytest.mark.anyio
async def test_resolve_catalog_id_by_model_multiple_rows_best_effort(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """Same (provider, name) on multiple custom providers: best-effort pick.

    The information needed to pick the exact row (custom_provider_id) is
    environment-specific and unrecoverable, so we deterministically pick one
    matching row rather than skip the remap.
    """
    service = AgentCatalogService(session=session)
    rows = []
    for name in ("Provider A", "Provider B"):
        p = await _custom_provider(session, svc_organization.id, name)
        row = _catalog(
            svc_organization.id,
            "custom-model-provider",
            "shared-model",
            custom_provider_id=p.id,
        )
        session.add(row)
        rows.append(row)
    await session.flush()
    for row in rows:
        session.add(_enable(org_id=svc_organization.id, catalog_id=row.id))
    await session.commit()
    candidate_ids = {row.id for row in rows}

    resolved = await service.resolve_catalog_id_by_model(
        org_id=svc_organization.id,
        model_provider="custom-model-provider",
        model_name="shared-model",
    )

    # Picks one of the matching org rows (deterministically), never None.
    assert resolved in candidate_ids
    # Stable across calls.
    again = await service.resolve_catalog_id_by_model(
        org_id=svc_organization.id,
        model_provider="custom-model-provider",
        model_name="shared-model",
    )
    assert again == resolved


@pytest.mark.anyio
async def test_catalog_candidates_by_models_preserves_duplicate_custom_providers(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """Interactive correlation receives every enabled provider with safe labels."""
    service = AgentCatalogService(session=session)
    model_key = ModelKey("custom-model-provider", "shared-model-for-choice")
    enabled_rows: list[AgentCatalog] = []
    for display_name, base_url in (
        (
            "Provider East",
            "https://user:secret@east.models.example.com/v1",
        ),
        ("Provider West", "https://west.models.example.com/v1"),
    ):
        provider = await _custom_provider(
            session, svc_organization.id, display_name, base_url
        )
        row = _catalog(
            svc_organization.id,
            model_key.model_provider,
            model_key.model_name,
            custom_provider_id=provider.id,
            metadata={"display_name": "Shared model"},
        )
        session.add(row)
        enabled_rows.append(row)

    disabled_provider = await _custom_provider(
        session,
        svc_organization.id,
        "Disabled provider",
        "https://disabled.models.example.com",
    )
    session.add(
        _catalog(
            svc_organization.id,
            model_key.model_provider,
            model_key.model_name,
            custom_provider_id=disabled_provider.id,
        )
    )
    await session.flush()
    session.add_all(
        [_enable(org_id=svc_organization.id, catalog_id=row.id) for row in enabled_rows]
    )
    await session.commit()

    candidates = await service.catalog_candidates_by_models(
        org_id=svc_organization.id,
        models={model_key},
    )

    by_provider = {
        candidate.provider_name: candidate for candidate in candidates[model_key]
    }
    assert set(by_provider) == {"Provider East", "Provider West"}
    assert by_provider["Provider East"].endpoint_hostname == "east.models.example.com"
    assert by_provider["Provider West"].endpoint_hostname == "west.models.example.com"
    assert by_provider["Provider East"].model_display_name == "Shared model"
    assert all(
        candidate.origin == "custom_provider" for candidate in by_provider.values()
    )


@pytest.mark.anyio
async def test_is_catalog_id_enabled_false_for_foreign_org_row(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """A row owned by another org is not visible, even if enabled there."""
    service = AgentCatalogService(session=session)
    other_org = await _other_org(session)
    row = _catalog(other_org.id)
    session.add(row)
    await session.flush()
    session.add(_enable(org_id=other_org.id, catalog_id=row.id))
    await session.commit()

    assert (
        await service.is_catalog_id_enabled(
            org_id=svc_organization.id,
            catalog_id=row.id,
        )
        is False
    )


@pytest.mark.anyio
async def test_enabled_catalog_models_returns_visible_enabled_subset(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    other_org = await _other_org(session)
    enabled_org_row = _catalog(
        svc_organization.id, "batch-provider", "enabled-org-model"
    )
    enabled_platform_row = _catalog(None, "batch-provider", "enabled-platform-model")
    disabled_row = _catalog(svc_organization.id, "batch-provider", "disabled-model")
    other_org_row = _catalog(other_org.id, "batch-provider", "other-org-model")
    session.add_all(
        [
            enabled_org_row,
            enabled_platform_row,
            disabled_row,
            other_org_row,
        ]
    )
    await session.flush()
    session.add_all(
        [
            _enable(org_id=svc_organization.id, catalog_id=enabled_org_row.id),
            _enable(org_id=svc_organization.id, catalog_id=enabled_platform_row.id),
            # Access alone must not expose another organization's catalog row.
            _enable(org_id=svc_organization.id, catalog_id=other_org_row.id),
        ]
    )
    await session.commit()
    unknown_id = uuid.uuid4()
    catalog_ids = {
        enabled_org_row.id,
        enabled_platform_row.id,
        disabled_row.id,
        other_org_row.id,
        unknown_id,
    }

    enabled_models = await service.enabled_catalog_models(
        org_id=svc_organization.id,
        catalog_ids=catalog_ids,
    )

    assert enabled_models == {
        enabled_org_row.id: ModelKey("batch-provider", "enabled-org-model"),
        enabled_platform_row.id: ModelKey("batch-provider", "enabled-platform-model"),
    }
    for catalog_id in catalog_ids:
        assert (catalog_id in enabled_models) is await service.is_catalog_id_enabled(
            org_id=svc_organization.id,
            catalog_id=catalog_id,
        )


def _bedrock_subscription(status: BedrockSubscriptionStatus) -> BedrockSubscription:
    return {"status": status, "checked_at": "2026-01-01T00:00:00+00:00"}


async def _bedrock_rows(
    session: AsyncSession, org_id: uuid.UUID
) -> dict[str, AgentCatalog]:
    result = await session.execute(
        select(AgentCatalog).where(
            AgentCatalog.organization_id == org_id,
            AgentCatalog.model_provider == "bedrock",
        )
    )
    return {row.model_name: row for row in result.scalars().all()}


@pytest.mark.anyio
async def test_sync_bedrock_models_merges_discovered_and_manual_rows(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    session.add_all(
        [
            AgentCatalog(
                organization_id=org_id,
                model_provider="bedrock",
                model_name="manual-profile",
                model_metadata={"inference_profile_id": "us.vendor.a-v1"},
            ),
            AgentCatalog(
                organization_id=org_id,
                model_provider="bedrock",
                model_name="manual-unlisted",
                model_metadata={"model_id": "vendor.private-v1"},
            ),
            AgentCatalog(
                organization_id=org_id,
                model_provider="bedrock",
                model_name="vendor.removed-v1",
                model_metadata={
                    "discovery_source": "bedrock",
                    "model_id": "vendor.removed-v1",
                },
            ),
        ]
    )
    await session.commit()
    service = AgentCatalogService(session=session)

    count = await service.sync_bedrock_models(
        org_id=org_id,
        models=[
            BedrockDiscoveredModel(
                model_name="us.vendor.a-v1",
                display_name="Profile A",
                foundation_model_id="vendor.a-v1",
                inference_profile_id="us.vendor.a-v1",
            ),
            BedrockDiscoveredModel(
                model_name="vendor.b-v1",
                display_name="Model B",
                foundation_model_id="vendor.b-v1",
                model_id="vendor.b-v1",
            ),
        ],
        subscriptions={
            "vendor.a-v1": _bedrock_subscription("subscribed"),
            "vendor.b-v1": _bedrock_subscription("not_subscribed"),
            "vendor.private-v1": _bedrock_subscription("pending"),
        },
    )

    rows = await _bedrock_rows(session, org_id)
    assert count == 2
    assert set(rows) == {
        "manual-profile",
        "manual-unlisted",
        "us.vendor.a-v1",
        "vendor.b-v1",
    }
    manual_profile = rows["manual-profile"].model_metadata or {}
    assert manual_profile["foundation_model_id"] == "vendor.a-v1"
    assert manual_profile["bedrock_subscription"]["status"] == "subscribed"
    assert "discovery_source" not in manual_profile
    manual_unlisted = rows["manual-unlisted"].model_metadata or {}
    assert manual_unlisted["bedrock_subscription"]["status"] == "pending"
    discovered = rows["vendor.b-v1"].model_metadata or {}
    assert discovered["discovery_source"] == "bedrock"
    assert discovered["model_id"] == "vendor.b-v1"
    assert discovered["display_name"] == "Model B"
    assert discovered["bedrock_subscription"]["status"] == "not_subscribed"


@pytest.mark.anyio
async def test_set_bedrock_subscription_updates_rows_for_foundation_model(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    target = AgentCatalog(
        organization_id=org_id,
        model_provider="bedrock",
        model_name="profile",
        model_metadata={"inference_profile_id": "us.vendor.a-v1"},
    )
    sibling = AgentCatalog(
        organization_id=org_id,
        model_provider="bedrock",
        model_name="vendor.a-v1",
        model_metadata={"model_id": "vendor.a-v1"},
    )
    other = AgentCatalog(
        organization_id=org_id,
        model_provider="bedrock",
        model_name="vendor.b-v1",
        model_metadata={"model_id": "vendor.b-v1"},
    )
    session.add_all([target, sibling, other])
    await session.commit()

    await AgentCatalogService(session=session).set_bedrock_subscription(
        org_id=org_id,
        catalog_id=target.id,
        foundation_model_id="vendor.a-v1",
        subscription=_bedrock_subscription("pending"),
    )

    rows = await _bedrock_rows(session, org_id)
    target_metadata = rows["profile"].model_metadata or {}
    assert target_metadata["foundation_model_id"] == "vendor.a-v1"
    assert target_metadata["bedrock_subscription"]["status"] == "pending"
    sibling_metadata = rows["vendor.a-v1"].model_metadata or {}
    assert sibling_metadata["bedrock_subscription"]["status"] == "pending"
    assert "bedrock_subscription" not in (rows["vendor.b-v1"].model_metadata or {})


@pytest.mark.anyio
async def test_update_bedrock_catalog_entry_clears_stale_subscription_on_retarget(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    row = AgentCatalog(
        organization_id=org_id,
        model_provider="bedrock",
        model_name="manual",
        model_metadata={
            "model_id": "vendor.a-v1",
            "foundation_model_id": "vendor.a-v1",
            "bedrock_subscription": _bedrock_subscription("subscribed"),
        },
    )
    session.add(row)
    await session.commit()
    with _acting_as(org_id):
        updated = await AgentCatalogService(session=session).update_catalog_entry(
            row,
            org_id=org_id,
            expected_provider="bedrock",
            metadata={"model_id": "vendor.b-v1"},
        )

    assert updated.model_metadata == {"model_id": "vendor.b-v1"}


def _retired(replacement: str | None) -> dict[str, object]:
    lifecycle: dict[str, object] = {"retires_on": "2000-01-01"}
    if replacement is not None:
        lifecycle["replacement"] = replacement
    return {"lifecycle": lifecycle}


def _auto_migrate(
    organization_id: uuid.UUID, *, enabled: bool = True
) -> OrganizationSetting:
    return OrganizationSetting(
        organization_id=organization_id,
        key="agent_auto_migrate_retired_models",
        value=orjson.dumps(enabled),
        value_type="json",
        is_encrypted=False,
    )


@pytest.mark.anyio
async def test_resolve_model_replacement_moves_retired_model_and_trusts_row_identity(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    retired = _catalog(
        None, "openai", "gpt-5.1-codex-max", metadata=_retired("gpt-5.6-sol")
    )
    replacement = _catalog(None, "openai", "gpt-5.6-sol")
    session.add_all([retired, replacement])
    await session.flush()
    session.add(_enable(org_id=svc_organization.id, catalog_id=replacement.id))
    session.add(_auto_migrate(svc_organization.id))
    await session.commit()
    service = AgentCatalogService(session=session)
    role = _user_role(svc_organization.id)

    expected = ModelReplacement(
        model_provider="openai", model_name="gpt-5.6-sol", catalog_id=replacement.id
    )
    assert (
        await service.resolve_model_replacement(
            role=role,
            model_provider="openai",
            model_name="gpt-5.1-codex-max",
            catalog_id=retired.id,
        )
        == expected
    )
    # Caller fields disagree with the row the catalog_id names.
    assert (
        await service.resolve_model_replacement(
            role=role,
            model_provider="anthropic",
            model_name="stale-name",
            catalog_id=retired.id,
        )
        == expected
    )
    # Configs without a catalog row keep resolving credentials by provider.
    assert await service.resolve_model_replacement(
        role=role,
        model_provider="openai",
        model_name="gpt-5.1-codex-max",
        catalog_id=None,
    ) == ModelReplacement(
        model_provider="openai", model_name="gpt-5.6-sol", catalog_id=None
    )


@pytest.mark.anyio
async def test_resolve_model_replacement_leaves_non_retired_and_org_rows(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    deprecated = _catalog(
        None,
        "anthropic",
        "claude-sonnet-4-6",
        metadata={
            "lifecycle": {
                "retires_on": "2999-01-01",
                "replacement": "claude-sonnet-5-5",
            }
        },
    )
    org_row = _catalog(
        svc_organization.id,
        "openai",
        "gpt-5.1-codex-max",
        metadata=_retired(None),
    )
    session.add_all(
        [deprecated, _catalog(None, "anthropic", "claude-sonnet-5-5"), org_row]
    )
    await session.commit()
    service = AgentCatalogService(session=session)
    service.logger = MagicMock()
    role = _user_role(svc_organization.id)

    for model_name in ("claude-sonnet-4-6", "claude-sonnet-5-5", "not-in-catalog"):
        assert (
            await service.resolve_model_replacement(
                role=role,
                model_provider="anthropic",
                model_name=model_name,
                catalog_id=None,
            )
            is None
        )
    assert service.logger.warning.call_args.args[0] == (
        "Model claude-sonnet-4-6 is deprecated and retires on 2999-01-01"
    )
    for catalog_id in (org_row.id, None):
        assert (
            await service.resolve_model_replacement(
                role=role,
                model_provider="openai",
                model_name="gpt-5.1-codex-max",
                catalog_id=catalog_id,
            )
            is None
        )


@pytest.mark.anyio
@pytest.mark.parametrize("replacement", [None, "gpt-5.6-sol"])
async def test_resolve_model_replacement_keeps_retired_model_without_usable_replacement(
    session: AsyncSession,
    svc_organization: Organization,
    replacement: str | None,
) -> None:
    retired = _catalog(
        None, "openai", "gpt-5.1-codex-max", metadata=_retired(replacement)
    )
    # The replacement exists but is not enabled for the organization.
    session.add_all(
        [
            retired,
            _catalog(None, "openai", "gpt-5.6-sol"),
            _auto_migrate(svc_organization.id),
        ]
    )
    await session.commit()

    # Fails open: the run keeps the pinned model and the provider decides.
    assert (
        await AgentCatalogService(session=session).resolve_model_replacement(
            role=_user_role(svc_organization.id),
            model_provider="openai",
            model_name="gpt-5.1-codex-max",
            catalog_id=retired.id,
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize("stored", [None, False])
async def test_resolve_model_replacement_requires_org_opt_in(
    session: AsyncSession,
    svc_organization: Organization,
    stored: bool | None,
) -> None:
    retired = _catalog(
        None, "openai", "gpt-5.1-codex-max", metadata=_retired("gpt-5.6-sol")
    )
    replacement = _catalog(None, "openai", "gpt-5.6-sol")
    session.add_all([retired, replacement])
    if stored is not None:
        session.add(_auto_migrate(svc_organization.id, enabled=stored))
    await session.flush()
    session.add(_enable(org_id=svc_organization.id, catalog_id=replacement.id))
    await session.commit()

    assert (
        await AgentCatalogService(session=session).resolve_model_replacement(
            role=_user_role(svc_organization.id),
            model_provider="openai",
            model_name="gpt-5.1-codex-max",
            catalog_id=retired.id,
        )
        is None
    )


@pytest.mark.anyio
async def test_resolve_model_replacement_uses_bundled_retired_list(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bundled retirement map resolves stale/missing rows and overrides kept rows."""
    retired_key = ModelKey("openai", "gpt-5.1-codex-max")
    monkeypatch.setattr(
        "tracecat.agent.catalog.lifecycle.get_retired_platform_models",
        lambda: {
            retired_key: ModelLifecycle(
                retires_on=date(2000, 1, 1), replacement="gpt-6-sol"
            )
        },
    )
    successor = _catalog(None, "openai", "gpt-6-sol")
    session.add(successor)
    await session.flush()
    session.add(_enable(org_id=svc_organization.id, catalog_id=successor.id))
    session.add(_auto_migrate(svc_organization.id))
    await session.commit()
    service = AgentCatalogService(session=session)
    role = _user_role(svc_organization.id)

    expected = ModelReplacement(
        model_provider="openai", model_name="gpt-6-sol", catalog_id=successor.id
    )
    assert (
        await service.resolve_model_replacement(
            role=role,
            model_provider="openai",
            model_name="gpt-5.1-codex-max",
            catalog_id=uuid.uuid4(),
        )
        == expected
    )
    assert await service.resolve_model_replacement(
        role=role,
        model_provider="openai",
        model_name="gpt-5.1-codex-max",
        catalog_id=None,
    ) == ModelReplacement(
        model_provider="openai", model_name="gpt-6-sol", catalog_id=None
    )

    # A kept row pointing at an older successor still resolves to the bundled successor.
    kept = _catalog(
        None, "openai", "gpt-5.1-codex-max", metadata=_retired("gpt-5.6-sol")
    )
    session.add(kept)
    await session.commit()
    assert (
        await service.resolve_model_replacement(
            role=role,
            model_provider="openai",
            model_name="gpt-5.1-codex-max",
            catalog_id=kept.id,
        )
        == expected
    )


@pytest.mark.anyio
async def test_catalog_reads_prefer_bundled_retired_lifecycle(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog reads use the same bundled-first lifecycle as runs."""
    monkeypatch.setattr(
        "tracecat.agent.catalog.lifecycle.get_retired_platform_models",
        lambda: {
            ModelKey("openai", "gpt-5-chat"): ModelLifecycle(
                retires_on=date(2000, 1, 1), replacement="gpt-6-sol"
            )
        },
    )
    session.add_all(
        [
            # Moved to the bundled retired list; stored metadata never updated.
            _catalog(None, "openai", "gpt-5-chat"),
            _catalog(None, "openai", "gpt-5.1-codex-max", metadata=_retired(None)),
            _catalog(None, "openai", "gpt-6-sol"),
            _catalog(svc_organization.id, "openai", "gpt-5-chat"),
        ]
    )
    await session.commit()

    items, _ = await AgentCatalogService(session=session).list_catalog(
        org_id=svc_organization.id,
        cursor_params=CursorPaginationParams(limit=10),
    )
    lifecycles = {
        (item.organization_id is None, item.model_name): item.lifecycle
        for item in items
    }

    moved = lifecycles[(True, "gpt-5-chat")]
    assert moved is not None
    assert moved.status == "retired"
    assert moved.replacement == "gpt-6-sol"
    stored = lifecycles[(True, "gpt-5.1-codex-max")]
    assert stored is not None
    assert stored.status == "retired"
    assert stored.replacement is None
    assert lifecycles[(True, "gpt-6-sol")] is None
    assert lifecycles[(False, "gpt-5-chat")] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("metadata", "auto_migrate", "reads_setting", "looks_up_replacement"),
    [
        (None, True, False, False),
        ({"lifecycle": {"retires_on": "2999-01-01"}}, True, False, False),
        (_retired("gpt-5.6-sol"), False, True, False),
        (_retired("gpt-5.6-sol"), True, True, True),
    ],
)
async def test_resolve_model_replacement_reads_only_what_the_status_needs(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
    metadata: dict[str, object] | None,
    auto_migrate: bool,
    reads_setting: bool,
    looks_up_replacement: bool,
) -> None:
    row = _catalog(None, "openai", "gpt-5.4", metadata=metadata)
    session.add(row)
    await session.commit()
    service = AgentCatalogService(session=session)
    read_setting = AsyncMock(return_value=auto_migrate)
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "_auto_migrate_retired_models", read_setting)
    monkeypatch.setattr(service, "resolve_catalog_id_by_model", lookup)

    await service.resolve_model_replacement(
        role=_user_role(svc_organization.id),
        model_provider="openai",
        model_name="gpt-5.4",
        catalog_id=row.id,
    )

    assert read_setting.called is reads_setting
    assert lookup.called is looks_up_replacement


@pytest.mark.anyio
async def test_cloud_catalog_create_and_retarget_enrich_and_clear_facts(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    from tracecat.agent.catalog.schemas import AgentCatalogRead

    with _acting_as(svc_organization.id):
        service = AgentCatalogService(session=session)
        created = await service.create_catalog_entry(
            org_id=svc_organization.id,
            model_provider="vertex_ai",
            model_name="prod-claude",
            metadata={"vertex_model": "claude-sonnet-4-6"},
        )
        assert created.model_metadata is not None
        assert created.model_metadata["base_model"] == "anthropic/claude-sonnet-4-6"
        assert created.model_metadata["max_input_tokens"] > 0
        assert created.model_metadata["max_output_tokens"] > 0
        assert "input_cost_per_token" not in created.model_metadata
        assert "high" in created.model_metadata["reasoning_levels"]
        created_read = AgentCatalogRead.model_validate(created)
        assert created_read.matched_entry is not None
        assert created_read.matched_entry.input_cost_per_token is not None
        assert created_read.matched_entry.input_cost_per_token > 0

        # Retargeting to an unknown Vertex model clears stale derived facts and prices.
        retargeted = await service.update_catalog_entry(
            created,
            org_id=svc_organization.id,
            expected_provider="vertex_ai",
            metadata={"vertex_model": "unknown-custom-vertex-model"},
        )
        assert retargeted.model_metadata is not None
        assert (
            retargeted.model_metadata["vertex_model"] == "unknown-custom-vertex-model"
        )
        assert "max_input_tokens" not in retargeted.model_metadata
        assert "input_cost_per_token" not in retargeted.model_metadata
        assert "reasoning_levels" not in retargeted.model_metadata
        assert "base_model" not in retargeted.model_metadata


@pytest.mark.anyio
async def test_custom_model_match_lifecycle_and_refresh_preservation(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    from tracecat.agent.catalog.enums import ReasoningLevel
    from tracecat.agent.catalog.model_lookup import query_selected_model_facts
    from tracecat.agent.catalog.schemas import AgentCatalogRead
    from tracecat.agent.catalog.snapshot import resolve_match_target_profile
    from tracecat.agent.catalog.types import ModelSelection
    from tracecat.exceptions import TracecatValidationError

    service = AgentCatalogService(session=session)

    # Initial discovery never auto-applies a match; rows start unmatched and unpriced.
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="openrouter",
        models=[
            {
                "id": "anthropic/claude-sonnet-4.6",
                "context_length": 100_000,
            }
        ],
    )
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="vllm",
        models=[
            {
                "id": "prod-qwen",
                "root": "Qwen/Qwen3-32B",
                "max_model_len": 65_536,
            }
        ],
    )
    await session.commit()

    or_row = (
        await session.execute(
            select(AgentCatalog).where(
                AgentCatalog.organization_id == svc_organization.id,
                AgentCatalog.model_provider == "openrouter",
                AgentCatalog.model_name == "anthropic/claude-sonnet-4.6",
            )
        )
    ).scalar_one()
    vllm_row = (
        await session.execute(
            select(AgentCatalog).where(
                AgentCatalog.organization_id == svc_organization.id,
                AgentCatalog.model_provider == "vllm",
                AgentCatalog.model_name == "prod-qwen",
            )
        )
    ).scalar_one()

    assert (
        or_row.matched_model_id
        == "openrouter|anthropic/claude-sonnet-4-6|anthropic/claude-sonnet-4.6"
    )
    assert or_row.match_source == "auto"
    assert vllm_row.matched_model_id == "openrouter|alibaba/qwen3-32b|qwen/qwen3-32b"
    assert vllm_row.match_source == "auto"

    # Read schema reflects the stored auto-match immediately without a confirmation step.
    or_read = AgentCatalogRead.model_validate(or_row)
    vllm_read = AgentCatalogRead.model_validate(vllm_row)
    assert or_read.match_state == "auto"
    assert or_read.matched_entry is not None
    assert or_read.matched_entry.base_model == "anthropic/claude-sonnet-4-6"
    assert or_read.matched_entry.provider_slug == "openrouter"
    assert vllm_read.match_state == "auto"
    assert vllm_read.matched_entry is not None
    assert vllm_read.matched_entry.base_model == "alibaba/qwen3-32b"
    assert vllm_read.matched_entry.provider_slug == "openrouter"

    # Auto-matched vLLM row keeps server-reported input limit while inheriting fallback
    # output limit and reference-host pricing immediately.
    (auto_vllm_facts,) = await query_selected_model_facts(
        session,
        org_id=svc_organization.id,
        selections=[ModelSelection(vllm_row.id, "vllm", "prod-qwen")],
    )
    assert auto_vllm_facts.max_input_tokens == 65_536
    assert auto_vllm_facts.max_output_tokens == 16_384
    assert auto_vllm_facts.price_rates is not None

    match_service = AgentCatalogMatchService(session=session)
    with _acting_as(svc_organization.id):
        # Inspect returns active auto-match + ranked provider-specific override options.
        suggested = await match_service.get_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=vllm_row.id,
            limit=5,
        )
        assert (
            suggested.matched_model_id == "openrouter|alibaba/qwen3-32b|qwen/qwen3-32b"
        )
        assert suggested.match_state == "auto"
        assert suggested.matched_entry is not None
        assert len(suggested.suggestions) >= 1
        assert suggested.suggestions[0].base_model == "alibaba/qwen3-32b"

        # Query search finds any chat provider entry across the bundled catalog.
        queried = await match_service.get_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=vllm_row.id,
            query="amazon-bedrock qwen3-32b",
            limit=10,
        )
        assert any(
            c.match_id == "amazon-bedrock:qwen.qwen3-32b-v1:0"
            for c in queried.suggestions
        )

        # Admin sets a persistent override on the vLLM row: stored as a stable key;
        # server limit still wins while output limit and rates come from the override.
        deepinfra_profile = resolve_match_target_profile("deepinfra:Qwen/Qwen3-32B")
        assert deepinfra_profile is not None and deepinfra_profile.price is not None
        overridden_vllm = await match_service.set_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=vllm_row.id,
            match_id="deepinfra:Qwen/Qwen3-32B",
        )
        assert (
            overridden_vllm.matched_model_id
            == "deepinfra|alibaba/qwen3-32b|Qwen/Qwen3-32B"
        )
        assert overridden_vllm.match_source == "user"
        (overridden_vllm_facts,) = await query_selected_model_facts(
            session,
            org_id=svc_organization.id,
            selections=[ModelSelection(vllm_row.id, "vllm", "prod-qwen")],
        )
        assert overridden_vllm_facts.max_input_tokens == 65_536
        assert overridden_vllm_facts.max_output_tokens == 16_384
        assert overridden_vllm_facts.price_rates == dict(deepinfra_profile.price)

        # Admin overrides the OpenRouter row to Anthropic's first-party entry.
        overridden_or = await match_service.set_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=or_row.id,
            match_id="anthropic:claude-opus-4-6",
        )
        assert (
            overridden_or.matched_model_id
            == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
        )
        assert overridden_or.match_source == "user"
        overridden_read = AgentCatalogRead.model_validate(overridden_or)
        assert overridden_read.match_source == "user"
        assert overridden_read.matched_entry is not None
        assert overridden_read.matched_entry.provider_slug == "anthropic"
        assert overridden_read.matched_entry.score is None

        # Admin clears the vLLM match to "no price" (user override).
        cleared = await match_service.clear_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=vllm_row.id,
        )
        assert cleared.matched_model_id is None
        assert cleared.match_source == "user"
        cleared_read = AgentCatalogRead.model_validate(cleared)
        assert cleared_read.match_state == "cleared"
        assert cleared_read.matched_entry is None
        await session.commit()

        # Modality isolation: chat rows reject embedding entries, while embedding rows accept them.
        with pytest.raises(TracecatValidationError, match="Cannot match chat model"):
            await match_service.set_catalog_model_match(
                org_id=svc_organization.id,
                catalog_id=vllm_row.id,
                match_id="openai:text-embedding-3-small",
            )

        await service.upsert_discovered_models(
            org_id=svc_organization.id,
            custom_provider_id=None,
            model_provider="litellm",
            models=[{"id": "text-embedding-3-small", "mode": "embedding"}],
        )
        await session.commit()
        emb_row = (
            await session.execute(
                select(AgentCatalog).where(
                    AgentCatalog.organization_id == svc_organization.id,
                    AgentCatalog.model_provider == "litellm",
                    AgentCatalog.model_name == "text-embedding-3-small",
                )
            )
        ).scalar_one()
        emb_read = AgentCatalogRead.model_validate(emb_row)
        assert emb_read.match_source == "auto"
        assert emb_read.matched_entry is not None
        assert emb_read.matched_entry.provider_slug == "openai"

        matched_emb = await match_service.set_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=emb_row.id,
            match_id="alibaba/gte-large-en-v1.5",
        )
        assert matched_emb.matched_model_id == "alibaba/gte-large-en-v1.5"
        with pytest.raises(
            TracecatValidationError, match="Cannot match embedding model"
        ):
            await match_service.set_catalog_model_match(
                org_id=svc_organization.id,
                catalog_id=emb_row.id,
                match_id="anthropic:claude-opus-4-6",
            )

        # Unknown, path-traversal, and non-matchable (image, etc.) match_ids are rejected cleanly.
        image_profile = resolve_match_target_profile("302ai:gemini-2.5-flash-image")
        assert image_profile is not None and image_profile.facts.type == "image"
        for invalid_match_id in (
            "not-a-lab/nonexistent-model",
            "../base_models:x",
            "302ai:gemini-2.5-flash-image",
        ):
            with pytest.raises(TracecatValidationError, match="Unknown bundled"):
                await match_service.set_catalog_model_match(
                    org_id=svc_organization.id,
                    catalog_id=vllm_row.id,
                    match_id=invalid_match_id,
                )

        # Cloud rows auto-match live from snapshot AND support persistent user overrides + clear.
        cloud_row = await service.create_catalog_entry(
            org_id=svc_organization.id,
            model_provider="vertex_ai",
            model_name="cloud-claude",
            metadata={"vertex_model": "claude-sonnet-4-6"},
        )
        assert cloud_row.model_metadata is not None
        assert "input_cost_per_token" not in cloud_row.model_metadata
        cloud_auto_read = AgentCatalogRead.model_validate(cloud_row)
        assert cloud_auto_read.match_source == "auto"
        assert cloud_auto_read.matched_entry is not None
        assert cloud_auto_read.matched_entry.provider_slug == "google-vertex"

        cloud_overridden = await match_service.set_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=cloud_row.id,
            match_id="anthropic:claude-opus-4-6",
        )
        assert (
            cloud_overridden.matched_model_id
            == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
        )
        cloud_overridden_read = AgentCatalogRead.model_validate(cloud_overridden)
        assert cloud_overridden_read.match_source == "user"
        assert cloud_overridden_read.matched_entry is not None
        assert cloud_overridden_read.matched_entry.provider_slug == "anthropic"

        cloud_cleared = await match_service.clear_catalog_model_match(
            org_id=svc_organization.id,
            catalog_id=cloud_row.id,
        )
        (cloud_cleared_facts,) = await query_selected_model_facts(
            session,
            org_id=svc_organization.id,
            selections=[ModelSelection(cloud_cleared.id, "vertex_ai", "cloud-claude")],
        )
        assert cloud_cleared_facts.price_rates is None

    # Refresh updates model_metadata but preserves manual and cleared states.
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="openrouter",
        models=[
            {
                "id": "anthropic/claude-sonnet-4.6",
                "context_length": 250_000,
                "refreshed": True,
            }
        ],
    )
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="vllm",
        models=[
            {
                "id": "prod-qwen",
                "root": "Qwen/Qwen3-32B",
                "max_model_len": 98_304,
            }
        ],
    )
    await session.commit()
    await session.refresh(or_row)
    await session.refresh(vllm_row)

    assert or_row.model_metadata is not None
    assert or_row.model_metadata["refreshed"] is True
    assert (
        or_row.matched_model_id == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
    )
    assert or_row.match_source == "user"

    assert vllm_row.model_metadata is not None
    assert vllm_row.model_metadata["max_model_len"] == 98_304
    assert vllm_row.matched_model_id is None
    assert vllm_row.match_source == "user"

    # Startup sync backfills unmatched rows and repairs stale auto matches,
    # while never touching user overrides (pinned, cleared, or unavailable).
    backfill_row = AgentCatalog(
        organization_id=svc_organization.id,
        model_provider="litellm",
        model_name="claude-sonnet-4-6",
        model_metadata={},
        matched_model_id=None,
        match_source=None,
    )
    stale_auto_row = AgentCatalog(
        organization_id=svc_organization.id,
        model_provider="litellm",
        model_name="gpt-5.4",
        model_metadata={},
        matched_model_id="retired|openai/gpt-5.4|gone",
        match_source="auto",
    )
    broken_user_row = AgentCatalog(
        organization_id=svc_organization.id,
        model_provider="litellm",
        model_name="claude-opus-4-6",
        model_metadata={},
        matched_model_id="retired|anthropic/claude-opus-4-6|gone",
        match_source="user",
    )
    session.add_all([backfill_row, stale_auto_row, broken_user_row])
    await session.commit()

    synced_count = await match_service.sync_auto_matched_org_rows()
    await session.commit()
    assert synced_count == 2
    # Running sync again is a no-op once every valid auto row resolves cleanly.
    assert await match_service.sync_auto_matched_org_rows() == 0
    await session.refresh(backfill_row)
    await session.refresh(stale_auto_row)
    await session.refresh(broken_user_row)
    await session.refresh(or_row)
    await session.refresh(vllm_row)

    assert (
        backfill_row.matched_model_id
        == "anthropic|anthropic/claude-sonnet-4-6|claude-sonnet-4-6"
    )
    assert backfill_row.match_source == "auto"
    assert stale_auto_row.matched_model_id == "openai|openai/gpt-5.4|gpt-5.4"
    assert stale_auto_row.match_source == "auto"
    assert broken_user_row.matched_model_id == "retired|anthropic/claude-opus-4-6|gone"
    assert broken_user_row.match_source == "user"
    broken_user_read = AgentCatalogRead.model_validate(broken_user_row)
    assert broken_user_read.match_state == "unavailable"
    assert broken_user_read.matched_entry is None
    assert (
        or_row.matched_model_id == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
    )
    assert or_row.match_source == "user"
    assert vllm_row.matched_model_id is None
    assert vllm_row.match_source == "user"

    # Race guard: a concurrent user override committed between sync/apply read and write survives.
    raced_row = AgentCatalog(
        organization_id=svc_organization.id,
        model_provider="litellm",
        model_name="claude-sonnet-4-6-raced",
        model_metadata={"id": "claude-sonnet-4-6"},
        matched_model_id=None,
        match_source=None,
    )
    session.add(raced_row)
    await session.commit()

    # Simulate a user override written concurrently in DB after the row was read in memory.
    await session.execute(
        sa.update(AgentCatalog)
        .where(AgentCatalog.id == raced_row.id)
        .values(
            matched_model_id="anthropic|anthropic/claude-opus-4-6|claude-opus-4-6",
            match_source="user",
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    # In-memory raced_row still looks unmatched (match_source=None), yet apply_auto_match
    # must NOT overwrite the user override committed in the DB.
    assert raced_row.match_source is None
    assert await match_service.apply_auto_match(raced_row) is None
    await session.commit()
    await session.refresh(raced_row)
    assert (
        raced_row.matched_model_id
        == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
    )
    assert raced_row.match_source == "user"

    # Cleared row falls back to server-reported max_model_len and has no pricing.
    (cleared_facts, manual_facts) = await query_selected_model_facts(
        session,
        org_id=svc_organization.id,
        selections=[
            ModelSelection(vllm_row.id, "vllm", "prod-qwen"),
            ModelSelection(or_row.id, "openrouter", "anthropic/claude-sonnet-4.6"),
        ],
    )
    assert cleared_facts.max_input_tokens == 98_304
    assert cleared_facts.max_output_tokens is None
    assert cleared_facts.price_rates is None

    # Overridden row inherits linked models.dev reasoning levels and provider rates.
    assert manual_facts.reasoning_levels is not None
    assert ReasoningLevel.HIGH in manual_facts.reasoning_levels
    assert manual_facts.price_rates is not None


@pytest.mark.anyio
async def test_sync_auto_matched_org_rows_preserves_concurrent_user_override(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user override committed between sync's SELECT and UPDATE is never overwritten."""
    from tracecat.agent.catalog import match_service as match_service_mod

    raced_row = AgentCatalog(
        organization_id=svc_organization.id,
        model_provider="litellm",
        model_name="claude-sonnet-4-6",
        model_metadata={},
        matched_model_id=None,
        match_source=None,
    )
    session.add(raced_row)
    await session.commit()

    real_to_thread = match_service_mod.asyncio.to_thread

    async def _interleave_user_override(fn: Any, *args: Any, **kwargs: Any) -> Any:
        updates = await real_to_thread(fn, *args, **kwargs)
        # Simulate a concurrent admin setting a user override after sync's SELECT.
        await session.execute(
            sa.update(AgentCatalog)
            .where(AgentCatalog.id == raced_row.id)
            .values(
                matched_model_id="anthropic|anthropic/claude-opus-4-6|claude-opus-4-6",
                match_source="user",
            )
            .execution_options(synchronize_session=False)
        )
        await session.flush()
        return updates

    monkeypatch.setattr(
        match_service_mod.asyncio, "to_thread", _interleave_user_override
    )

    match_service = AgentCatalogMatchService(session=session)
    updated = await match_service.sync_auto_matched_org_rows()
    await session.commit()
    assert updated == 0
    await session.refresh(raced_row)
    assert (
        raced_row.matched_model_id
        == "anthropic|anthropic/claude-opus-4-6|claude-opus-4-6"
    )
    assert raced_row.match_source == "user"


@pytest.mark.anyio
async def test_refresh_preserves_facts_only_on_enrichment_failure_and_clears_dropped_facts_on_success(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="ollama",
        models=[
            {
                "id": "custom-local:32b",
                "max_input_tokens": 65_536,
                "supports_reasoning": True,
                "supports_vision": False,
            }
        ],
    )

    # Enrichment failure / Ollama show-cap skip preserves previously stored standard facts.
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="ollama",
        models=[{"id": "custom-local:32b", "refreshed_after_error": True}],
        preserve_facts_for=frozenset({"custom-local:32b"}),
    )
    rows, _ = await service.list_catalog(
        org_id=svc_organization.id,
        provider_filter="ollama",
        cursor_params=CursorPaginationParams(limit=10),
    )
    [row] = [r for r in rows if r.model_name == "custom-local:32b"]
    assert row.model_metadata is not None
    assert row.model_metadata["refreshed_after_error"] is True
    assert row.model_metadata["max_input_tokens"] == 65_536
    assert row.model_metadata["supports_reasoning"] is True
    assert row.model_metadata["supports_vision"] is False

    # Successful enrichment replaces stored facts cleanly: facts the server stops
    # reporting are removed instead of sticking forever.
    await service.upsert_discovered_models(
        org_id=svc_organization.id,
        custom_provider_id=None,
        model_provider="ollama",
        models=[
            {
                "id": "custom-local:32b",
                "max_input_tokens": 131_072,
                "supports_reasoning": False,
            }
        ],
        preserve_facts_for=frozenset(),
    )
    rows_after, _ = await service.list_catalog(
        org_id=svc_organization.id,
        provider_filter="ollama",
        cursor_params=CursorPaginationParams(limit=10),
    )
    [row_after] = [r for r in rows_after if r.model_name == "custom-local:32b"]
    assert row_after.model_metadata is not None
    assert row_after.model_metadata["max_input_tokens"] == 131_072
    assert row_after.model_metadata["supports_reasoning"] is False
    assert "supports_vision" not in row_after.model_metadata


@pytest.mark.anyio
async def test_update_azure_catalog_entry_preserves_model_id_when_deployment_name_unchanged(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    service = AgentCatalogService(session=session)
    with _acting_as(svc_organization.id):
        row = await service.create_catalog_entry(
            org_id=svc_organization.id,
            model_provider="azure_openai",
            model_name="prod-gpt",
            metadata={"deployment_name": "gpt-4o", "azure_model_id": "gpt-5.4"},
        )
        assert row.model_metadata is not None
        assert row.model_metadata["azure_model_id"] == "gpt-5.4"
        assert row.model_metadata["base_model"] == "openai/gpt-5.4"

        # UI resends unchanged deployment_name on edit: azure_model_id must stay.
        same = await service.update_catalog_entry(
            row,
            org_id=svc_organization.id,
            expected_provider="azure_openai",
            metadata={"deployment_name": "gpt-4o", "api_version": "2025-01-01"},
        )
        assert same.model_metadata is not None
        assert same.model_metadata["azure_model_id"] == "gpt-5.4"
        assert same.model_metadata["base_model"] == "openai/gpt-5.4"

        # Changing deployment_name clears stale azure_model_id.
        retargeted = await service.update_catalog_entry(
            same,
            org_id=svc_organization.id,
            expected_provider="azure_openai",
            metadata={"deployment_name": "gpt-4o-mini"},
        )
        assert retargeted.model_metadata is not None
        assert "azure_model_id" not in retargeted.model_metadata
        assert retargeted.model_metadata["base_model"] == "openai/gpt-4o-mini"
