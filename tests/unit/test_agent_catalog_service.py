"""Tests for AgentCatalogService."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import orjson
import pytest
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.bedrock import (
    BedrockDiscoveredModel,
    BedrockSubscription,
    BedrockSubscriptionStatus,
)
from tracecat.agent.catalog import model_lookup
from tracecat.agent.catalog import router as catalog_router
from tracecat.agent.catalog.enums import PricingSource, ReasoningLevel
from tracecat.agent.catalog.pricing_service import AgentCatalogPricingService
from tracecat.agent.catalog.schemas import (
    AgentCatalogAdminListResponse,
    AgentCatalogAdminRead,
    AgentCatalogCreate,
    AgentCatalogRead,
    AgentCatalogUpdate,
    BedrockCatalogUpdate,
)
from tracecat.agent.catalog.service import AgentCatalogService, PlatformCatalogEntry
from tracecat.agent.catalog.types import (
    AgentCatalogCustomerRates,
    CatalogModelFacts,
    ModelKey,
    ModelLifecycle,
    ModelReplacement,
)
from tracecat.agent.common.types import SandboxAgentConfig
from tracecat.auth.types import Role
from tracecat.authz.scopes import EDITOR_SCOPES, ORG_ADMIN_SCOPES, VIEWER_SCOPES
from tracecat.contexts import ctx_role
from tracecat.db.models import (
    AgentCatalog,
    AgentCatalogPricing,
    AgentCustomProvider,
    AgentModelAccess,
    Organization,
    OrganizationSetting,
)
from tracecat.exceptions import (
    ScopeDeniedError,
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


def _user_role(
    organization_id: uuid.UUID, *, scopes: frozenset[str] = frozenset({"*"})
) -> Role:
    return Role(
        type="user",
        organization_id=organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=scopes,
    )


@contextmanager
def _acting_as(
    organization_id: uuid.UUID, *, role: Role | None = None
) -> Iterator[None]:
    token = ctx_role.set(role or _user_role(organization_id))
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
async def test_get_selected_model_facts_resolves_the_selected_row(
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
    service = AgentCatalogService(session=session)

    async def window(
        catalog_id: uuid.UUID | None, model_name: str = "synthetic-platform-model"
    ) -> int | None:
        facts = await service.get_selected_model_facts(
            org_id=svc_organization.id,
            catalog_id=catalog_id,
            model_provider="openai",
            model_name=model_name,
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

    lookups: list[str] = []
    lookup = AgentCatalogService.get_selected_model_facts

    async def counted_lookup(
        self: AgentCatalogService, **kwargs: Any
    ) -> CatalogModelFacts:
        lookups.append(kwargs["model_name"])
        return await lookup(self, **kwargs)

    monkeypatch.setattr(AgentCatalogService, "get_selected_model_facts", counted_lookup)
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
    # Agents on one model share its lookup.
    assert sorted(lookups) == [
        "synthetic-large-model",
        "synthetic-small-model",
        "synthetic-unknown",
    ]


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
                "max_input_tokens": 128_000,
            },
        )
        assert row.organization_id == org_id and row.custom_provider_id is None

        # Duplicate creation rejected
        with pytest.raises(TracecatValidationError):
            await service.create_catalog_entry(
                org_id=org_id,
                model_provider="azure_openai",
                model_name="gpt-4o-deploy",
                metadata={"deployment_name": "gpt-4o"},
            )
        await session.refresh(row)

        # Partial update merges while preserving unspecified metadata keys
        updated = await service.update_catalog_entry(
            row,
            org_id=org_id,
            expected_provider="azure_openai",
            metadata={"deployment_name": "gpt-4o-updated"},
        )
        assert updated.model_metadata == {
            "deployment_name": "gpt-4o-updated",
            "display_name": "Customer GPT-4o",
            "max_input_tokens": 128_000,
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
@pytest.mark.parametrize("old_reference", ["model_id", "inference_profile_id"])
async def test_update_bedrock_catalog_entry_clears_stale_subscription_on_retarget(
    session: AsyncSession,
    svc_organization: Organization,
    old_reference: str,
) -> None:
    org_id = svc_organization.id
    row = AgentCatalog(
        organization_id=org_id,
        model_provider="bedrock",
        model_name="manual",
        model_metadata={
            old_reference: "vendor.a-v1",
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
        "claude-sonnet-4-5",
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

    for model_name in ("claude-sonnet-4-5", "claude-sonnet-5-5", "not-in-catalog"):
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
        "Model claude-sonnet-4-5 is deprecated and retires on 2999-01-01"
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
        "tracecat.agent.catalog.service.get_retired_platform_models",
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
    row = _catalog(None, "openai", "gpt-5.1-codex-max", metadata=metadata)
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
        model_name="gpt-5.1-codex-max",
        catalog_id=row.id,
    )

    assert read_setting.called is reads_setting
    assert lookup.called is looks_up_replacement


def _patch_body(model_provider: str, **fields: object) -> AgentCatalogUpdate:
    return TypeAdapter(AgentCatalogUpdate).validate_python(
        {"model_provider": model_provider, **fields}
    )


_RATES = {"input_cost_per_token": 1e-6, "output_cost_per_token": 4e-6}


async def _row_with_rates(session: AsyncSession, org_id: uuid.UUID) -> AgentCatalog:
    row = _catalog(org_id, "azure_openai", "gpt-4o-rates")
    session.add(row)
    await session.flush()
    await AgentCatalogPricingService(session).set_customer_rates(
        org_id=org_id,
        row=row,
        customer_rates=AgentCatalogCustomerRates.model_validate(_RATES),
    )
    await session.commit()
    return row


async def _stored_customer_rates(
    session: AsyncSession, org_id: uuid.UUID, catalog_id: uuid.UUID
) -> dict[str, float] | None:
    rates = await AgentCatalogPricingService(session).get_customer_rates(
        org_id=org_id, catalog_ids=[catalog_id]
    )
    stored = rates.get(catalog_id)
    return None if stored is None else stored.model_dump(exclude_none=True)


async def _stored_list_rates(
    session: AsyncSession, catalog_id: uuid.UUID
) -> AgentCatalogPricing | None:
    return await session.scalar(
        select(AgentCatalogPricing).where(
            AgentCatalogPricing.catalog_id == catalog_id,
            AgentCatalogPricing.source == PricingSource.LIST,
        )
    )


@pytest.mark.anyio
async def test_org_admin_reads_and_sets_customer_rates(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    role = _user_role(org_id, scopes=ORG_ADMIN_SCOPES)
    row = await _row_with_rates(session, org_id)
    new_rates = {
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 8e-6,
        "cache_read_input_token_cost": None,
        "cache_creation_input_token_cost": None,
        "long_context": None,
    }

    async def patch(**fields: object) -> AgentCatalogAdminRead:
        read = await catalog_router.update_catalog_entry(
            catalog_id=row.id,
            role=role,
            session=session,
            params=_patch_body("azure_openai", **fields),
        )
        assert isinstance(read, AgentCatalogAdminRead)
        return read

    with _acting_as(org_id, role=role):
        listed = await catalog_router.list_catalog(
            role=role,
            session=session,
            provider="azure_openai",
            model_name="gpt-4o-rates",
            cursor=None,
            limit=50,
        )
        read = await catalog_router.get_catalog_entry(
            catalog_id=row.id, role=role, session=session
        )
        updated = await patch(deployment_name="gpt-4o-v2", customer_rates=new_rates)
        kept = await patch(deployment_name="gpt-4o-v3")
        cleared = await patch(deployment_name="gpt-4o-v3", customer_rates=None)

    assert isinstance(listed, AgentCatalogAdminListResponse)
    [listed_row] = listed.items
    assert listed_row.customer_rates is not None
    assert isinstance(read, AgentCatalogAdminRead)
    assert read.customer_rates is not None
    assert read.customer_rates.model_dump(exclude_none=True) == _RATES
    assert updated.customer_rates is not None
    assert updated.customer_rates.model_dump() == new_rates
    assert kept.customer_rates == updated.customer_rates
    assert cleared.customer_rates is None
    # Rates live in their own table, never in the metadata.
    assert cleared.model_metadata == {"deployment_name": "gpt-4o-v3"}


@pytest.mark.anyio
async def test_customer_tier_rates_need_a_list_tier(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    role = _user_role(org_id, scopes=ORG_ADMIN_SCOPES)
    rates = {**_RATES, "long_context": {"input_cost_per_token": 4e-6}}
    tiered = _catalog(
        org_id,
        "vertex_ai",
        "gemini-tiered",
        metadata={"vertex_model": "gemini-2.5-pro"},
    )
    session.add(tiered)
    await session.commit()

    with _acting_as(org_id, role=role):
        unlisted = await _row_with_rates(session, org_id)
        with pytest.raises(HTTPException) as updated:
            await catalog_router.update_catalog_entry(
                catalog_id=unlisted.id,
                role=role,
                session=session,
                params=_patch_body(
                    "azure_openai", deployment_name="gpt-4o", customer_rates=rates
                ),
            )
        with pytest.raises(HTTPException) as created:
            await catalog_router.create_catalog_entry(
                role=role,
                session=session,
                params=TypeAdapter(AgentCatalogCreate).validate_python(
                    {
                        "model_provider": "azure_openai",
                        "model_name": "gpt-4o-tiered",
                        "deployment_name": "gpt-4o",
                        "customer_rates": rates,
                    }
                ),
            )
        read = await catalog_router.update_catalog_entry(
            catalog_id=tiered.id,
            role=role,
            session=session,
            params=_patch_body(
                "vertex_ai", vertex_model="gemini-2.5-pro", customer_rates=rates
            ),
        )

    assert created.value.status_code == updated.value.status_code == 400
    assert "no list long-context tier" in str(updated.value.detail)
    assert isinstance(read, AgentCatalogAdminRead)
    assert read.list_long_context_threshold_tokens == 200_000
    assert await _stored_customer_rates(session, org_id, tiered.id) == rates
    # The threshold comes only from the list price.
    with pytest.raises(ValidationError):
        _patch_body(
            "vertex_ai",
            vertex_model="gemini-2.5-pro",
            customer_rates={**_RATES, "long_context": {"threshold_tokens": 1}},
        )


@pytest.mark.anyio
async def test_stored_list_rates_gate_customer_tier_rates_over_a_live_lookup(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    role = _user_role(org_id, scopes=ORG_ADMIN_SCOPES)
    # The live lookup has a 200k tier; the stored list rates pricing uses do not.
    row = _catalog(
        org_id,
        "vertex_ai",
        "gemini-stored",
        metadata={"vertex_model": "gemini-2.5-pro"},
    )
    session.add(row)
    await session.flush()
    session.add(
        AgentCatalogPricing(
            organization_id=org_id,
            catalog_id=row.id,
            source=PricingSource.LIST,
            input_cost_per_token=Decimal("0.000001"),
            output_cost_per_token=Decimal("0.000002"),
        )
    )
    await session.commit()

    async def patch(long_context: dict[str, float]) -> AgentCatalogAdminRead:
        read = await catalog_router.update_catalog_entry(
            catalog_id=row.id,
            role=role,
            session=session,
            params=_patch_body(
                "vertex_ai",
                vertex_model="gemini-2.5-pro",
                customer_rates={**_RATES, "long_context": long_context},
            ),
        )
        assert isinstance(read, AgentCatalogAdminRead)
        return read

    with _acting_as(org_id, role=role):
        with pytest.raises(HTTPException) as rejected:
            await patch({"input_cost_per_token": 4e-6})
        # A tier without rates is no tier, so it passes the gate.
        read = await patch({})

    assert rejected.value.status_code == 400
    assert read.has_list_rates is True
    assert read.list_long_context_threshold_tokens is None
    assert read.customer_rates is not None
    assert read.customer_rates.long_context is None
    assert await _stored_customer_rates(session, org_id, row.id) == _RATES


@pytest.mark.anyio
async def test_org_wide_viewer_gets_no_customer_rates_and_cannot_set_them(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    role = _user_role(org_id, scopes=VIEWER_SCOPES)
    row = await _row_with_rates(session, org_id)

    listed = await catalog_router.list_catalog(
        role=role,
        session=session,
        provider="azure_openai",
        model_name="gpt-4o-rates",
        cursor=None,
        limit=50,
    )
    read = await catalog_router.get_catalog_entry(
        catalog_id=row.id, role=role, session=session
    )
    with pytest.raises(ScopeDeniedError):
        await catalog_router.update_catalog_entry(
            catalog_id=row.id,
            role=role,
            session=session,
            params=_patch_body(
                "azure_openai", deployment_name="gpt-4o", customer_rates=None
            ),
        )

    assert [type(item) for item in listed.items] == [AgentCatalogRead]
    assert type(read) is AgentCatalogRead
    assert "customer_rates" not in read.model_dump()
    assert await _stored_customer_rates(session, org_id, row.id) == _RATES


@pytest.mark.anyio
async def test_org_wide_editor_patches_metadata_but_not_customer_rates(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    role = _user_role(org_id, scopes=EDITOR_SCOPES)
    with _acting_as(org_id):
        row = await AgentCatalogService(session=session).create_catalog_entry(
            org_id=org_id,
            model_provider="azure_openai",
            model_name="gpt-4o-editor",
            metadata={"deployment_name": "gpt-4o"},
            customer_rates=AgentCatalogCustomerRates.model_validate(_RATES),
        )

    with _acting_as(org_id, role=role):
        with pytest.raises(ScopeDeniedError) as create_denied:
            await AgentCatalogService(session=session).create_catalog_entry(
                org_id=org_id,
                model_provider="azure_openai",
                model_name="gpt-4o-editor-rated",
                metadata={"deployment_name": "gpt-4o"},
                customer_rates=AgentCatalogCustomerRates.model_validate(_RATES),
            )
        with pytest.raises(ScopeDeniedError) as denied:
            await catalog_router.update_catalog_entry(
                catalog_id=row.id,
                role=role,
                session=session,
                params=_patch_body(
                    "azure_openai", deployment_name="gpt-4o", customer_rates=None
                ),
            )
        renamed = await catalog_router.update_catalog_entry(
            catalog_id=row.id,
            role=role,
            session=session,
            params=_patch_body("azure_openai", deployment_name="gpt-4o-v2"),
        )

    assert create_denied.value.missing_scopes == ["org:update"]
    assert denied.value.missing_scopes == ["org:update"]
    assert type(renamed) is AgentCatalogRead
    assert renamed.model_metadata == {"deployment_name": "gpt-4o-v2"}
    assert await _stored_customer_rates(session, org_id, row.id) == _RATES


@pytest.mark.anyio
async def test_retargeting_a_bedrock_row_clears_written_back_list_rates(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    service = AgentCatalogService(session=session)
    metadata = {"model_id": "anthropic.claude-sonnet-4-5-20250929-v1:0"}
    with _acting_as(org_id):
        row = await service.create_catalog_entry(
            org_id=org_id,
            model_provider="bedrock",
            model_name="retarget-bedrock",
            metadata=metadata,
        )
        session.add(
            AgentCatalogPricing(
                organization_id=org_id,
                catalog_id=row.id,
                source=PricingSource.LIST,
                input_cost_per_token=Decimal("0.000001"),
                output_cost_per_token=Decimal("0.000002"),
            )
        )
        await session.commit()
        await service.update_catalog_entry(
            row,
            org_id=org_id,
            expected_provider="bedrock",
            metadata={**metadata, "display_name": "Renamed"},
        )
        assert await _stored_list_rates(session, row.id) is not None

        await service.update_catalog_entry(
            row,
            org_id=org_id,
            expected_provider="bedrock",
            metadata={"model_id": "anthropic.claude-haiku-4-5-20251001-v1:0"},
        )

    assert await _stored_list_rates(session, row.id) is None


@pytest.mark.anyio
async def test_dropping_a_stale_bedrock_reference_clears_list_rates(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    org_id = svc_organization.id
    row = AgentCatalog(
        organization_id=org_id,
        model_provider="bedrock",
        model_name="both-references",
        model_metadata={"inference_profile_id": "us.vendor.a-v1", "model_id": "m1"},
    )
    session.add(row)
    await session.flush()
    session.add(
        AgentCatalogPricing(
            organization_id=org_id,
            catalog_id=row.id,
            source=PricingSource.LIST,
            input_cost_per_token=Decimal("0.000001"),
            output_cost_per_token=Decimal("0.000002"),
        )
    )
    await session.commit()
    with _acting_as(org_id):
        await AgentCatalogService(session=session).update_catalog_entry(
            row, org_id=org_id, expected_provider="bedrock", metadata={"model_id": "m1"}
        )

    assert row.model_metadata == {"model_id": "m1"}
    assert await _stored_list_rates(session, row.id) is None


@pytest.mark.anyio
async def test_upsert_platform_catalog_syncs_and_removes_stale_list_rates(
    session: AsyncSession,
) -> None:
    service = AgentCatalogService(session=session)
    provider = "openai"
    model_name = f"platform-rate-sync-{uuid.uuid4().hex[:8]}"
    await service.upsert_platform_catalog(
        [
            PlatformCatalogEntry(
                model_provider=provider,
                model_name=model_name,
                metadata={
                    "input_cost_per_token": 2e-6,
                    "output_cost_per_token": 6e-6,
                },
            )
        ]
    )
    catalog_id = await session.scalar(
        select(AgentCatalog.id).where(
            AgentCatalog.organization_id.is_(None),
            AgentCatalog.model_provider == provider,
            AgentCatalog.model_name == model_name,
        )
    )
    assert catalog_id is not None
    stored = await _stored_list_rates(session, catalog_id)
    assert stored is not None
    assert stored.organization_id is None
    assert stored.input_cost_per_token == Decimal("0.000002")
    assert stored.output_cost_per_token == Decimal("0.000006")

    # Removing list rates from platform metadata clears the stale pricing row.
    await service.upsert_platform_catalog(
        [
            PlatformCatalogEntry(
                model_provider=provider,
                model_name=model_name,
                metadata={},
            )
        ]
    )
    assert await _stored_list_rates(session, catalog_id) is None
