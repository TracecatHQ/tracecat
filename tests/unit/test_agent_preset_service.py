"""Tests for AgentPresetService."""

import asyncio
import os
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock

import orjson
import pytest
import sqlalchemy as sa
from dotenv import dotenv_values
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from tests.database import TEST_DB_CONFIG
from tests.support.managed_resources import mark_managed
from tracecat import config
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.agent.catalog.model_lookup import (
    MIN_AGENT_CONTEXT_WINDOW_TOKENS,
)
from tracecat.agent.catalog.schemas import AgentCatalogRead
from tracecat.agent.channels.legacy.schemas import (
    AgentChannelTokenCreate,
    ChannelType,
    SlackChannelTokenConfig,
)
from tracecat.agent.channels.legacy.service import (
    PENDING_SLACK_BOT_TOKEN,
    AgentChannelService,
)
from tracecat.agent.preset.resolver import resolve_agents_config
from tracecat.agent.preset.resources import BEDROCK_MAX_RESOURCE_BINDINGS
from tracecat.agent.preset.schemas import (
    INHERITED_MODEL_SENTINEL,
    AgentPresetCreate,
    AgentPresetSkillBindingBase,
    AgentPresetSkillBindingRead,
    AgentPresetToolPolicyPreview,
    AgentPresetUpdate,
    is_inherited_model,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.preset.tool_policy import PresetToolPolicyService
from tracecat.agent.preset.types import SkillBindingSpec
from tracecat.agent.resources.enums import ResourceAccess, ResourceKind
from tracecat.agent.resources.types import ResourceBinding
from tracecat.agent.skill.schemas import (
    SkillCreate,
    SkillDraftPatch,
    SkillDraftUpsertTextFileOp,
    SkillRead,
)
from tracecat.agent.skill.service import SkillService
from tracecat.agent.subagents import (
    AgentSubagentsConfig,
    AttachedSubagentRef,
    ResolvedAgentsConfig,
    ResolvedAttachedSubagentRef,
    has_manual_tool_approvals,
)
from tracecat.agent.types import AgentConfig
from tracecat.audit.enums import AuditEventStatus
from tracecat.audit.service import AuditService
from tracecat.auth.types import Role
from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate
from tracecat.cases.service import CasesService
from tracecat.content_pack.manifest import load_manifest
from tracecat.db.models import (
    AgentCatalog,
    AgentChannelBot,
    AgentChannelToken,
    AgentFolder,
    AgentModelAccess,
    AgentPreset,
    AgentPresetSkill,
    AgentPresetVersion,
    AgentPresetVersionSkill,
    AgentTag,
    AgentTagLink,
    MCPIntegration,
    Organization,
    OrganizationSetting,
    RegistryAction,
    RegistryIndex,
    RegistryRepository,
    RegistryVersion,
    Skill,
    SkillVersion,
    SkillVersionTool,
    Table,
    Workspace,
)
from tracecat.exceptions import (
    PresetDefaultModelUnavailableError,
    ScopeDeniedError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.feature_flags import FeatureFlag
from tracecat.integrations.enums import MCPAuthType
from tracecat.integrations.service import IntegrationService
from tracecat.pagination import BaseCursorPaginator, CursorPaginationParams
from tracecat.registry.actions.schemas import RegistryActionType
from tracecat.registry.versions.schemas import (
    RegistryVersionManifest,
    RegistryVersionManifestAction,
)
from tracecat.storage.blob import ensure_bucket_exists
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate
from tracecat.tables.service import TablesService
from tracecat.workspace_sync.adapters.agent_preset import AgentPresetAdapter
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider
from tracecat.workspace_sync.schemas import AgentPresetResourceSpec, WorkspaceSpec
from tracecat.workspace_sync.service import WorkspaceSyncService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(scope="session", autouse=True)
def sync_minio_credentials(monkeysession: pytest.MonkeyPatch) -> None:
    """Ensure MinIO-backed skill tests use the active local credentials."""

    try:
        env = dotenv_values()
    except Exception:
        env = {}

    access_key = (
        env.get("AWS_ACCESS_KEY_ID")
        or env.get("MINIO_ROOT_USER")
        or os.environ.get("AWS_ACCESS_KEY_ID")
        or os.environ.get("MINIO_ROOT_USER")
        or "minio"
    )
    secret_key = (
        env.get("AWS_SECRET_ACCESS_KEY")
        or env.get("MINIO_ROOT_PASSWORD")
        or os.environ.get("AWS_SECRET_ACCESS_KEY")
        or os.environ.get("MINIO_ROOT_PASSWORD")
        or "password"
    )

    monkeysession.setenv("AWS_ACCESS_KEY_ID", access_key)
    monkeysession.setenv("AWS_SECRET_ACCESS_KEY", secret_key)


@pytest.fixture
async def agent_preset_service(
    session: AsyncSession, svc_role: Role
) -> AgentPresetService:
    """Create an agent preset service instance for testing."""
    return AgentPresetService(session=session, role=svc_role)


async def _create_stdio_mcp_integration(
    session: AsyncSession, workspace_id: uuid.UUID
) -> MCPIntegration:
    integration = MCPIntegration(
        workspace_id=workspace_id,
        name="Test stdio MCP",
        description="Synthetic stdio MCP integration",
        slug=f"test-stdio-mcp-{uuid.uuid4().hex}",
        server_type="stdio",
        auth_type=MCPAuthType.NONE,
        stdio_command="npx",
        stdio_args=["@tracecat/test-mcp-server"],
    )
    session.add(integration)
    await session.flush()
    await session.refresh(integration)
    return integration


@pytest.fixture
async def configure_minio_for_skills(
    minio_bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point skill storage at the test MinIO bucket."""

    monkeypatch.setattr(
        config,
        "TRACECAT__BLOB_STORAGE_ENDPOINT",
        f"http://localhost:{os.environ.get('MINIO_PORT', '9000')}",
        raising=False,
    )
    monkeypatch.setattr(
        config,
        "TRACECAT__BLOB_STORAGE_BUCKET_SKILLS",
        minio_bucket,
        raising=False,
    )
    monkeypatch.setenv("TRACECAT__BLOB_STORAGE_BUCKET_SKILLS", minio_bucket)
    monkeypatch.setenv(
        "AWS_ACCESS_KEY_ID",
        os.environ.get("AWS_ACCESS_KEY_ID", "minio"),
    )
    monkeypatch.setenv(
        "AWS_SECRET_ACCESS_KEY",
        os.environ.get("AWS_SECRET_ACCESS_KEY", "password"),
    )

    await ensure_bucket_exists(minio_bucket)


@pytest.fixture
async def registry_repository(
    session: AsyncSession, svc_workspace: Workspace
) -> RegistryRepository:
    """Create a test registry repository."""
    repo = RegistryRepository(
        organization_id=svc_workspace.organization_id,
        origin="test",
    )
    session.add(repo)
    await session.commit()
    await session.refresh(repo)
    return repo


@pytest.fixture
async def registry_actions(
    session: AsyncSession, registry_repository: RegistryRepository
) -> list[RegistryAction]:
    """Create test registry actions with associated index entries.

    This fixture creates RegistryAction entries along with:
    - A RegistryVersion with a manifest containing all actions
    - RegistryIndex entries for each action

    This ensures actions are discoverable via both direct queries and index lookups.
    """
    # Define test actions
    test_actions_data = [
        {
            "name": "test_action",
            "namespace": "tools.test",
            "description": "Test action",
            "type": "udf",
        },
        {
            "name": "another_action",
            "namespace": "tools.test",
            "description": "Another test action",
            "type": "udf",
        },
        {
            "name": "http_request",
            "namespace": "core",
            "description": "HTTP request action",
            "type": "template",
        },
    ]

    # Create RegistryAction entries
    actions = []
    for action_data in test_actions_data:
        action = RegistryAction(
            organization_id=registry_repository.organization_id,
            repository_id=registry_repository.id,
            name=action_data["name"],
            namespace=action_data["namespace"],
            description=action_data["description"],
            origin="test",
            type=action_data["type"],
            interface={},
            implementation={},
            options={},
        )
        session.add(action)
        actions.append(action)
    await session.flush()

    # Build manifest for the registry version
    manifest_actions = {}
    for action_data in test_actions_data:
        action_name = f"{action_data['namespace']}.{action_data['name']}"
        manifest_actions[action_name] = RegistryVersionManifestAction(
            namespace=action_data["namespace"],
            name=action_data["name"],
            action_type=cast(RegistryActionType, action_data["type"]),
            description=action_data["description"],
            interface={"expects": {}, "returns": {}},
            implementation={"type": action_data["type"]},
        )
    manifest = RegistryVersionManifest(actions=manifest_actions)

    # Create RegistryVersion with manifest
    version = RegistryVersion(
        organization_id=registry_repository.organization_id,
        repository_id=registry_repository.id,
        version="test-version",
        manifest=manifest.model_dump(mode="json"),
        tarball_uri="s3://test/test.tar.gz",
    )
    session.add(version)
    await session.flush()

    # Set current_version_id on the repository
    registry_repository.current_version_id = version.id
    await session.flush()

    # Create RegistryIndex entries for each action
    for action_data in test_actions_data:
        index_entry = RegistryIndex(
            organization_id=registry_repository.organization_id,
            registry_version_id=version.id,
            namespace=action_data["namespace"],
            name=action_data["name"],
            action_type=action_data["type"],
            description=action_data["description"],
            options={"include_in_schema": True},
        )
        session.add(index_entry)
    await session.commit()

    for action in actions:
        await session.refresh(action)
    return actions


@pytest.fixture
def agent_preset_create_params() -> AgentPresetCreate:
    """Sample agent preset creation parameters."""
    return AgentPresetCreate(
        name="Test Agent Preset",
        slug=None,  # Will be auto-generated
        description="A test agent preset",
        instructions="You are a helpful assistant.",
        model_name="gpt-4o-mini",
        model_provider="openai",
        base_url=None,
        output_type=None,
        actions=None,
        namespaces=None,
        tool_approvals=None,
        mcp_integrations=None,
        retries=3,
        reasoning_effort=ReasoningLevel.HIGH,
    )


@pytest.mark.anyio
class TestAgentPresetService:
    async def test_chat_visibility_is_opt_in_and_does_not_publish_versions(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        version_id = preset.current_version_id
        assert preset.use_in_chat is False
        assert (
            await agent_preset_service.build_preset_read(preset)
        ).use_in_chat is False
        assert await agent_preset_service.list_presets(use_in_chat=True) == []

        for enabled in (True, False):
            await agent_preset_service.update_preset(
                preset, AgentPresetUpdate(use_in_chat=enabled)
            )
            assert preset.use_in_chat is enabled
            assert preset.current_version_id == version_id
            visible_ids = {
                item.id
                for item in await agent_preset_service.list_presets(use_in_chat=True)
            }
            assert (preset.id in visible_ids) is enabled
            assert preset.id in {
                item.id for item in await agent_preset_service.list_presets()
            }
            assert await agent_preset_service.get_preset(preset.id) is preset
            read = await agent_preset_service.build_preset_list_reads([preset])
            assert read[0].use_in_chat is enabled
            assert (
                await agent_preset_service.build_preset_read(preset)
            ).use_in_chat is enabled

    async def test_chat_visibility_filter_excludes_deleted_and_other_workspace(
        self,
        session: AsyncSession,
        svc_workspace: Workspace,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        preset = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"use_in_chat": True})
        )
        deleted = AgentPreset(
            workspace_id=svc_workspace.id,
            name="Deleted agent",
            slug="deleted-agent",
            model_name="test-model",
            model_provider="openai",
            use_in_chat=True,
            deleted_at=datetime.now(UTC),
        )
        other_workspace = Workspace(
            name="Other workspace", organization_id=svc_workspace.organization_id
        )
        session.add(other_workspace)
        await session.flush()
        other_preset = AgentPreset(
            workspace_id=other_workspace.id,
            name="Other workspace agent",
            slug="other-workspace-agent",
            model_name="test-model",
            model_provider="openai",
            use_in_chat=True,
        )
        session.add_all([deleted, other_preset])
        await session.commit()
        assert {
            item.id
            for item in await agent_preset_service.list_presets(use_in_chat=True)
        } == {preset.id}

    async def test_chat_visibility_update_requires_agent_update_scope(
        self,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        read_only_service = AgentPresetService(
            session,
            role=svc_role.model_copy(update={"scopes": frozenset({"agent:read"})}),
        )
        with pytest.raises(ScopeDeniedError):
            await read_only_service.update_preset(
                preset, AgentPresetUpdate(use_in_chat=True)
            )
        await session.refresh(preset)
        assert preset.use_in_chat is False

    async def test_create_and_get_preset(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Test creating and retrieving an agent preset."""
        # Create preset
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        assert created_preset.name == agent_preset_create_params.name
        assert created_preset.slug == "test-agent-preset"  # Auto-slugified
        assert created_preset.description == agent_preset_create_params.description
        assert created_preset.model_name == agent_preset_create_params.model_name
        assert (
            created_preset.model_provider == agent_preset_create_params.model_provider
        )
        assert created_preset.reasoning_effort == ReasoningLevel.HIGH
        assert created_preset.enable_thinking is True
        assert created_preset.workspace_id == agent_preset_service.workspace_id

        # Retrieve by ID
        retrieved_preset = await agent_preset_service.get_preset(created_preset.id)
        assert retrieved_preset is not None
        assert retrieved_preset.id == created_preset.id
        assert retrieved_preset.name == agent_preset_create_params.name

        # Renaming is metadata-only and does not publish a new version.
        updated_preset = await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(name="Brand New Name", slug="brand-new-slug"),
        )
        assert updated_preset.name == "Brand New Name"
        assert updated_preset.slug == "brand-new-slug"
        versions = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )
        assert [version.version for version in versions.items] == [1]
        by_slug = await agent_preset_service.get_preset_by_slug("brand-new-slug")
        assert by_slug is not None
        assert by_slug.id == created_preset.id
        assert (
            await agent_preset_service.get_preset_by_slug("test-agent-preset") is None
        )

    async def test_create_preset_with_actions(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        registry_actions: list[RegistryAction],
    ) -> None:
        """Test creating a preset with validated actions."""
        # Use valid actions from registry
        agent_preset_create_params.actions = [
            "tools.test.test_action",
            "core.http_request",
        ]

        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        assert created_preset.actions == agent_preset_create_params.actions

    async def test_create_and_update_preset_reject_invalid_actions(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        registry_actions: list[RegistryAction],
    ) -> None:
        """Creating or updating a preset with unknown actions raises a validation error."""
        bad_params = agent_preset_create_params.model_copy(
            update={
                "actions": [
                    "tools.test.test_action",
                    "tools.nonexistent.action",
                    "another.invalid.action",
                ]
            }
        )
        with pytest.raises(
            TracecatValidationError, match="2 actions were not found in the registry"
        ):
            await agent_preset_service.create_preset(bad_params)

        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        with pytest.raises(
            TracecatValidationError, match="2 actions were not found in the registry"
        ):
            await agent_preset_service.update_preset(
                created_preset,
                AgentPresetUpdate(
                    actions=["tools.invalid.action", "another.bad.action"]
                ),
            )

    async def test_stdio_mcp_forces_and_repairs_internet_access(
        self,
        session: AsyncSession,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        stdio_mcp = await _create_stdio_mcp_integration(
            session, agent_preset_service.workspace_id
        )
        stdio_mcp_id = str(stdio_mcp.id)

        # Creating with stdio MCP forces internet access on.
        created = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "slug": "stdio-create",
                    "mcp_integrations": [stdio_mcp_id],
                    "enable_internet_access": False,
                }
            )
        )
        assert created.mcp_integrations == [stdio_mcp_id]
        assert created.enable_internet_access is True
        assert (
            await agent_preset_service.get_current_version_for_preset(created)
        ).enable_internet_access is True

        # Trying to turn internet access off keeps it on without publishing a new version.
        updated = await agent_preset_service.update_preset(
            created, AgentPresetUpdate(enable_internet_access=False)
        )
        versions = await agent_preset_service.list_versions(
            created.id, CursorPaginationParams(limit=10)
        )
        assert updated.enable_internet_access is True
        assert [v.version for v in versions.items] == [1]

        # Attaching stdio MCP on update forces internet access on, and later edits repair drift.
        other = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"slug": "stdio-update"})
        )
        attached = await agent_preset_service.update_preset(
            other,
            AgentPresetUpdate(
                mcp_integrations=[stdio_mcp_id], enable_internet_access=False
            ),
        )
        v2 = await agent_preset_service.get_current_version_for_preset(attached)
        assert attached.enable_internet_access is True
        assert v2.enable_internet_access is True and v2.version == 2

        attached.enable_internet_access = False
        v2.enable_internet_access = False
        session.add_all([attached, v2])
        await session.commit()
        await session.refresh(attached)

        renamed = await agent_preset_service.update_preset(
            attached, AgentPresetUpdate(name="Renamed preset")
        )
        v3 = await agent_preset_service.get_current_version_for_preset(renamed)
        assert renamed.name == "Renamed preset"
        assert renamed.enable_internet_access is True
        assert v3.enable_internet_access is True and v3.version == 3

    async def test_update_preset_unrelated_change_tolerates_dangling_mcp_integration(
        self,
        session: AsyncSession,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        stdio_mcp = await _create_stdio_mcp_integration(
            session,
            agent_preset_service.workspace_id,
        )
        stdio_mcp_id = str(stdio_mcp.id)
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "mcp_integrations": [stdio_mcp_id],
                    "enable_internet_access": False,
                }
            )
        )
        await session.delete(stdio_mcp)
        await session.flush()

        updated_preset = await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(name="Renamed preset"),
        )

        assert updated_preset.name == "Renamed preset"
        assert updated_preset.mcp_integrations == [stdio_mcp_id]

    async def test_create_preset_allows_custom_provider_without_base_url(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        agent_preset_create_params.model_provider = "custom-model-provider"
        agent_preset_create_params.model_name = "customer-alias"
        agent_preset_create_params.base_url = None

        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )

        assert created_preset.model_provider == "custom-model-provider"
        assert created_preset.model_name == "customer-alias"
        assert created_preset.base_url is None

    async def test_create_preset_rejects_disabled_catalog_id(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="gpt-4.1",
            model_metadata={},
        )
        session.add(catalog)
        await session.commit()

        params = agent_preset_create_params.model_copy(
            update={"catalog_id": catalog.id}
        )
        with pytest.raises(
            TracecatValidationError,
            match=f"Catalog entry {catalog.id} is not enabled for this workspace",
        ):
            await agent_preset_service.create_preset(params)

    async def test_create_preset_allows_enabled_inherited_catalog_id(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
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

        params = agent_preset_create_params.model_copy(
            update={
                "catalog_id": catalog.id,
                "model_name": catalog.model_name,
                "model_provider": catalog.model_provider,
            }
        )

        preset = await agent_preset_service.create_preset(params)

        assert preset.catalog_id == catalog.id
        assert preset.model_name == catalog.model_name
        assert preset.model_provider == catalog.model_provider

    async def test_create_preset_uses_catalog_model_fields_when_catalog_id_is_set(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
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

        params = agent_preset_create_params.model_copy(
            update={
                "catalog_id": catalog.id,
                "model_name": "claude-sonnet-4-5",
                "model_provider": "anthropic",
            }
        )

        preset = await agent_preset_service.create_preset(params)

        assert preset.catalog_id == catalog.id
        assert preset.model_name == catalog.model_name
        assert preset.model_provider == catalog.model_provider

    async def test_presets_allow_small_window_model_and_surface_advisory_warning(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        small = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="synthetic-small-window",
            model_metadata={"max_input_tokens": 32_768},
        )
        adequate = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="synthetic-adequate-window",
            model_metadata={"max_input_tokens": MIN_AGENT_CONTEXT_WINDOW_TOKENS},
        )
        unknown = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="synthetic-unknown-window",
            model_metadata={},
        )
        session.add_all([small, adequate, unknown])
        await session.flush()
        session.add_all(
            [
                AgentModelAccess(
                    organization_id=svc_organization.id,
                    workspace_id=None,
                    catalog_id=row.id,
                )
                for row in (small, adequate, unknown)
            ]
        )
        await session.commit()

        # Catalog read carries the same advisory warning for the model picker.
        small_catalog_read = AgentCatalogRead.model_validate(small)
        assert small_catalog_read.context_window_warning is not None
        assert small_catalog_read.context_window_warning.max_input_tokens == 32_768
        assert (
            small_catalog_read.context_window_warning.recommended_min_tokens
            == MIN_AGENT_CONTEXT_WINDOW_TOKENS
        )
        assert AgentCatalogRead.model_validate(adequate).context_window_warning is None
        assert AgentCatalogRead.model_validate(unknown).context_window_warning is None

        # Create on a 32k model succeeds and surfaces the warning on read.
        created = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"catalog_id": small.id})
        )
        created_read = await agent_preset_service.build_preset_read(created)
        assert created_read.context_window_warning is not None
        assert created_read.context_window_warning.max_input_tokens == 32_768
        assert (
            created_read.context_window_warning.recommended_min_tokens
            == MIN_AGENT_CONTEXT_WINDOW_TOKENS
        )
        assert "32,768" in created_read.context_window_warning.message
        assert "64,000" in created_read.context_window_warning.message

        # Switching to an adequate model clears the warning.
        updated_adequate = await agent_preset_service.update_preset(
            created, AgentPresetUpdate(catalog_id=adequate.id)
        )
        assert (
            await agent_preset_service.build_preset_read(updated_adequate)
        ).context_window_warning is None

        # Switching to an unknown-window model carries no warning.
        updated_unknown = await agent_preset_service.update_preset(
            created, AgentPresetUpdate(catalog_id=unknown.id)
        )
        assert (
            await agent_preset_service.build_preset_read(updated_unknown)
        ).context_window_warning is None

        # Switching back to the 32k model succeeds and restores the warning.
        updated_small = await agent_preset_service.update_preset(
            created, AgentPresetUpdate(catalog_id=small.id)
        )
        updated_small_read = await agent_preset_service.build_preset_read(updated_small)
        assert updated_small_read.context_window_warning is not None
        assert updated_small_read.context_window_warning.max_input_tokens == 32_768

        # Legacy provider+name selection also succeeds and carries the warning.
        legacy_small = await agent_preset_service.update_preset(
            created,
            AgentPresetUpdate(
                catalog_id=None,
                model_provider="openai",
                model_name="synthetic-small-window",
            ),
        )
        legacy_small_read = await agent_preset_service.build_preset_read(legacy_small)
        assert legacy_small_read.context_window_warning is not None
        assert legacy_small_read.context_window_warning.max_input_tokens == 32_768

    async def test_build_version_read_includes_catalog_id(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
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

        preset = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"catalog_id": catalog.id})
        )
        version = await agent_preset_service.get_current_version_for_preset(preset)

        assert version.catalog_id == catalog.id

        version_read = await agent_preset_service.build_version_read(version)

        assert version_read.catalog_id == catalog.id

    async def test_resolve_agent_preset_config_preserves_version_model_fields(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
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

        params = agent_preset_create_params.model_copy(
            update={"catalog_id": catalog.id}
        )
        preset = await agent_preset_service.create_preset(params)
        version = (
            await session.execute(
                select(AgentPresetVersion).where(
                    AgentPresetVersion.id == preset.current_version_id
                )
            )
        ).scalar_one()
        version.model_name = "claude-sonnet-4-5"
        version.model_provider = "anthropic"
        session.add(version)
        await session.commit()

        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=preset.id
        )

        assert config.catalog_id == catalog.id
        assert config.model_name == "claude-sonnet-4-5"
        assert config.model_provider == "anthropic"

    async def test_resolve_agent_preset_config_runs_disabled_retired_model_on_replacement(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        retired = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="gpt-5.1-codex-max",
            model_metadata={},
        )
        replacement = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="gpt-5.6-sol",
            model_metadata={},
        )
        session.add_all([retired, replacement])
        await session.flush()
        retired_access = AgentModelAccess(
            organization_id=svc_organization.id,
            workspace_id=None,
            catalog_id=retired.id,
        )
        session.add_all(
            [
                retired_access,
                AgentModelAccess(
                    organization_id=svc_organization.id,
                    workspace_id=None,
                    catalog_id=replacement.id,
                ),
            ]
        )
        session.add(
            OrganizationSetting(
                organization_id=svc_organization.id,
                key="agent_auto_migrate_retired_models",
                value=orjson.dumps(True),
                value_type="json",
                is_encrypted=False,
            )
        )
        await session.commit()
        preset = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"catalog_id": retired.id})
        )
        # The provider retires the model and an admin disables it afterwards.
        retired.model_metadata = {
            "lifecycle": {"retires_on": "2000-01-01", "replacement": "gpt-5.6-sol"}
        }
        await session.delete(retired_access)
        await session.commit()

        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=preset.id
        )

        assert (config.model_name, config.catalog_id) == (
            "gpt-5.6-sol",
            replacement.id,
        )
        stored = await agent_preset_service.get_preset(preset.id)
        assert stored is not None
        assert (stored.model_name, stored.catalog_id) == (
            "gpt-5.1-codex-max",
            retired.id,
        )

    async def test_update_preset_rejects_catalog_id_excluded_by_workspace_override(
        self,
        session: AsyncSession,
        svc_organization: Organization,
        svc_workspace: Workspace,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        inherited_catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="openai",
            model_name="gpt-4.1",
            model_metadata={},
        )
        workspace_catalog = AgentCatalog(
            organization_id=None,
            custom_provider_id=None,
            model_provider="anthropic",
            model_name="claude-sonnet-4-5",
            model_metadata={},
        )
        session.add_all([inherited_catalog, workspace_catalog])
        await session.flush()
        session.add_all(
            [
                AgentModelAccess(
                    organization_id=svc_organization.id,
                    workspace_id=None,
                    catalog_id=inherited_catalog.id,
                ),
                AgentModelAccess(
                    organization_id=svc_organization.id,
                    workspace_id=None,
                    catalog_id=workspace_catalog.id,
                ),
                # The workspace subset narrows the org set to one model.
                AgentModelAccess(
                    organization_id=svc_organization.id,
                    workspace_id=svc_workspace.id,
                    catalog_id=workspace_catalog.id,
                ),
            ]
        )
        await session.commit()
        preset = await agent_preset_service.create_preset(agent_preset_create_params)

        with pytest.raises(
            TracecatValidationError,
            match=(
                f"Catalog entry {inherited_catalog.id} is not enabled "
                "for this workspace"
            ),
        ):
            await agent_preset_service.update_preset(
                preset,
                AgentPresetUpdate(catalog_id=inherited_catalog.id),
            )

        updated = await agent_preset_service.update_preset(
            preset,
            AgentPresetUpdate(catalog_id=workspace_catalog.id),
        )
        assert updated.catalog_id == workspace_catalog.id
        assert updated.model_name == workspace_catalog.model_name
        assert updated.model_provider == workspace_catalog.model_provider

        updated = await agent_preset_service.update_preset(
            updated,
            AgentPresetUpdate(
                model_name="gpt-4.1",
                model_provider="openai",
            ),
        )
        assert updated.catalog_id == workspace_catalog.id
        assert updated.model_name == workspace_catalog.model_name
        assert updated.model_provider == workspace_catalog.model_provider

    async def test_preset_crud_without_agent_addons_ignores_folder_and_tags(
        self,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_create_params: AgentPresetCreate,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Existing folder/tag assignments must not block ungated preset CRUD."""
        assert svc_role.workspace_id is not None
        service = AgentPresetService(session=session, role=svc_role)
        monkeypatch.setattr(service, "has_entitlement", AsyncMock(return_value=False))

        preset = await service.create_preset(agent_preset_create_params)

        folder = AgentFolder(
            name="legacy", path="/legacy/", workspace_id=svc_role.workspace_id
        )
        tag = AgentTag(name="legacy", ref="legacy", workspace_id=svc_role.workspace_id)
        session.add_all([folder, tag])
        await session.flush()
        preset.folder_id = folder.id
        session.add(AgentTagLink(preset_id=preset.id, tag_id=tag.id))
        await session.flush()
        await session.refresh(preset, attribute_names=["folder_id", "tags"])
        assert len(preset.tags) == 1

        listed = await service.list_presets()
        assert preset.id in {item.id for item in listed}

        fetched = await service.get_preset(preset.id)
        assert fetched is not None
        assert fetched.folder_id == folder.id

        updated = await service.update_preset(
            fetched, AgentPresetUpdate(name="Renamed without add-ons")
        )
        assert updated.name == "Renamed without add-ons"

        duplicate_params = agent_preset_create_params.model_copy(deep=True)
        duplicate_params.name = "Duplicated without add-ons"
        duplicated = await service.create_preset(duplicate_params)
        await session.refresh(duplicated, attribute_names=["folder_id", "tags"])
        assert duplicated.folder_id is None
        assert duplicated.tags == []

    @pytest.mark.parametrize(
        ("update", "expected"),
        [
            ({"reasoning_effort": "off"}, ReasoningLevel.OFF),
            ({"reasoning_effort": "max"}, ReasoningLevel.MAX),
            # An explicit null runs the model's default level.
            ({"reasoning_effort": None}, None),
            # Older callers still send the deprecated flag.
            ({"enable_thinking": False}, ReasoningLevel.OFF),
        ],
        ids=["off", "max", "model-default", "legacy-flag"],
    )
    async def test_update_preset_reasoning_effort_creates_new_version(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        update: dict[str, object],
        expected: ReasoningLevel | None,
    ) -> None:
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )

        updated_preset = await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate.model_validate(update),
        )

        assert updated_preset.reasoning_effort == expected
        # Older app versions read the flag during the rollout.
        assert updated_preset.enable_thinking is (expected != ReasoningLevel.OFF)
        versions = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )
        assert [version.version for version in versions.items] == [2, 1]
        latest_version = await agent_preset_service.get_version(versions.items[0].id)
        assert latest_version is not None
        assert latest_version.reasoning_effort == expected
        assert latest_version.enable_thinking is (expected != ReasoningLevel.OFF)
        preset_read = await agent_preset_service.build_preset_read(updated_preset)
        version_read = await agent_preset_service.build_version_read(latest_version)
        assert preset_read.reasoning_effort == expected
        assert version_read.reasoning_effort == expected
        # Readers written before reasoning_effort still get the flag.
        assert version_read.model_dump()["enable_thinking"] is (
            expected != ReasoningLevel.OFF
        )

    async def test_create_preset_defaults_to_model_reasoning_level(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        params = agent_preset_create_params.model_copy(
            update={"reasoning_effort": None}
        )

        preset = await agent_preset_service.create_preset(params)
        await agent_preset_service.session.refresh(preset)

        assert preset.reasoning_effort is None
        # Older app versions read the flag during the rollout.
        assert preset.enable_thinking is True

    @pytest.mark.parametrize(
        ("current", "expected"),
        [
            (ReasoningLevel.HIGH, ReasoningLevel.HIGH),
            (ReasoningLevel.OFF, ReasoningLevel.HIGH),
            (None, None),
        ],
        ids=["keeps-level", "turns-on", "keeps-model-default"],
    )
    async def test_update_preset_legacy_thinking_on_keeps_current_level(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        current: ReasoningLevel | None,
        expected: ReasoningLevel | None,
    ) -> None:
        agent_preset_create_params.reasoning_effort = current
        preset = await agent_preset_service.create_preset(agent_preset_create_params)

        # Builders loaded before reasoning_effort send the flag on every save.
        updated = await agent_preset_service.update_preset(
            preset,
            AgentPresetUpdate.model_validate(
                {"enable_thinking": True, "description": "Edited"}
            ),
        )

        assert updated.reasoning_effort == expected
        assert updated.description == "Edited"

    async def test_preset_saved_without_a_reasoning_level_reads_as_model_default(
        self,
        session: AsyncSession,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        agent_preset_create_params.reasoning_effort = ReasoningLevel.OFF
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        preset_id = preset.id
        version_id = preset.current_version_id
        for table, row_id in (
            ("agent_preset", preset_id),
            ("agent_preset_version", version_id),
        ):
            await session.execute(
                sa.text(f"UPDATE {table} SET reasoning_effort = NULL WHERE id = :id"),
                {"id": row_id},
            )
            assert (
                await session.scalar(
                    sa.text(f"SELECT reasoning_effort FROM {table} WHERE id = :id"),
                    {"id": row_id},
                )
                is None
            )
        session.expire_all()

        preset = await agent_preset_service.get_preset(preset_id)
        assert preset is not None
        version = await agent_preset_service.get_version(version_id)
        assert version is not None
        preset_read = await agent_preset_service.build_preset_read(preset)
        version_read = await agent_preset_service.build_version_read(version)
        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=preset_id
        )
        assert preset_read.reasoning_effort is None
        assert version_read.reasoning_effort is None
        assert config.reasoning_effort is None

        # Publishing a new version copies the head's level.
        updated = await agent_preset_service.update_preset(
            preset, AgentPresetUpdate(description="Edited")
        )
        assert updated.reasoning_effort is None

    @pytest.mark.parametrize("enabled", [None, False])
    async def test_publishing_existing_head_normalizes_enabled(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        enabled: bool | None,
    ) -> None:
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        # Simulate persisted JSON from before the deprecated field default.
        preset.agents = (
            {"subagents": []}
            if enabled is None
            else {"subagents": [], "enabled": enabled}
        )
        await agent_preset_service.session.commit()

        updated = await agent_preset_service.update_preset(
            preset, AgentPresetUpdate(instructions="Updated instructions")
        )
        version = await agent_preset_service.get_current_version_for_preset(updated)
        assert updated.agents["enabled"] is True
        assert version.agents["enabled"] is True

    async def test_create_preset_creates_initial_version(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Creating a preset also creates and points to version 1."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )

        assert created_preset.current_version_id is not None
        current_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        versions = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )

        assert current_version.id == created_preset.current_version_id
        assert current_version.version == 1
        assert [version.version for version in versions.items] == [1]

    async def test_update_preset_execution_fields_create_new_version(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Changing executable fields creates a new immutable version."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        version_1 = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        updated_preset = await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="Updated instructions", retries=7),
        )
        versions = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )

        assert updated_preset.current_version_id is not None
        assert updated_preset.current_version_id != version_1.id
        assert [version.version for version in versions.items] == [2, 1]
        assert versions.items[0].id == updated_preset.current_version_id

    async def test_list_versions_returns_cursor_paginated_versions(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="Version 2"),
        )
        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="Version 3"),
        )

        page_1 = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=2),
        )

        assert [version.version for version in page_1.items] == [3, 2]
        assert page_1.has_more is True
        assert page_1.next_cursor is not None

        page_2 = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=2, cursor=page_1.next_cursor),
        )

        assert [version.version for version in page_2.items] == [1]
        assert page_2.has_more is False

    async def test_list_versions_allows_no_attached_subagents(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Version list metadata includes version-specific subagent eligibility."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "agents": AgentSubagentsConfig.model_validate({"subagents": []})
                }
            )
        )

        versions = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )

        assert len(versions.items) == 1
        version = versions.items[0]
        assert version.capabilities == []
        assert version.subagent_eligibility.eligible is True
        assert version.subagent_eligibility.reasons == []
        assert version.subagent_eligibility.message is None

    async def test_list_versions_rejects_invalid_cursor(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        invalid_uuid_cursor = BaseCursorPaginator.encode_cursor(
            "not-a-uuid",
            sort_column="version",
            sort_value=1,
        )

        for cursor in ("invalid-base64!", invalid_uuid_cursor):
            with pytest.raises(
                TracecatValidationError,
                match="Invalid cursor for agent preset versions",
            ):
                await agent_preset_service.list_versions(
                    created_preset.id,
                    CursorPaginationParams(limit=2, cursor=cursor),
                )

    async def test_update_preset_concurrently_allocates_unique_versions(
        self,
        agent_preset_create_params: AgentPresetCreate,
        svc_role: Role,
    ) -> None:
        role = svc_role.model_copy(update={"workspace_id": uuid.uuid4()}, deep=True)
        concurrent_engine = create_async_engine(TEST_DB_CONFIG.test_url)
        session_factory = async_sessionmaker(
            bind=concurrent_engine,
            expire_on_commit=False,
        )

        try:
            async with session_factory() as seed_session:
                workspace = await seed_session.scalar(
                    select(Workspace).where(Workspace.id == role.workspace_id)
                )
                if workspace is None:
                    seed_session.add(
                        Workspace(
                            id=role.workspace_id,
                            name="test-workspace",
                            organization_id=role.organization_id,
                        )
                    )
                    await seed_session.commit()

                seed_service = AgentPresetService(
                    session=seed_session,
                    role=role.model_copy(deep=True),
                )
                created_preset = await seed_service.create_preset(
                    agent_preset_create_params
                )
                await seed_session.commit()

            async def update_preset(index: int) -> str:
                async with session_factory() as concurrent_session:
                    service = AgentPresetService(
                        session=concurrent_session,
                        role=role.model_copy(deep=True),
                    )
                    preset = await service.get_preset(created_preset.id)
                    assert preset is not None
                    updated = await service.update_preset(
                        preset,
                        AgentPresetUpdate(
                            instructions=f"Concurrent instructions {index}",
                        ),
                    )
                    return cast(str, updated.instructions)

            updated_instructions = await asyncio.gather(
                update_preset(1),
                update_preset(2),
            )

            assert sorted(updated_instructions) == [
                "Concurrent instructions 1",
                "Concurrent instructions 2",
            ]

            async with session_factory() as verification_session:
                versions = (
                    (
                        await verification_session.execute(
                            select(AgentPresetVersion.version)
                            .where(AgentPresetVersion.preset_id == created_preset.id)
                            .order_by(AgentPresetVersion.version.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                preset = await verification_session.scalar(
                    select(AgentPreset).where(AgentPreset.id == created_preset.id)
                )

            assert versions == [1, 2, 3]
            assert preset is not None
            assert preset.current_version_id is not None
        finally:
            await concurrent_engine.dispose()

    @pytest.mark.parametrize("delete_replacement", [False, True])
    async def test_non_skill_update_preserves_concurrent_skill_replacement(
        self,
        delete_replacement: bool,
        configure_minio_for_skills,
        agent_preset_create_params: AgentPresetCreate,
        svc_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A stale PATCH publishes the binding membership serialized ahead of it."""

        role = svc_role.model_copy(update={"workspace_id": uuid.uuid4()}, deep=True)
        concurrent_engine = create_async_engine(TEST_DB_CONFIG.test_url)
        session_factory = async_sessionmaker(
            bind=concurrent_engine,
            expire_on_commit=False,
        )

        try:
            async with session_factory() as seed_session:
                seed_session.add(
                    Workspace(
                        id=role.workspace_id,
                        name="binding-race-workspace",
                        organization_id=role.organization_id,
                    )
                )
                await seed_session.commit()
                skill_service = SkillService(seed_session, role=role)
                skill_a = await skill_service.create_skill(SkillCreate(name="skill-a"))
                await skill_service.publish_skill(skill_a.id)
                skill_b = await skill_service.create_skill(SkillCreate(name="skill-b"))
                await skill_service.publish_skill(skill_b.id)
                seed_service = AgentPresetService(seed_session, role=role)
                preset = await seed_service.create_preset(
                    agent_preset_create_params.model_copy(
                        update={
                            "name": "Binding race preset",
                            "slug": "binding-race-preset",
                            "skills": [
                                AgentPresetSkillBindingBase(skill_id=skill_a.id)
                            ],
                        }
                    )
                )

            observed_stale_membership = asyncio.Event()
            replacement_committed = asyncio.Event()
            replacement_read = asyncio.Event()
            deletion_done = asyncio.Event()

            async def update_instructions() -> None:
                async with session_factory() as update_session:
                    service = AgentPresetService(update_session, role=role)
                    loaded = await service.get_preset(preset.id)
                    assert loaded is not None
                    original_resolve = service._current_skill_binding_specs
                    first_call = True
                    original_membership = service._get_head_skill_binding_specs

                    async def pause_after_replacement_read(
                        preset_id: uuid.UUID,
                    ) -> list[SkillBindingSpec]:
                        bindings = await original_membership(preset_id)
                        if (
                            delete_replacement
                            and not replacement_read.is_set()
                            and any(
                                binding.skill_id == skill_b.id for binding in bindings
                            )
                        ):
                            replacement_read.set()
                            await deletion_done.wait()
                        return bindings

                    monkeypatch.setattr(
                        service,
                        "_get_head_skill_binding_specs",
                        pause_after_replacement_read,
                    )

                    async def pause_after_membership_read(
                        skill_ids: Sequence[uuid.UUID], **kwargs: Any
                    ) -> list[SkillBindingSpec]:
                        nonlocal first_call
                        if first_call:
                            first_call = False
                            observed_stale_membership.set()
                            await replacement_committed.wait()
                        return await original_resolve(skill_ids, **kwargs)

                    monkeypatch.setattr(
                        service,
                        "_current_skill_binding_specs",
                        pause_after_membership_read,
                    )
                    await service.update_preset(
                        loaded,
                        AgentPresetUpdate(instructions="Keep the replacement"),
                    )

            async def replace_skill() -> None:
                await observed_stale_membership.wait()
                try:
                    async with session_factory() as replace_session:
                        service = AgentPresetService(replace_session, role=role)
                        loaded = await service.get_preset(preset.id)
                        assert loaded is not None
                        await service.update_preset(
                            loaded,
                            AgentPresetUpdate(
                                skills=[
                                    AgentPresetSkillBindingBase(skill_id=skill_b.id)
                                ]
                            ),
                        )
                finally:
                    replacement_committed.set()

            async def delete_new_skill() -> None:
                if not delete_replacement:
                    return
                await replacement_read.wait()
                try:
                    async with session_factory() as delete_session:
                        service = SkillService(delete_session, role=role)
                        await service.archive_skill(skill_b.id)
                finally:
                    deletion_done.set()

            await asyncio.wait_for(
                asyncio.gather(
                    update_instructions(), replace_skill(), delete_new_skill()
                ),
                timeout=20,
            )

            async with session_factory() as verification_session:
                current = await verification_session.scalar(
                    select(AgentPreset).where(AgentPreset.id == preset.id)
                )
                head_skill_id = await verification_session.scalar(
                    select(AgentPresetSkill.skill_id).where(
                        AgentPresetSkill.preset_id == preset.id
                    )
                )
                latest_version_id = await verification_session.scalar(
                    select(AgentPresetVersion.id)
                    .where(AgentPresetVersion.preset_id == preset.id)
                    .order_by(AgentPresetVersion.version.desc())
                    .limit(1)
                )
                version_skill_id = await verification_session.scalar(
                    select(AgentPresetVersionSkill.skill_id).where(
                        AgentPresetVersionSkill.preset_version_id == latest_version_id
                    )
                )

            assert current is not None
            assert current.instructions == "Keep the replacement"
            expected_skill_id = None if delete_replacement else skill_b.id
            assert head_skill_id == expected_skill_id
            assert version_skill_id == expected_skill_id
            if delete_replacement:
                async with session_factory() as check_session:
                    assert (
                        await check_session.scalar(
                            select(sa.func.count())
                            .select_from(AgentPresetVersionSkill)
                            .where(
                                AgentPresetVersionSkill.skill_id == skill_b.id,
                            )
                        )
                        == 0
                    )
        finally:
            await concurrent_engine.dispose()

    async def test_parent_update_and_child_delete_do_not_deadlock(
        self,
        agent_preset_create_params: AgentPresetCreate,
        svc_role: Role,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Concurrent topology mutations lock parent and child in one UUID order."""

        role = svc_role.model_copy(update={"workspace_id": uuid.uuid4()}, deep=True)
        concurrent_engine = create_async_engine(TEST_DB_CONFIG.test_url)
        session_factory = async_sessionmaker(
            bind=concurrent_engine,
            expire_on_commit=False,
        )

        try:
            async with session_factory() as seed_session:
                seed_session.add(
                    Workspace(
                        id=role.workspace_id,
                        name="topology-lock-workspace",
                        organization_id=role.organization_id,
                    )
                )
                await seed_session.commit()
                seed_service = AgentPresetService(seed_session, role=role)
                child = await seed_service.create_preset(
                    agent_preset_create_params.model_copy(
                        update={"name": "Lock child", "slug": "lock-child"}
                    )
                )
                parent = await seed_service.create_preset(
                    agent_preset_create_params.model_copy(
                        update={
                            "name": "Lock parent",
                            "slug": "lock-parent",
                            "agents": AgentSubagentsConfig.model_validate(
                                {
                                    "subagents": [{"preset": child.slug}],
                                }
                            ),
                        }
                    )
                )

            ready = asyncio.Event()
            ready_count = 0

            async def wait_for_competing_lock() -> None:
                nonlocal ready_count
                ready_count += 1
                if ready_count == 2:
                    ready.set()
                await ready.wait()

            async def update_parent() -> None:
                async with session_factory() as update_session:
                    service = AgentPresetService(update_session, role=role)
                    loaded_parent = await service.get_preset(parent.id)
                    assert loaded_parent is not None
                    original_lock = service._lock_preset_update_dependencies

                    async def synchronized_lock(
                        preset_id: uuid.UUID,
                        agents: AgentSubagentsConfig | dict[str, Any] | None,
                    ) -> None:
                        await wait_for_competing_lock()
                        await original_lock(preset_id, agents)

                    monkeypatch.setattr(
                        service,
                        "_lock_preset_update_dependencies",
                        synchronized_lock,
                    )
                    try:
                        await service.update_preset(
                            loaded_parent,
                            AgentPresetUpdate(
                                instructions="Concurrent parent update",
                                agents=AgentSubagentsConfig.model_validate(
                                    {
                                        "subagents": [{"preset": child.slug}],
                                    }
                                ),
                            ),
                        )
                    except (TracecatNotFoundError, TracecatValidationError):
                        await update_session.rollback()

            async def delete_child() -> None:
                async with session_factory() as delete_session:
                    service = AgentPresetService(delete_session, role=role)
                    loaded_child = await service.get_preset(child.id)
                    assert loaded_child is not None
                    original_lock = service._lock_preset_row

                    async def synchronized_lock(
                        preset_id: uuid.UUID,
                    ) -> None:
                        await wait_for_competing_lock()
                        await original_lock(preset_id)

                    monkeypatch.setattr(
                        service,
                        "_lock_preset_row",
                        synchronized_lock,
                    )
                    await service.delete_preset(loaded_child)

            await asyncio.wait_for(
                asyncio.gather(update_parent(), delete_child()),
                timeout=10,
            )

            async with session_factory() as verification_session:
                verification_service = AgentPresetService(
                    verification_session,
                    role=role,
                )
                assert await verification_service.get_preset(child.id) is None
                refreshed_parent = await verification_service.get_preset(parent.id)
                assert refreshed_parent is not None
                assert (
                    len(
                        AgentSubagentsConfig.model_validate(
                            refreshed_parent.agents
                        ).subagents
                    )
                    == 0
                )
        finally:
            await concurrent_engine.dispose()

    async def test_compare_versions_returns_structured_diff(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        registry_actions: list[RegistryAction],
    ) -> None:
        """Version compare exposes prompt, scalar, list, and approval changes."""
        agent_preset_create_params.actions = ["tools.test.test_action"]
        agent_preset_create_params.tool_approvals = {"tools.test.test_action": False}

        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        version_1 = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(
                instructions="Updated instructions",
                actions=["tools.test.another_action", "core.http_request"],
                tool_approvals={"tools.test.another_action": True},
                retries=9,
            ),
        )
        version_2 = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        diff = await agent_preset_service.compare_versions(version_1, version_2)

        assert diff.instructions_changed is True
        assert diff.base_instructions == agent_preset_create_params.instructions
        assert diff.compare_instructions == "Updated instructions"
        assert any(
            change.field == "retries"
            and change.old_value == 3
            and change.new_value == 9
            for change in diff.scalar_changes
        )
        assert any(
            change.field == "actions"
            and change.added == ["core.http_request", "tools.test.another_action"]
            and change.removed == ["tools.test.test_action"]
            for change in diff.list_changes
        )
        assert any(
            change.tool == "tools.test.another_action"
            and change.old_value is None
            and change.new_value is True
            for change in diff.tool_approval_changes
        )

    async def test_preset_version_snapshots_exact_skill_versions(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Preset versions snapshot exact skill versions at creation time."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="triage-skill")
        )
        skill_version = await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Skill preset",
                description="Preset with a skill",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            )
        )
        current_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        version_read = await agent_preset_service.build_version_read(current_version)

        assert len(version_read.skills) == 1
        assert version_read.skills[0].skill_version_id == skill_version.id
        assert version_read.skills[0].skill_version == 1

    async def test_exact_skill_resolution_rejects_mismatched_version_owner(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Exact-version resolution cannot cross from one Skill to another."""

        skill_service = SkillService(session=session, role=svc_role)
        bound_skill = await skill_service.create_skill(SkillCreate(name="bound-skill"))
        await skill_service.publish_skill(bound_skill.id)
        other_skill = await skill_service.create_skill(SkillCreate(name="other-skill"))
        other_version = await skill_service.publish_skill(other_skill.id)

        preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Corrupt exact-version preset",
                instructions="Use the bound skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=bound_skill.id)],
            )
        )
        preset_version = await agent_preset_service.get_current_version_for_preset(
            preset
        )
        version_binding = await session.scalar(
            select(AgentPresetVersionSkill).where(
                AgentPresetVersionSkill.workspace_id
                == agent_preset_service.workspace_id,
                AgentPresetVersionSkill.preset_version_id == preset_version.id,
            )
        )
        assert version_binding is not None
        session.add(
            SkillVersionTool(
                workspace_id=svc_role.workspace_id,
                skill_version_id=other_version.id,
                tool_id="tools.synthetic.read",
            )
        )
        version_binding.skill_version_id = other_version.id
        await session.flush()

        resolved = await agent_preset_service.skills.get_resolved_skill_refs_for_preset_version(
            preset_version.id
        )

        assert resolved == []
        policy = await agent_preset_service.resolve_preset_tool_policy(
            preset_version, use_latest_skill_versions=False
        )
        assert "tools.synthetic.read" not in policy.actions

        # A malformed current-version pointer must not leak grants into head reads.
        skill_row = await session.scalar(
            select(Skill).where(Skill.id == bound_skill.id)
        )
        assert skill_row is not None
        skill_row.current_version_id = other_version.id
        await session.flush()
        policies = await agent_preset_service.resolve_tool_policies([preset])
        assert "tools.synthetic.read" not in policies[preset.id].actions
        latest_policy = await agent_preset_service.resolve_preset_tool_policy(
            preset_version, use_latest_skill_versions=True
        )
        assert "tools.synthetic.read" not in latest_policy.actions

    async def test_skill_binding_resolves_to_current_published_version(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Create and update store the current Skill version; legacy version fields are ignored."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="ignore-stale-version")
        )
        stale_version = await skill_service.publish_skill(created_skill.id)
        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="references/current.md",
                        content="Current published version",
                    )
                ],
            ),
        )
        current_published_version = await skill_service.publish_skill(created_skill.id)

        binding = AgentPresetSkillBindingBase.model_validate(
            {
                "skill_id": str(created_skill.id),
                "skill_version_id": str(stale_version.id),
            }
        )
        assert binding.model_dump(mode="json") == {"skill_id": str(created_skill.id)}

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Ignore stale version preset",
                instructions="Use the current Skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[binding],
            )
        )
        current_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        head_bindings = await agent_preset_service._list_head_skill_bindings(
            created_preset.id
        )
        version_read = await agent_preset_service.build_version_read(current_version)

        assert head_bindings[0].skill_version_id == current_published_version.id
        assert version_read.skills[0].skill_version_id == current_published_version.id
        assert current_published_version.id != stale_version.id

        unbound_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Skill-only update preset",
                instructions="No skills yet",
                model_name="gpt-4o-mini",
                model_provider="openai",
            )
        )
        await agent_preset_service.update_preset(
            unbound_preset,
            AgentPresetUpdate(
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)]
            ),
        )
        updated_version = await agent_preset_service.get_current_version_for_preset(
            unbound_preset
        )
        head_bindings = await agent_preset_service._list_head_skill_bindings(
            unbound_preset.id
        )
        version_read = await agent_preset_service.build_version_read(updated_version)

        assert head_bindings[0].skill_version_id == current_published_version.id
        assert version_read.skills[0].skill_version_id == current_published_version.id

    async def test_create_preset_rejects_unpublished_skill_binding(
        self,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Authoring rejects binding a Skill with no published version."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="unpublished-binding")
        )

        with pytest.raises(TracecatValidationError) as exc_info:
            await agent_preset_service.create_preset(
                AgentPresetCreate(
                    name="Unpublished skill preset",
                    instructions="Use the selected skill",
                    model_name="gpt-4o-mini",
                    model_provider="openai",
                    skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
                )
            )

        detail = exc_info.value.detail
        assert detail is not None
        assert detail["code"] == "skill_not_published"
        assert detail["skill_id"] == str(created_skill.id)

    async def test_create_preset_rejects_duplicate_skill_binding(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Create and update reject a duplicate binding instead of deduping it."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="duplicate-create-binding")
        )
        await skill_service.publish_skill(created_skill.id)

        with pytest.raises(TracecatValidationError) as exc_info:
            await agent_preset_service.create_preset(
                AgentPresetCreate(
                    name="Duplicate skill create preset",
                    instructions="Use the selected skill",
                    model_name="gpt-4o-mini",
                    model_provider="openai",
                    skills=[
                        AgentPresetSkillBindingBase(skill_id=created_skill.id),
                        AgentPresetSkillBindingBase(skill_id=created_skill.id),
                    ],
                )
            )

        detail = exc_info.value.detail
        assert detail is not None
        assert detail["code"] == "duplicate_skill_binding"

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Duplicate skill update preset",
                instructions="No skills yet",
                model_name="gpt-4o-mini",
                model_provider="openai",
            )
        )

        with pytest.raises(TracecatValidationError) as exc_info:
            await agent_preset_service.update_preset(
                created_preset,
                AgentPresetUpdate(
                    skills=[
                        AgentPresetSkillBindingBase(skill_id=created_skill.id),
                        AgentPresetSkillBindingBase(skill_id=created_skill.id),
                    ]
                ),
            )

        detail = exc_info.value.detail
        assert detail is not None
        assert detail["code"] == "duplicate_skill_binding"
        assert (
            await agent_preset_service._list_head_skill_bindings(created_preset.id)
            == []
        )

    async def test_resolve_config_uses_latest_skill_versions(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Fresh execution resolves skills by current version."""
        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="latest-skill-v1")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Latest skill preset",
                description="Preset that follows skill current versions",
                instructions="Use the selected skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )

        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="SKILL.md",
                        content=(
                            "---\nname: latest-skill-v2\n---\n\n# latest-skill-v2\n"
                        ),
                        content_type="text/markdown; charset=utf-8",
                    )
                ],
            ),
        )
        skill_version_two = await skill_service.publish_skill(created_skill.id)

        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=created_preset.id
        )

        assert config.resolved_skills is not None
        assert len(config.resolved_skills) == 1
        resolved_skill = config.resolved_skills[0]
        assert resolved_skill.skill_version_id == skill_version_two.id
        assert resolved_skill.skill_name == "latest-skill-v2"

    async def test_resolve_config_with_skills_never_reads_pack_when_flag_off(
        self,
        configure_minio_for_skills,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Package installs may not ship the pack; flag-off runs must not need it."""
        monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
        monkeypatch.setattr(
            config, "TRACECAT__CONTENT_PACK_DIR", str(tmp_path / "missing")
        )
        load_manifest.cache_clear()
        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="flag-off-skill")
        )
        await skill_service.publish_skill(created_skill.id)
        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Flag off preset",
                instructions="Use the selected skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            )
        )

        try:
            resolved = await agent_preset_service.resolve_agent_preset_config(
                preset_id=created_preset.id
            )
        finally:
            load_manifest.cache_clear()

        assert resolved.resolved_skills is not None
        assert [ref.skill_id for ref in resolved.resolved_skills] == [created_skill.id]

    @pytest.mark.parametrize("resolve_dependencies_from_heads", [True, False])
    async def test_resolve_config_omits_deleted_skill(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        resolve_dependencies_from_heads: bool,
    ) -> None:
        """Deleted Skills are removed from current, historical and edited reads."""
        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="archived-membership-skill")
        )
        await skill_service.publish_skill(created_skill.id)
        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Archived skill preset",
                description="Preset with a historical skill binding",
                instructions="Use the selected skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )
        historical_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        await skill_service.archive_skill(created_skill.id)

        version_read = await agent_preset_service.build_version_read(historical_version)
        assert version_read.skills == []
        assert version_read.restore_skills == []

        # Deletion removes bindings without blocking subsequent edits.
        updated = await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="changed"),
        )
        assert updated.instructions == "changed"
        head_bindings = (
            (
                await session.execute(
                    select(
                        AgentPresetSkill.skill_id,
                        AgentPresetSkill.skill_version_id,
                    ).where(AgentPresetSkill.preset_id == created_preset.id)
                )
            )
            .tuples()
            .all()
        )
        assert head_bindings == []

        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=created_preset.id,
            preset_version_id=historical_version.id,
            resolve_dependencies_from_heads=resolve_dependencies_from_heads,
        )

        assert config.resolved_skills is not None
        assert config.resolved_skills == []

    async def test_update_preset_rejects_newly_attached_archived_skill(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Deleted Skills cannot be attached."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="archived-attach-skill")
        )
        await skill_service.publish_skill(created_skill.id)
        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Archived attach preset",
                description="Preset with no skill bindings",
                instructions="Use no skills",
                model_name="gpt-4o-mini",
                model_provider="openai",
            )
        )
        await skill_service.archive_skill(created_skill.id)

        with pytest.raises(TracecatValidationError) as exc_info:
            await agent_preset_service.update_preset(
                created_preset,
                AgentPresetUpdate(
                    skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)]
                ),
            )

        assert exc_info.value.detail is not None
        assert exc_info.value.detail["code"] == "skill_not_found"

    async def test_list_versions_returns_metadata_without_skill_lookups(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Version list metadata does not resolve skill bindings."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="batched-skill")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Batched preset",
                description="Preset with batched version reads",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )

        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="references/upgrade.md",
                        content="Second published version",
                    )
                ],
            ),
        )
        await skill_service.publish_skill(created_skill.id)

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(
                instructions="Updated instructions",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            ),
        )

        async def fail_single_version_lookup(
            version_id: uuid.UUID,
        ) -> list[AgentPresetSkillBindingRead]:
            del version_id
            raise AssertionError("list endpoint should batch skill binding lookups")

        monkeypatch.setattr(
            agent_preset_service,
            "_list_version_skill_bindings",
            fail_single_version_lookup,
        )

        version_reads = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )

        assert [version.version for version in version_reads.items] == [2, 1]

    async def test_restore_version_restores_membership_with_current_skill_head(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Restore historical membership while following the current Skill head."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="restore-skill")
        )
        skill_version_one = await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Restore preset",
                description="Preset with restorable skill bindings",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )
        preset_version_one = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="references/upgrade.md",
                        content="Second published version",
                    )
                ],
            ),
        )
        skill_version_two = await skill_service.publish_skill(created_skill.id)
        assert skill_version_two.id != skill_version_one.id

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(
                instructions="Trigger a new preset version",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            ),
        )
        preset_version_two = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        diff = await agent_preset_service.compare_versions(
            preset_version_one,
            preset_version_two,
        )
        restored = await agent_preset_service.restore_version(
            created_preset,
            preset_version_one,
        )
        restored_bindings = await agent_preset_service._list_head_skill_bindings(
            restored.id
        )

        assert len(diff.skill_changes) == 1
        assert diff.skill_changes[0].old_skill_version_id == skill_version_one.id
        assert diff.skill_changes[0].new_skill_version_id == skill_version_two.id
        assert len(restored_bindings) == 1
        assert restored_bindings[0].skill_version_id == skill_version_two.id

    async def test_build_version_read_uses_snapshot_skill_version_name(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Preset version reads expose the name from their Skill snapshot."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="version-one")
        )
        skill_version_one = await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Snapshot skill name preset",
                instructions="Use the selected Skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            )
        )
        preset_version_one = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="SKILL.md",
                        content=("---\nname: version-two\n---\n\n# version-two\n"),
                        content_type="text/markdown; charset=utf-8",
                    )
                ],
            ),
        )
        skill_version_two = await skill_service.publish_skill(created_skill.id)

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(
                instructions="Snapshot the newer Skill version",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            ),
        )

        version_read = await agent_preset_service.build_version_read(preset_version_one)
        head_bindings = await agent_preset_service._list_head_skill_bindings(
            created_preset.id
        )

        assert version_read.skills[0].skill_version_id == skill_version_one.id
        assert version_read.skills[0].skill_name == "version-one"
        assert version_read.restore_skills[0].skill_version_id == skill_version_two.id
        assert version_read.restore_skills[0].skill_name == "version-two"
        assert head_bindings[0].skill_version_id == skill_version_two.id
        assert head_bindings[0].skill_name == "version-two"

    async def test_non_skill_update_refreshes_head_and_version_skill_bindings(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """A new preset snapshot keeps its derived head binding in sync."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="head-binding-v1")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Head binding refresh preset",
                instructions="Use the current Skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            )
        )

        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="SKILL.md",
                        content=(
                            "---\nname: head-binding-v2\n---\n\n# Head binding v2\n"
                        ),
                        content_type="text/markdown; charset=utf-8",
                    )
                ],
            ),
        )
        skill_version_two = await skill_service.publish_skill(created_skill.id)

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="Use the refreshed current Skill"),
        )

        current_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        head_bindings = await agent_preset_service._list_head_skill_bindings(
            created_preset.id
        )
        version_read = await agent_preset_service.build_version_read(current_version)

        assert head_bindings[0].skill_version_id == skill_version_two.id
        assert head_bindings[0].skill_name == "head-binding-v2"
        assert version_read.skills[0].skill_version_id == skill_version_two.id
        assert version_read.skills[0].skill_name == "head-binding-v2"

    async def test_head_skill_bindings_report_current_published_version(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Publishing a skill is reflected on the preset head without re-attaching."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="follow-head-v1")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Follow head preset",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            )
        )

        draft = await skill_service.get_draft(created_skill.id)
        assert draft is not None
        await skill_service.patch_draft(
            skill_id=created_skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="SKILL.md",
                        content="---\nname: follow-head-v2\n---\n\n# Follow head v2\n",
                        content_type="text/markdown; charset=utf-8",
                    )
                ],
            ),
        )
        skill_version_two = await skill_service.publish_skill(created_skill.id)

        preset_read = await agent_preset_service.build_preset_read(created_preset)

        assert len(preset_read.skills) == 1
        assert preset_read.skills[0].skill_version_id == skill_version_two.id
        assert preset_read.skills[0].skill_version == 2
        assert preset_read.skills[0].skill_name == "follow-head-v2"

    async def test_create_preset_rejects_duplicate_bound_skill_names(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Preset version creation rejects duplicate current Skill names."""

        skill_service = SkillService(session=session, role=svc_role)
        skill_a = await skill_service.create_skill(SkillCreate(name="shared-name"))
        await skill_service.publish_skill(skill_a.id)

        skill_b = await skill_service.create_skill(SkillCreate(name="skill-b-current"))
        skill_b_version = await skill_service.publish_skill(skill_b.id)

        # Simulate duplicate published names left by an older release. New
        # publications reject this state at the Skill service boundary.
        await session.execute(
            sa.update(SkillVersion)
            .where(SkillVersion.id == skill_b_version.id)
            .values(name="shared-name")
        )
        await session.commit()

        with pytest.raises(
            TracecatValidationError,
            match="cannot include duplicate skill names",
        ) as exc_info:
            await agent_preset_service.create_preset(
                AgentPresetCreate(
                    name="Duplicate skill name preset",
                    instructions="Use both skills",
                    model_name="gpt-4o-mini",
                    model_provider="openai",
                    skills=[
                        AgentPresetSkillBindingBase(
                            skill_id=skill_a.id,
                        ),
                        AgentPresetSkillBindingBase(
                            skill_id=skill_b.id,
                        ),
                    ],
                )
            )

        detail = exc_info.value.detail
        assert detail is not None
        assert detail["code"] == "duplicate_skill_names"
        assert detail["skill_names"] == ["shared-name"]
        assert uuid.UUID(detail["preset_id"])

        # Resolution also fails before runtime if a snapshot contains duplicates.
        preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Single skill preset",
                instructions="Use one skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=skill_a.id)],
            )
        )
        preset_version = await agent_preset_service.get_current_version_for_preset(
            preset
        )
        session.add(
            AgentPresetVersionSkill(
                workspace_id=agent_preset_service.workspace_id,
                preset_version_id=preset_version.id,
                skill_id=skill_b.id,
                skill_version_id=skill_b_version.id,
            )
        )
        await session.commit()

        with pytest.raises(
            TracecatValidationError,
            match="Resolved preset version contains duplicate skill names",
        ) as resolve_exc_info:
            await agent_preset_service.resolve_agent_preset_config(
                preset_version_id=preset_version.id
            )

        assert resolve_exc_info.value.detail == {
            "code": "duplicate_skill_names",
            "skill_names": ["shared-name"],
            "preset_version_id": str(preset_version.id),
        }

    async def test_version_validation_and_snapshot_share_locked_skill_specs(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Validation and snapshotting consume one locked Skill resolution."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="atomic-snapshot-skill")
        )
        await skill_service.publish_skill(created_skill.id)
        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Atomic snapshot preset",
                instructions="Use the selected Skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[AgentPresetSkillBindingBase(skill_id=created_skill.id)],
            )
        )

        original_resolve = agent_preset_service._current_skill_binding_specs
        original_validate = agent_preset_service._validate_unique_skill_binding_names
        original_snapshot = agent_preset_service._snapshot_version_skill_bindings
        calls: list[tuple[str, object]] = []

        async def instrumented_resolve(
            skill_ids: Sequence[uuid.UUID],
            *,
            for_update: bool = False,
            **kwargs: Any,
        ) -> list[SkillBindingSpec]:
            specs = await original_resolve(skill_ids, for_update=for_update, **kwargs)
            calls.append(("resolve_locked" if for_update else "resolve", specs))
            return specs

        async def instrumented_validate(
            binding_specs: list[SkillBindingSpec], *, preset_id: uuid.UUID
        ) -> None:
            calls.append(("validate", binding_specs))
            await original_validate(binding_specs, preset_id=preset_id)

        async def instrumented_snapshot(
            preset_id: uuid.UUID,
            preset_version_id: uuid.UUID,
            *,
            binding_specs: list[SkillBindingSpec] | None = None,
        ) -> None:
            calls.append(("snapshot", binding_specs))
            await original_snapshot(
                preset_id,
                preset_version_id,
                binding_specs=binding_specs,
            )

        monkeypatch.setattr(
            agent_preset_service,
            "_current_skill_binding_specs",
            instrumented_resolve,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_validate_unique_skill_binding_names",
            instrumented_validate,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_snapshot_version_skill_bindings",
            instrumented_snapshot,
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="Create an atomic snapshot"),
        )

        assert [name for name, _value in calls] == [
            "resolve_locked",
            "validate",
            "snapshot",
        ]
        assert calls[0][1] == calls[1][1]
        assert calls[1][1] is calls[2][1]

    async def test_reconcile_and_publish_head_repairs_mutable_bindings_atomically(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Reconciliation keeps mutable bindings and the selected snapshot aligned."""

        skill_service = SkillService(session=session, role=svc_role)
        skill = await skill_service.create_skill(SkillCreate(name="reconciled-skill"))
        skill_version = await skill_service.publish_skill(skill.id)
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        binding_specs = [SkillBindingSpec(skill.id, skill_version.id)]

        published = await agent_preset_service.reconcile_and_publish_head(
            preset,
            binding_specs=binding_specs,
        )
        await session.execute(
            sa.delete(AgentPresetSkill).where(
                AgentPresetSkill.workspace_id == svc_role.workspace_id,
                AgentPresetSkill.preset_id == preset.id,
            )
        )
        await session.flush()

        repaired = await agent_preset_service.reconcile_and_publish_head(
            preset,
            binding_specs=binding_specs,
        )

        assert repaired.id == published.id
        assert (
            await agent_preset_service._get_head_skill_binding_specs(preset.id)
            == binding_specs
        )
        version_bindings = await agent_preset_service._list_version_skill_bindings(
            repaired.id
        )
        assert [
            (binding.skill_id, binding.skill_version_id) for binding in version_bindings
        ] == [(skill.id, skill_version.id)]

    async def test_create_update_and_restore_lock_skill_bindings_during_validation(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Create, update, and restore all validate bound skills under row locks."""
        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="lock-validation-skill")
        )
        await skill_service.publish_skill(created_skill.id)
        binding = [AgentPresetSkillBindingBase(skill_id=created_skill.id)]

        captured_for_update: list[bool] = []
        original = agent_preset_service._current_skill_binding_specs

        async def instrumented(
            skill_ids: Sequence[uuid.UUID],
            *,
            for_update: bool = False,
            **kwargs: Any,
        ) -> list[SkillBindingSpec]:
            captured_for_update.append(for_update)
            return await original(skill_ids, for_update=for_update, **kwargs)

        monkeypatch.setattr(
            agent_preset_service, "_current_skill_binding_specs", instrumented
        )

        # Create
        preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Lock preset",
                description="Validates skills under lock",
                instructions="Use skill",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=binding,
            )
        )
        assert captured_for_update and all(captured_for_update)
        version_1 = await agent_preset_service.get_current_version_for_preset(preset)

        # Clear then update with skill binding
        await agent_preset_service.update_preset(preset, AgentPresetUpdate(skills=None))
        captured_for_update.clear()
        await agent_preset_service.update_preset(
            preset, AgentPresetUpdate(skills=binding)
        )
        assert captured_for_update and all(captured_for_update)

        # Clear then restore version_1
        await agent_preset_service.update_preset(preset, AgentPresetUpdate(skills=None))
        captured_for_update.clear()
        await agent_preset_service.restore_version(preset, version_1)
        assert captured_for_update and all(captured_for_update)

    async def test_update_preset_clears_all_skill_bindings_when_skills_is_null(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Explicit null skill updates clear mutable preset skill bindings."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="clear-skill-bindings")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Clear skill preset",
                description="Preset with a removable skill binding",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(skills=None),
        )
        current_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        current_bindings = await agent_preset_service._list_head_skill_bindings(
            created_preset.id
        )
        version_read = await agent_preset_service.build_version_read(current_version)

        assert current_bindings == []
        assert version_read.skills == []

    async def test_update_preset_locks_skills_before_preset_and_bindings(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Preset updates use the same skill-before-preset lock order as archival."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="ordered-lock-skill")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Ordered lock preset",
                description="Preset used to verify lock ordering on update",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
            )
        )

        original_lock = agent_preset_service._lock_preset_row
        original_skill_lock = agent_preset_service._current_skill_binding_specs
        original_get_specs = agent_preset_service._get_head_skill_binding_specs
        original_replace = agent_preset_service._replace_head_skill_bindings
        call_order: list[str] = []

        async def instrumented_lock(preset_id: uuid.UUID) -> None:
            call_order.append("lock_preset")
            await original_lock(preset_id)

        async def instrumented_skill_lock(
            skill_ids: Sequence[uuid.UUID],
            **kwargs: Any,
        ) -> list[SkillBindingSpec]:
            call_order.append("lock_skills")
            return await original_skill_lock(skill_ids, **kwargs)

        async def instrumented_get_specs(
            preset_id: uuid.UUID,
        ) -> list[SkillBindingSpec]:
            call_order.append("read_specs")
            return await original_get_specs(preset_id)

        async def instrumented_replace(
            preset_id: uuid.UUID,
            bindings: list[AgentPresetSkillBindingBase],
            **kwargs: Any,
        ) -> None:
            call_order.append("replace")
            await original_replace(preset_id, bindings, **kwargs)

        monkeypatch.setattr(
            agent_preset_service,
            "_lock_preset_row",
            instrumented_lock,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_current_skill_binding_specs",
            instrumented_skill_lock,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_get_head_skill_binding_specs",
            instrumented_get_specs,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_replace_head_skill_bindings",
            instrumented_replace,
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ]
            ),
        )

        assert call_order[:5] == [
            "read_specs",
            "lock_skills",
            "lock_preset",
            "read_specs",
            "replace",
        ]
        assert call_order.count("lock_preset") == 1

    async def test_restore_version_publishes_new_current_version(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Restoring an old snapshot publishes it as a new immutable version."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        version_1 = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(instructions="Updated instructions"),
        )
        restored_preset = await agent_preset_service.restore_version(
            created_preset, version_1
        )
        versions = await agent_preset_service.list_versions(
            created_preset.id,
            CursorPaginationParams(limit=10),
        )

        assert restored_preset.current_version_id != version_1.id
        assert restored_preset.instructions == agent_preset_create_params.instructions
        assert [version.version for version in versions.items] == [3, 2, 1]
        assert versions.items[0].id == restored_preset.current_version_id

    async def test_restore_version_locks_skills_before_preset_and_bindings(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Preset restore uses the same skill-before-preset lock order as archival."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="restore-ordered-lock-skill")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Restore ordered lock preset",
                description="Preset used to verify lock ordering on restore",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )
        version_1 = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(skills=[]),
        )

        original_skill_lock = agent_preset_service._current_skill_bindings_for_version
        original_preset_lock = agent_preset_service._lock_preset_update_dependencies
        original_replace = agent_preset_service._replace_head_skill_bindings
        call_order: list[str] = []

        async def instrumented_skill_lock(
            version_id: uuid.UUID,
            *,
            for_update: bool,
        ) -> list[SkillBindingSpec]:
            call_order.append("lock_skills")
            return await original_skill_lock(version_id, for_update=for_update)

        async def instrumented_preset_lock(
            preset_id: uuid.UUID,
            agents: AgentSubagentsConfig | dict[str, Any] | None,
        ) -> None:
            call_order.append("lock_presets")
            await original_preset_lock(preset_id, agents)

        async def instrumented_replace(
            preset_id: uuid.UUID,
            bindings: Sequence[AgentPresetSkillBindingBase] = (),
            *,
            binding_specs: Sequence[SkillBindingSpec] | None = None,
        ) -> None:
            call_order.append("replace_bindings")
            await original_replace(
                preset_id,
                bindings,
                binding_specs=binding_specs,
            )

        monkeypatch.setattr(
            agent_preset_service,
            "_current_skill_bindings_for_version",
            instrumented_skill_lock,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_lock_preset_update_dependencies",
            instrumented_preset_lock,
        )
        monkeypatch.setattr(
            agent_preset_service,
            "_replace_head_skill_bindings",
            instrumented_replace,
        )

        await agent_preset_service.restore_version(created_preset, version_1)

        assert call_order[:3] == [
            "lock_skills",
            "lock_presets",
            "replace_bindings",
        ]

    async def test_restore_version_rejects_archived_skill_bindings(
        self,
        configure_minio_for_skills,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
    ) -> None:
        """Restoring a version cannot reattach archived skills onto the mutable head."""

        skill_service = SkillService(session=session, role=svc_role)
        created_skill = await skill_service.create_skill(
            SkillCreate(name="archived-restore-skill")
        )
        await skill_service.publish_skill(created_skill.id)

        created_preset = await agent_preset_service.create_preset(
            AgentPresetCreate(
                name="Archived restore preset",
                description="Preset that snapshots a skill before archiving",
                instructions="Use the selected skill version",
                model_name="gpt-4o-mini",
                model_provider="openai",
                skills=[
                    AgentPresetSkillBindingBase(
                        skill_id=created_skill.id,
                    )
                ],
            )
        )
        version_1 = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )

        await agent_preset_service.update_preset(
            created_preset,
            AgentPresetUpdate(skills=None),
        )
        skill_row = (
            await session.execute(select(Skill).where(Skill.id == created_skill.id))
        ).scalar_one()
        archived_at = datetime.now(UTC)
        skill_row.archived_at = archived_at
        skill_row.deleted_at = archived_at
        await session.commit()

        with pytest.raises(TracecatValidationError, match="not found"):
            await agent_preset_service.restore_version(created_preset, version_1)

    async def test_restore_version_keeps_deleted_subagents_unlinked_after_slug_reuse(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Restoring a version cannot make soft-deleted subagents active again."""
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Restored Child", "slug": "restored-child"}
            )
        )
        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Restored Parent",
                    "slug": "restored-parent",
                    "agents": AgentSubagentsConfig.model_validate(
                        {
                            "subagents": [{"preset": child.slug}],
                        }
                    ),
                }
            )
        )
        version_with_child = await agent_preset_service.get_current_version_for_preset(
            parent
        )
        await agent_preset_service.update_preset(
            parent,
            AgentPresetUpdate(agents=AgentSubagentsConfig()),
        )
        version_without_child = (
            await agent_preset_service.get_current_version_for_preset(parent)
        )

        await agent_preset_service.delete_preset(child)

        replacement = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Replacement Child", "slug": child.slug}
            )
        )
        assert replacement.id != child.id
        await agent_preset_service.restore_version(parent, version_with_child)

        await agent_preset_service.session.refresh(parent)
        assert parent.current_version_id != version_without_child.id
        assert parent.agents == {"enabled": True, "subagents": []}

    async def test_delete_preset(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Deleting a preset soft-deletes it without deleting historical versions."""
        # Create preset
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        preset_id = created_preset.id
        version_id = created_preset.current_version_id
        assert version_id is not None

        # Delete preset
        await agent_preset_service.delete_preset(created_preset)

        deleted_preset = await agent_preset_service.get_preset(preset_id)
        soft_deleted_preset = await agent_preset_service.get_preset(
            preset_id,
            include_deleted=True,
        )
        version = await agent_preset_service.get_version(version_id)
        active_version = await agent_preset_service.get_active_version(
            preset_id=preset_id,
            version_id=version_id,
        )

        assert deleted_preset is None
        assert soft_deleted_preset is not None
        assert soft_deleted_preset.deleted_at is not None
        assert version is not None
        assert active_version is None

    async def test_resolve_pinned_version_rejects_soft_deleted_preset(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Pinned version resolution should not bypass soft-deleted preset state."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        preset_id = created_preset.id
        version_id = created_preset.current_version_id
        assert version_id is not None

        await agent_preset_service.delete_preset(created_preset)

        with pytest.raises(
            TracecatNotFoundError,
            match=f"Agent preset '{preset_id}' not found",
        ):
            await agent_preset_service.resolve_agent_preset_config(
                preset_id=preset_id,
                preset_version_id=version_id,
            )
        with pytest.raises(
            TracecatNotFoundError,
            match=f"Agent preset version with ID '{version_id}' not found",
        ):
            await agent_preset_service.resolve_agent_preset_config(
                preset_version_id=version_id,
            )

    async def test_delete_preset_deactivates_and_cleans_up_channel_tokens(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        svc_role: Role,
    ) -> None:
        """Soft-deleting a preset deactivates active tokens and removes pending Slack installs."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        active_token = AgentChannelToken(
            workspace_id=agent_preset_service.workspace_id,
            agent_preset_id=created_preset.id,
            channel_type="slack",
            config={},
            is_active=True,
        )
        agent_preset_service.session.add(active_token)
        await agent_preset_service.session.commit()

        channel_service = AgentChannelService(
            agent_preset_service.session, role=svc_role
        )
        pending_token = await channel_service.create_token(
            AgentChannelTokenCreate(
                agent_preset_id=created_preset.id,
                channel_type=ChannelType.SLACK,
                config=SlackChannelTokenConfig(
                    slack_bot_token=PENDING_SLACK_BOT_TOKEN,
                    slack_client_id="client-id",
                    slack_client_secret="client-secret",
                    slack_signing_secret="signing-secret",
                ),
                is_active=False,
            )
        )
        inactive_token = await channel_service.create_token(
            AgentChannelTokenCreate(
                agent_preset_id=created_preset.id,
                channel_type=ChannelType.SLACK,
                config=SlackChannelTokenConfig(
                    slack_bot_token="xoxb-existing-token",
                    slack_client_id="client-id",
                    slack_client_secret="client-secret",
                    slack_signing_secret="signing-secret",
                ),
                is_active=False,
            )
        )
        assert pending_token.config["slack_bot_token"] != PENDING_SLACK_BOT_TOKEN

        await agent_preset_service.delete_preset(created_preset)

        await agent_preset_service.session.refresh(active_token)
        assert active_token.is_active is False
        deleted_pending = await agent_preset_service.session.scalar(
            select(AgentChannelToken).where(AgentChannelToken.id == pending_token.id)
        )
        remaining_inactive = await agent_preset_service.session.scalar(
            select(AgentChannelToken).where(AgentChannelToken.id == inactive_token.id)
        )
        assert deleted_pending is None
        assert remaining_inactive is not None
        assert remaining_inactive.is_active is False

    @pytest.mark.parametrize(
        ("app_owner", "status", "tenant", "refused"),
        [
            ("platform", "active", "T1", True),
            ("platform", "needs_reconnect", "T1", True),
            # The browser never came back from Slack: nothing is installed.
            ("platform", "needs_reconnect", None, False),
            ("platform", "disconnected", None, False),
            # A disconnected install no longer answers, whatever it kept.
            ("platform", "disconnected", "T1", False),
            ("workspace", "active", "T1", False),
        ],
    )
    async def test_delete_preset_refuses_a_platform_installs_default_agent(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        app_owner: str,
        status: str,
        tenant: str | None,
        refused: bool,
    ) -> None:
        """Deleting a platform install's default agent would silence the whole install."""
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        agent_preset_service.session.add(
            AgentChannelBot(
                workspace_id=agent_preset_service.workspace_id,
                agent_preset_id=preset.id,
                provider="slack",
                app_owner=app_owner,
                status=status,
                provider_tenant_id=tenant,
                granted_scopes=[],
                manifest_version=0,
                encrypted_credentials=b"sealed",
            )
        )
        await agent_preset_service.session.commit()

        if refused:
            with pytest.raises(TracecatValidationError, match="make another agent"):
                await agent_preset_service.delete_preset(preset)
            await agent_preset_service.session.rollback()
            await agent_preset_service.session.refresh(preset)
            assert preset.deleted_at is None
        else:
            await agent_preset_service.delete_preset(preset)
            assert preset.deleted_at is not None

    async def test_delete_preset_audits_the_preset(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        create_event = AsyncMock()
        monkeypatch.setattr(AuditService, "create_event", create_event)

        await agent_preset_service.delete_preset(preset)

        assert [
            (call.kwargs["resource_id"], call.kwargs["status"])
            for call in create_event.await_args_list
        ] == [
            (preset.id, AuditEventStatus.ATTEMPT),
            (preset.id, AuditEventStatus.SUCCESS),
        ]

    async def test_mutations_reject_soft_deleted_preset(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Update, restore, and version creation all refuse soft-deleted presets."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        current_version = await agent_preset_service.get_current_version_for_preset(
            created_preset
        )
        await agent_preset_service.delete_preset(created_preset)

        with pytest.raises(TracecatNotFoundError, match="not found"):
            await agent_preset_service.update_preset(
                created_preset, AgentPresetUpdate(name="Soft-deleted update")
            )
        with pytest.raises(TracecatNotFoundError, match="not found"):
            await agent_preset_service.restore_version(created_preset, current_version)
        with pytest.raises(TracecatNotFoundError, match="not found"):
            await agent_preset_service._create_version_from_preset(created_preset)

    async def test_delete_preset_locks_only_target(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Soft deletion locks only the preset being deleted."""
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )
        call_order: list[str] = []
        original_lock = agent_preset_service._lock_preset_row

        async def instrumented_lock(preset_id: uuid.UUID) -> None:
            call_order.append("lock_target")
            await original_lock(preset_id)

        monkeypatch.setattr(
            agent_preset_service,
            "_lock_preset_row",
            instrumented_lock,
        )

        await agent_preset_service.delete_preset(created_preset)

        assert call_order == ["lock_target"]

    async def test_delete_preset_unlinks_parent_and_saved_versions(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Deletion removes dependencies from current and historical versions."""
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Child Agent", "slug": "child-agent"}
            )
        )
        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Parent Agent",
                    "slug": "parent-agent",
                    "agents": AgentSubagentsConfig.model_validate(
                        {
                            "subagents": [{"preset": child.slug}],
                        }
                    ),
                }
            )
        )

        original_parent_version_id = parent.current_version_id

        await agent_preset_service.delete_preset(child)

        refreshed_parent = await agent_preset_service.get_preset(parent.id)
        assert refreshed_parent is not None
        assert refreshed_parent.current_version_id == original_parent_version_id
        refs = AgentSubagentsConfig.model_validate(refreshed_parent.agents).subagents
        assert refs == []
        assert await agent_preset_service.get_preset(child.id) is None
        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=parent.id
        )
        assert config.agents.subagents == []

    async def test_delete_subagent_cleans_deleted_parents_and_all_versions(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Removed child", "slug": "removed-child"}
            )
        )
        kept = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Kept child", "slug": "kept-child"}
            )
        )
        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Deleted parent",
                    "slug": "deleted-parent",
                    "agents": AgentSubagentsConfig.model_validate(
                        {"subagents": [{"preset": kept.slug}, {"preset": child.slug}]}
                    ),
                }
            )
        )
        first = await agent_preset_service.get_current_version_for_preset(parent)
        await agent_preset_service.update_preset(
            parent, AgentPresetUpdate(instructions="Second version")
        )
        second = await agent_preset_service.get_current_version_for_preset(parent)
        await agent_preset_service.delete_preset(parent)
        await agent_preset_service.delete_preset(child)
        deleted_parent = await agent_preset_service.get_preset(
            parent.id, include_deleted=True
        )
        assert deleted_parent is not None
        for snapshot in (deleted_parent, first, second):
            await agent_preset_service.session.refresh(snapshot)
            refs = AgentSubagentsConfig.model_validate(snapshot.agents).subagents
            assert len(refs) == 1
            assert isinstance(refs[0], ResolvedAttachedSubagentRef)
            assert refs[0].preset_id == kept.id
        assert first.instructions == agent_preset_create_params.instructions
        assert second.instructions == "Second version"

    async def test_delete_preset_soft_deletes_when_only_referenced_as_subagent_in_history(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Deletion removes links even when only historical versions use them."""
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Historical Child", "slug": "historical-child"}
            )
        )
        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Historical Parent",
                    "slug": "historical-parent",
                    "agents": AgentSubagentsConfig.model_validate(
                        {
                            "subagents": [{"preset": child.slug}],
                        }
                    ),
                }
            )
        )
        parent_v1 = await agent_preset_service.get_current_version_for_preset(parent)
        await agent_preset_service.update_preset(
            parent, AgentPresetUpdate(agents=AgentSubagentsConfig())
        )

        await agent_preset_service.delete_preset(child)

        assert await agent_preset_service.get_preset(child.id) is None
        resolved = await resolve_agents_config(
            agent_preset_service,
            agents=AgentSubagentsConfig.model_validate(parent_v1.agents),
            parent_preset_id=parent.id,
            parent_slug=parent.slug,
            include_runtime_config=True,
        )
        assert resolved.subagents == []

        with pytest.raises(TracecatNotFoundError):
            await agent_preset_service.create_preset(
                agent_preset_create_params.model_copy(
                    update={
                        "name": "New Parent",
                        "slug": "new-parent",
                        "agents": AgentSubagentsConfig.model_validate(
                            {
                                "subagents": [{"preset": child.slug}],
                            }
                        ),
                    }
                )
            )

    async def test_delete_preset_ignores_resolved_reference_with_reused_slug(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Resolved refs use preset_id, so stale slugs do not block a new preset."""
        original_child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Original Child", "slug": "reused-child"}
            )
        )
        await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Referencing Parent",
                    "slug": "referencing-parent",
                    "agents": AgentSubagentsConfig.model_validate(
                        {
                            "subagents": [{"preset": original_child.slug}],
                        }
                    ),
                }
            )
        )
        await agent_preset_service.update_preset(
            original_child,
            AgentPresetUpdate(slug="renamed-child"),
        )
        new_child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "New Child", "slug": "reused-child"}
            )
        )

        await agent_preset_service.delete_preset(new_child)

        assert await agent_preset_service.get_preset(new_child.id) is None
        assert (
            await agent_preset_service.get_preset(
                new_child.id,
                include_deleted=True,
            )
            is not None
        )
        await agent_preset_service.delete_preset(original_child)
        assert await agent_preset_service.get_preset(original_child.id) is None

    async def test_slug_uniqueness_and_validation(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Slugs must be non-empty and unique across create and update."""
        empty_params = agent_preset_create_params.model_copy(
            update={"name": "", "slug": None}
        )
        with pytest.raises(
            TracecatValidationError, match="Agent preset slug cannot be empty"
        ):
            await agent_preset_service.create_preset(empty_params)

        preset1 = await agent_preset_service.create_preset(agent_preset_create_params)
        with pytest.raises(
            TracecatValidationError,
            match="Agent preset slug 'test-agent-preset' is already in use",
        ):
            await agent_preset_service.create_preset(agent_preset_create_params)

        preset2 = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"name": "Second Preset"})
        )
        with pytest.raises(
            TracecatValidationError,
            match=f"Agent preset slug '{preset1.slug}' is already in use",
        ):
            await agent_preset_service.update_preset(
                preset2, AgentPresetUpdate(slug=preset1.slug)
            )

    async def test_soft_deleted_preset_releases_slug(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Soft-deleted presets should not reserve slugs for new presets."""
        deleted = await agent_preset_service.create_preset(agent_preset_create_params)
        await agent_preset_service.delete_preset(deleted)

        recreated = await agent_preset_service.create_preset(agent_preset_create_params)

        assert recreated.id != deleted.id
        assert recreated.slug == deleted.slug
        assert await agent_preset_service.get_preset(deleted.id) is None

    async def test_resolve_agent_preset_config_by_id_or_slug(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        created_preset = await agent_preset_service.create_preset(
            agent_preset_create_params
        )

        for resolved in (
            await agent_preset_service.resolve_agent_preset_config(
                preset_id=created_preset.id
            ),
            await agent_preset_service.resolve_agent_preset_config(
                slug=created_preset.slug
            ),
        ):
            assert isinstance(resolved, AgentConfig)
            assert resolved.model_name == agent_preset_create_params.model_name

        with pytest.raises(TracecatNotFoundError, match="Agent preset '.*' not found"):
            await agent_preset_service.resolve_agent_preset_config(
                preset_id=uuid.uuid4()
            )
        with pytest.raises(
            TracecatNotFoundError,
            match="Agent preset 'nonexistent' not found",
        ):
            await agent_preset_service.resolve_agent_preset_config(slug="nonexistent")
        with pytest.raises(
            ValueError,
            match="Either preset_id, slug, or preset_version_id must be provided",
        ):
            await agent_preset_service.resolve_agent_preset_config()

    async def test_preset_to_agent_config_conversion(
        self,
        configure_minio_for_skills: None,
        session: AsyncSession,
        svc_role: Role,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        registry_actions: list[RegistryAction],
    ) -> None:
        """Test conversion of a preset version into executable config."""
        # A real published skill grants a tool outside the preset namespace.
        skill_service = SkillService(session=session, role=svc_role)
        skill = await skill_service.create_skill(SkillCreate(name="independent-tool"))
        await skill_service.patch_draft(
            skill_id=skill.id,
            params=SkillDraftPatch(
                base_revision=skill.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="SKILL.md",
                        content=(
                            "---\nname: independent-tool\nmetadata:\n  tools:\n"
                            "    - tools.test.test_action\n---\nUse the granted tool.\n"
                        ),
                    )
                ],
            ),
        )
        skill_version = await skill_service.publish_skill(skill.id)
        agent_preset_create_params.skills = [
            AgentPresetSkillBindingBase(skill_id=skill.id)
        ]
        agent_preset_create_params.actions = [
            "core.http_request",
            "tools.test.another_action",
        ]
        agent_preset_create_params.namespaces = ["core"]
        agent_preset_create_params.output_type = "list[str]"
        agent_preset_create_params.tool_approvals = {"core.http_request": False}

        preset = await agent_preset_service.create_preset(agent_preset_create_params)
        version = await agent_preset_service.get_current_version_for_preset(preset)

        # Test conversion
        agent_config = await agent_preset_service._version_to_agent_config(version)

        assert isinstance(agent_config, AgentConfig)
        assert agent_config.model_name == preset.model_name
        assert agent_config.model_provider == preset.model_provider
        assert agent_config.base_url == preset.base_url
        assert agent_config.instructions == preset.instructions
        assert agent_config.output_type == preset.output_type
        assert agent_config.actions == ["core.http_request"]
        assert agent_config.resolved_skills is not None
        assert [ref.skill_version_id for ref in agent_config.resolved_skills] == [
            skill_version.id
        ]
        # The preset policy also limits registry tools granted by skills.
        assert agent_config.namespaces == ["core"]

        # Removing the policy restores authored and skill-granted actions.
        version.namespaces = None
        unrestricted = await agent_preset_service._version_to_agent_config(version)
        assert unrestricted.actions == [
            "core.http_request",
            "tools.test.another_action",
            "tools.test.test_action",
        ]
        assert unrestricted.namespaces is None
        assert agent_config.tool_approvals == preset.tool_approvals
        assert agent_config.retries == preset.retries
        assert agent_config.model_settings == {}

    @pytest.mark.parametrize(
        ("requires_approval", "cleared"), [(True, None), (False, {})]
    )
    async def test_approval_rules_need_no_agent_addons(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        monkeypatch: pytest.MonkeyPatch,
        requires_approval: bool,
        cleared: dict[str, bool] | None,
    ) -> None:
        """Approval rules are open source: create, update, clear and restore need no entitlement."""
        has_entitlement = AsyncMock(return_value=False)
        monkeypatch.setattr(agent_preset_service, "has_entitlement", has_entitlement)
        rules = {"tools.test.test_action": requires_approval}

        with_rules = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(update={"tool_approvals": rules})
        )
        assert with_rules.tool_approvals == rules
        preset = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Bare preset",
                    "slug": "bare-preset",
                    "tool_approvals": cleared,
                }
            )
        )
        assert not preset.tool_approvals
        has_entitlement.assert_not_awaited()

        initial_version_id = preset.current_version_id
        await agent_preset_service.update_preset(
            preset, AgentPresetUpdate(name="Saved", tool_approvals=rules)
        )
        await agent_preset_service.session.refresh(preset)
        assert preset.name == "Saved"
        assert preset.current_version_id != initial_version_id
        assert preset.tool_approvals == rules
        rules_version = await agent_preset_service.get_current_version_for_preset(
            preset
        )

        # A downgraded organization can remove rules to recover a runnable agent.
        updated = await agent_preset_service.update_preset(
            preset, AgentPresetUpdate(tool_approvals=cleared)
        )
        version = await agent_preset_service.get_current_version_for_preset(updated)
        assert not updated.tool_approvals
        assert not version.tool_approvals
        cleared_version_id = updated.current_version_id

        await agent_preset_service.restore_version(preset, rules_version)
        await agent_preset_service.session.refresh(preset)
        assert preset.tool_approvals == rules
        assert preset.current_version_id != cleared_version_id

    @pytest.mark.parametrize("operation", ["create", "update"])
    @pytest.mark.parametrize("backend_runs_approvals", [False, True])
    async def test_parent_with_subagent_requiring_approval(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        registry_actions: list[RegistryAction],
        monkeypatch: pytest.MonkeyPatch,
        backend_runs_approvals: bool,
        operation: str,
    ) -> None:
        """Only a backend that runs approval-gated subagents lets a parent attach one."""
        monkeypatch.setattr(
            "tracecat.agent.preset.service.subagent_approvals_available",
            lambda: backend_runs_approvals,
        )
        child_params = agent_preset_create_params.model_copy(
            update={
                "name": "Approval Child",
                "slug": "approval-child",
                "actions": ["tools.test.test_action"],
                "tool_approvals": {"tools.test.test_action": True},
            }
        )
        child = await agent_preset_service.create_preset(child_params)
        agents = AgentSubagentsConfig.model_validate(
            {"subagents": [{"preset": child.slug}]}
        )
        parent_params = agent_preset_create_params.model_copy(
            update={"name": "Parent Agent", "slug": "parent-agent"}
        )

        async def attach() -> AgentPreset:
            if operation == "create":
                return await agent_preset_service.create_preset(
                    parent_params.model_copy(update={"agents": agents})
                )
            parent = await agent_preset_service.create_preset(parent_params)
            return await agent_preset_service.update_preset(
                parent, AgentPresetUpdate(agents=agents)
            )

        if not backend_runs_approvals:
            with pytest.raises(
                TracecatValidationError,
                match=(
                    "Subagent preset 'approval-child' uses manual approvals, "
                    "which are not supported for subagents yet."
                ),
            ):
                await attach()
            return
        parent = await attach()
        (binding,) = ResolvedAgentsConfig.model_validate(parent.agents).subagents
        assert binding.preset_id == child.id
        assert binding.preset_version_id == child.current_version_id
        # Resolving the parent's config from heads keeps the approval-gated child.
        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=parent.id
        )
        assert [ref.preset for ref in config.agents.subagents] == [child.slug]

    @pytest.mark.parametrize("operation", ["create", "update"])
    async def test_parent_rechecks_subagent_before_saving_head(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
        monkeypatch: pytest.MonkeyPatch,
        operation: str,
    ) -> None:
        """Subagent children must still be active when the parent head is saved."""
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Race Child", "slug": "race-child"}
            )
        )
        parent_params = agent_preset_create_params.model_copy(
            update={"name": "Race Parent", "slug": "race-parent"}
        )
        parent = (
            await agent_preset_service.create_preset(parent_params)
            if operation == "update"
            else None
        )
        original_lock = agent_preset_service._lock_active_subagent_presets

        async def soft_delete_child_then_lock(agents: ResolvedAgentsConfig) -> None:
            child.deleted_at = datetime.now(UTC)
            agent_preset_service.session.add(child)
            await agent_preset_service.session.flush()
            await original_lock(agents)

        monkeypatch.setattr(
            agent_preset_service,
            "_lock_active_subagent_presets",
            soft_delete_child_then_lock,
        )
        agents = AgentSubagentsConfig.model_validate(
            {"subagents": [{"preset": child.slug}]}
        )

        with pytest.raises(
            TracecatValidationError,
            match="soft-deleted or missing subagent",
        ):
            if parent is None:
                await agent_preset_service.create_preset(
                    parent_params.model_copy(update={"agents": agents})
                )
            else:
                await agent_preset_service.update_preset(
                    parent, AgentPresetUpdate(agents=agents)
                )

    async def test_create_parent_allows_pinned_subagent_with_reused_parent_slug(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Pinned subagent refs compare immutable IDs instead of stale slugs."""
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Original Child", "slug": "reused-slug"}
            )
        )
        child_version = await agent_preset_service.get_current_version_for_preset(child)
        await agent_preset_service.update_preset(
            child,
            AgentPresetUpdate(slug="renamed-child"),
        )

        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Parent Agent",
                    "slug": "reused-slug",
                    "agents": AgentSubagentsConfig.model_validate(
                        {
                            "subagents": [
                                {
                                    "preset": "reused-slug",
                                    "preset_version": child_version.version,
                                    "preset_id": child.id,
                                    "preset_version_id": child_version.id,
                                }
                            ],
                        }
                    ),
                }
            )
        )

        agents = AgentSubagentsConfig.model_validate(parent.agents)
        assert isinstance(agents.subagents[0], ResolvedAttachedSubagentRef)
        assert agents.subagents[0].preset_id == child.id

    async def test_resolve_config_uses_latest_subagent_version(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """Fresh resolution follows a referenced subagent's current version."""
        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Latest Child",
                    "slug": "latest-child",
                    "instructions": "Child v1",
                }
            )
        )
        child_version_one = await agent_preset_service.get_current_version_for_preset(
            child
        )
        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Latest Parent",
                    "slug": "latest-parent",
                    "agents": AgentSubagentsConfig.model_validate(
                        {
                            "subagents": [{"preset": child.slug}],
                        }
                    ),
                }
            )
        )

        await agent_preset_service.update_preset(
            child,
            AgentPresetUpdate(instructions="Child v2"),
        )
        child_version_two = await agent_preset_service.get_current_version_for_preset(
            child
        )

        config = await agent_preset_service.resolve_agent_preset_config(
            preset_id=parent.id
        )

        assert child_version_two.id != child_version_one.id
        assert len(config.agents.subagents) == 1
        resolved_subagent = config.agents.subagents[0]
        assert isinstance(resolved_subagent, ResolvedAttachedSubagentRef)
        assert resolved_subagent.preset_id == child.id
        assert resolved_subagent.preset_version_id == child_version_two.id
        assert resolved_subagent.preset_version == child_version_two.version

    async def test_same_subagent_declaration_does_not_publish_parent_version(
        self,
        agent_preset_service: AgentPresetService,
        agent_preset_create_params: AgentPresetCreate,
    ) -> None:
        """A newer child head does not turn unchanged topology into a parent edit."""

        child = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"name": "Stable child", "slug": "stable-child"}
            )
        )
        parent = await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": "Stable parent",
                    "slug": "stable-parent",
                    "agents": AgentSubagentsConfig(
                        subagents=[
                            AttachedSubagentRef(
                                preset=child.slug,
                                name="specialist",
                                max_turns=2,
                            )
                        ]
                    ),
                }
            )
        )
        original_parent_version_id = parent.current_version_id
        await agent_preset_service.update_preset(
            child,
            AgentPresetUpdate(instructions="Publish a newer child head"),
        )

        updated_parent = await agent_preset_service.update_preset(
            parent,
            AgentPresetUpdate(
                agents=AgentSubagentsConfig(
                    subagents=[
                        AttachedSubagentRef(
                            preset=child.slug,
                            name="specialist",
                            max_turns=2,
                        )
                    ]
                )
            ),
        )

        assert updated_parent.current_version_id == original_parent_version_id


@pytest.mark.anyio
@pytest.mark.parametrize("server_type", ["stdio", "http"])
async def test_skill_dependency_policy_is_shared_by_reads_and_runtime(
    server_type: str,
    monkeypatch: pytest.MonkeyPatch,
    configure_minio_for_skills: None,
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    """A new skill head affects policy reporting without changing the preset."""
    integration = MCPIntegration(
        workspace_id=svc_role.workspace_id,
        name="Synthetic",
        slug="synthetic",
        server_type=server_type,
        auth_type=MCPAuthType.NONE,
        server_uri="https://mcp.example.test",
        stdio_command="npx",
        stdio_args=["@tracecat/test-mcp-server"],
        tools=[
            {
                "name": "write",
                "enabled": True,
                "status": "available",
                "requires_approval": True,
            }
        ],
    )
    session.add(integration)
    await session.flush()
    skills = SkillService(session, role=svc_role)
    skill = await skills.create_skill(SkillCreate(name="policy-skill"))
    await skills.publish_skill(skill.id)
    agent_preset_create_params.skills = [AgentPresetSkillBindingBase(skill_id=skill.id)]
    agent_preset_create_params.enable_internet_access = False
    preset = await agent_preset_service.create_preset(agent_preset_create_params)
    version = await agent_preset_service.get_current_version_for_preset(preset)
    assert not preset.enable_internet_access
    draft = await skills.get_draft(skill.id)
    assert draft is not None
    tool = "mcp.synthetic" if server_type == "stdio" else "mcp.synthetic.write"
    await skills.patch_draft(
        skill_id=skill.id,
        params=SkillDraftPatch(
            base_revision=draft.draft_revision,
            operations=[
                SkillDraftUpsertTextFileOp(
                    path="SKILL.md",
                    content=f"---\nname: policy-skill\nmetadata:\n  tools:\n    - {tool}\n---\nUse the tool.\n",
                )
            ],
        ),
    )
    await skills.publish_skill(skill.id)
    read = await agent_preset_service.build_preset_read(preset)
    listed = (
        await agent_preset_service.build_preset_list_reads(
            await agent_preset_service.list_presets()
        )
    )[0]
    preview = await agent_preset_service.preview_tool_policy(
        AgentPresetToolPolicyPreview(skill_ids=[skill.id])
    )
    assert preview == read.tool_policy
    assert read.tool_policy.max_tools == config.TRACECAT__AGENT_MAX_TOOLS
    assert listed.tool_summary.tool_count == 0
    assert listed.tool_summary.namespaces == []
    assert listed.tool_summary.mcp_slugs == ["synthetic"]
    for index in range(2):
        await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={
                    "name": f"Policy sibling {index}",
                    "slug": f"policy-sibling-{index}",
                    "enable_internet_access": True,
                }
            )
        )
    integration_loads = 0
    original_load = IntegrationService.list_mcp_integrations

    async def counted_load(service: IntegrationService) -> Sequence[MCPIntegration]:
        nonlocal integration_loads
        integration_loads += 1
        return await original_load(service)

    with monkeypatch.context() as patch:
        patch.setattr(IntegrationService, "list_mcp_integrations", counted_load)
        list_reads = await agent_preset_service.build_preset_list_reads(
            await agent_preset_service.list_presets()
        )
        assert len(list_reads) == 3
        assert all(item.tool_summary.mcp_slugs == ["synthetic"] for item in list_reads)
        assert integration_loads == 1
        integration_loads = 0
        runtime = await agent_preset_service._version_to_agent_config(version)
    assert integration_loads == 1
    pinned = await agent_preset_service._version_to_agent_config(
        version, resolve_dependencies_from_heads=False
    )
    assert not pinned.enable_internet_access
    assert not pinned.tool_approvals
    if server_type == "stdio":
        assert read.tool_policy.requires_internet_access
        assert read.enable_internet_access and runtime.enable_internet_access
        assert "internet_access" in listed.capabilities
        updated = await agent_preset_service.update_preset(
            preset,
            AgentPresetUpdate(
                skills=[AgentPresetSkillBindingBase(skill_id=skill.id)],
                enable_internet_access=False,
            ),
        )
        assert updated.enable_internet_access
    else:
        assert read.tool_policy.has_approvals
        assert runtime.tool_approvals == {"mcp.synthetic.write": True}
        assert "approvals" in listed.capabilities
        assert not listed.current_version_subagent_eligibility.eligible
        with pytest.raises(TracecatValidationError, match="uses manual approvals"):
            await agent_preset_service.create_preset(
                agent_preset_create_params.model_copy(
                    update={
                        "name": "Policy parent",
                        "slug": "policy-parent",
                        "skills": [],
                        "agents": AgentSubagentsConfig.model_validate(
                            {"subagents": [{"preset": preset.slug}]}
                        ),
                    }
                )
            )


@pytest.mark.anyio
async def test_preset_list_reads_include_head_skill_ids(
    configure_minio_for_skills: None,
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    skills = SkillService(session, role=svc_role)
    skill_ids = []
    for name in ("first-skill", "second-skill"):
        skill = await skills.create_skill(SkillCreate(name=name))
        await skills.publish_skill(skill.id)
        skill_ids.append(skill.id)
    bound = await agent_preset_service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "skills": [
                    AgentPresetSkillBindingBase(skill_id=skill_id)
                    for skill_id in skill_ids
                ]
            }
        )
    )
    unbound = await agent_preset_service.create_preset(
        agent_preset_create_params.model_copy(
            update={"name": "Unbound", "slug": "unbound", "skills": None}
        )
    )

    reads = {
        read.id: read
        for read in await agent_preset_service.build_preset_list_reads(
            await agent_preset_service.list_presets()
        )
    }

    assert set(reads[bound.id].skill_ids) == set(skill_ids)
    assert reads[unbound.id].skill_ids == []


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["create", "runtime", "update"])
async def test_effective_skill_tool_limit_is_checked_before_execution(
    operation: str,
    configure_minio_for_skills: None,
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
    registry_actions: list[RegistryAction],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_service = SkillService(session=session, role=svc_role)
    skill = await skill_service.create_skill(SkillCreate(name="extra-tool"))
    await skill_service.patch_draft(
        skill_id=skill.id,
        params=SkillDraftPatch(
            base_revision=skill.draft_revision,
            operations=[
                SkillDraftUpsertTextFileOp(
                    path="SKILL.md",
                    content="---\nname: extra-tool\nmetadata: {tools: [tools.test.test_action]}\n---\n",
                )
            ],
        ),
    )
    await skill_service.publish_skill(skill.id)
    agent_preset_create_params.skills = [AgentPresetSkillBindingBase(skill_id=skill.id)]
    agent_preset_create_params.actions = ["core.http_request"]
    monkeypatch.setattr(config, "TRACECAT__AGENT_MAX_TOOLS", 2)
    preset = await agent_preset_service.create_preset(agent_preset_create_params)
    version = await agent_preset_service.get_current_version_for_preset(preset)
    monkeypatch.setattr(config, "TRACECAT__AGENT_MAX_TOOLS", 1)
    with pytest.raises(TracecatValidationError) as exc_info:
        match operation:
            case "create":
                agent_preset_create_params.name = "Over limit"
                await agent_preset_service.create_preset(agent_preset_create_params)
            case "runtime":
                await agent_preset_service._version_to_agent_config(version)
            case "update":
                await agent_preset_service.update_preset(
                    preset, AgentPresetUpdate(instructions="Updated instructions")
                )
    assert exc_info.value.detail == {
        "code": "agent_tool_limit_exceeded",
        "tool_count": 2,
        "max_tools": 1,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("max_tools", [17, 0, -1])
async def test_tool_policy_read_reports_configured_limit(
    agent_preset_service: AgentPresetService,
    monkeypatch: pytest.MonkeyPatch,
    max_tools: int,
) -> None:
    """Policy reads expose the configured limit and represent unlimited as null."""
    monkeypatch.setattr(config, "TRACECAT__AGENT_MAX_TOOLS", max_tools)
    read = await agent_preset_service.preview_tool_policy(
        AgentPresetToolPolicyPreview()
    )
    assert read.max_tools == (max_tools if max_tools > 0 else None)


@pytest.mark.anyio
async def test_list_tool_summary_counts_filtered_skill_tools(
    configure_minio_for_skills: None,
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    """List summaries include skill tools after deduplication and namespace policy."""
    skills = SkillService(session, role=svc_role)
    skill = await skills.create_skill(SkillCreate(name="summary-skill"))
    version = await skills.publish_skill(skill.id)
    agent_preset_create_params.skills = [AgentPresetSkillBindingBase(skill_id=skill.id)]
    preset = await agent_preset_service.create_preset(agent_preset_create_params)
    session.add_all(
        [
            SkillVersionTool(
                workspace_id=svc_role.workspace_id,
                skill_version_id=version.id,
                tool_id=tool_id,
            )
            for tool_id in (
                "tools.synthetic.read",
                "tools.synthetic.write",
                "core.http_request",
            )
        ]
    )
    preset.actions = ["tools.synthetic.read", "core.cases.read"]
    preset.namespaces = ["tools.synthetic"]
    await session.flush()

    reads = await agent_preset_service.build_preset_list_reads(
        await agent_preset_service.list_presets()
    )

    assert len(reads) == 1
    assert reads[0].tool_summary.tool_count == 2
    assert reads[0].tool_summary.namespaces == ["tools.synthetic"]
    assert reads[0].tool_summary.mcp_slugs == []


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["direct", "skill"])
@pytest.mark.parametrize("waived", [False, True])
@pytest.mark.parametrize("backend_runs_approvals", [False, True])
async def test_registry_default_approval_is_shared_by_eligibility_and_attachment(
    source: str,
    waived: bool,
    backend_runs_approvals: bool,
    configure_minio_for_skills: None,
    session: AsyncSession,
    registry_actions: list[RegistryAction],
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry default counts as a manual approval unless a rule waives it.

    Runtime compilation applies registry defaults, so subagent eligibility,
    attachment validation, and runtime config must agree with it. The gated
    child is then eligible only where a backend runs subagent approvals.
    """
    monkeypatch.setattr(
        "tracecat.agent.preset.service.subagent_approvals_available",
        lambda: backend_runs_approvals,
    )
    action = "tools.test.another_action"
    entry = (
        await session.execute(
            select(RegistryIndex).where(
                RegistryIndex.namespace == "tools.test",
                RegistryIndex.name == "another_action",
            )
        )
    ).scalar_one()
    entry.options = {**(entry.options or {}), "requires_approval": True}
    await session.commit()

    params = agent_preset_create_params.model_copy(
        update={
            "name": "Default Child",
            "slug": "default-child",
            "tool_approvals": {action: False} if waived else None,
        }
    )
    if source == "direct":
        params = params.model_copy(update={"actions": [action]})
    else:
        skills = SkillService(session, role=agent_preset_service.role)
        skill = await skills.create_skill(SkillCreate(name="registry-skill"))
        draft = await skills.get_draft(skill.id)
        assert draft is not None
        await skills.patch_draft(
            skill_id=skill.id,
            params=SkillDraftPatch(
                base_revision=draft.draft_revision,
                operations=[
                    SkillDraftUpsertTextFileOp(
                        path="SKILL.md",
                        content=(
                            "---\nname: registry-skill\nmetadata:\n  tools:\n"
                            f"    - {action}\n---\nUse the tool.\n"
                        ),
                    )
                ],
            ),
        )
        await skills.publish_skill(skill.id)
        params = params.model_copy(
            update={"skills": [AgentPresetSkillBindingBase(skill_id=skill.id)]}
        )
    child = await agent_preset_service.create_preset(params)

    listed = next(
        read
        for read in await agent_preset_service.build_preset_list_reads(
            await agent_preset_service.list_presets()
        )
        if read.id == child.id
    )
    version = await agent_preset_service.get_current_version_for_preset(child)
    runtime = await agent_preset_service._version_to_agent_config(version)
    parent = agent_preset_create_params.model_copy(
        update={
            "name": "Default Parent",
            "slug": "default-parent",
            "agents": AgentSubagentsConfig.model_validate(
                {"subagents": [{"preset": child.slug}]}
            ),
        }
    )
    if waived:
        assert not has_manual_tool_approvals(runtime.tool_approvals)
    else:
        assert runtime.tool_approvals == {action: True}
    if waived or backend_runs_approvals:
        assert listed.current_version_subagent_eligibility.eligible
        await agent_preset_service.create_preset(parent)
    else:
        assert listed.current_version_subagent_eligibility.reasons == ["tool_approvals"]
        with pytest.raises(TracecatValidationError, match="uses manual approvals"):
            await agent_preset_service.create_preset(parent)


@pytest.mark.anyio
async def test_tool_tunnels_follow_effective_tool_policy(
    configure_minio_for_skills: None,
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
    registry_actions: list[RegistryAction],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tunnel keys match the tools the runtime builds: skills grant, namespaces filter."""
    from tracecat.db.models import WorkspaceTunnel

    monkeypatch.setattr(
        "tracecat.agent.preset.service.is_org_entitled", AsyncMock(return_value=True)
    )
    assert svc_role.workspace_id is not None
    session.add(
        WorkspaceTunnel(
            workspace_id=svc_role.workspace_id,
            name="onprem",
            endpoint="https://pangolin.example.com",
            client_id="client",
            encrypted_client_secret=b"x",
            allowed_targets=[],
        )
    )
    skill_service = SkillService(session=session, role=svc_role)
    skill = await skill_service.create_skill(SkillCreate(name="tunnel-tool"))
    await skill_service.patch_draft(
        skill_id=skill.id,
        params=SkillDraftPatch(
            base_revision=skill.draft_revision,
            operations=[
                SkillDraftUpsertTextFileOp(
                    path="SKILL.md",
                    content="---\nname: tunnel-tool\nmetadata: {tools: [tools.test.test_action]}\n---\n",
                )
            ],
        ),
    )
    await skill_service.publish_skill(skill.id)

    # An authored action the namespace filter removes is not a tool of the
    # agent, so its tunnel is dropped rather than saved.
    agent_preset_create_params.actions = ["core.http_request"]
    agent_preset_create_params.namespaces = ["tools.test"]
    agent_preset_create_params.tool_tunnels = {"core.http_request": "onprem"}
    filtered = await agent_preset_service.create_preset(agent_preset_create_params)
    assert filtered.tool_tunnels is None

    # A skill-granted action can be tunneled.
    agent_preset_create_params.name = "Skill tunnel preset"
    agent_preset_create_params.actions = ["tools.test.test_action"]
    agent_preset_create_params.namespaces = None
    agent_preset_create_params.skills = [AgentPresetSkillBindingBase(skill_id=skill.id)]
    agent_preset_create_params.tool_tunnels = {"tools.test.test_action": "onprem"}
    preset = await agent_preset_service.create_preset(agent_preset_create_params)
    assert preset.tool_tunnels == {"tools.test.test_action": "onprem"}

    # The builder resends the whole map on every save. Removing the explicit
    # grant keeps the tunnel while the skill still grants the tool.
    preset = await agent_preset_service.update_preset(
        preset,
        AgentPresetUpdate(
            actions=[], tool_tunnels={"tools.test.test_action": "onprem"}
        ),
    )
    assert preset.tool_tunnels == {"tools.test.test_action": "onprem"}

    # Filtering the skill tool out drops its resent tunnel instead of failing
    # the save.
    preset = await agent_preset_service.update_preset(
        preset,
        AgentPresetUpdate(
            namespaces=["core"], tool_tunnels={"tools.test.test_action": "onprem"}
        ),
    )
    assert preset.tool_tunnels is None

    # Tunnels for MCP tools are still rejected: they belong on the integration.
    with pytest.raises(TracecatValidationError, match="MCP integration"):
        await agent_preset_service.update_preset(
            preset, AgentPresetUpdate(tool_tunnels={"mcp__jira__search": "onprem"})
        )


async def _tunneled_preset(
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
) -> AgentPreset:
    from tracecat.db.models import WorkspaceTunnel

    assert svc_role.workspace_id is not None
    session.add(
        WorkspaceTunnel(
            workspace_id=svc_role.workspace_id,
            name="onprem",
            endpoint="https://pangolin.example.com",
            client_id="client",
            encrypted_client_secret=b"x",
            allowed_targets=[],
        )
    )
    agent_preset_create_params.actions = ["tools.test.test_action"]
    agent_preset_create_params.tool_tunnels = {"tools.test.test_action": "onprem"}
    return await agent_preset_service.create_preset(agent_preset_create_params)


@pytest.mark.anyio
async def test_stale_tool_tunnel_is_left_out_of_run_config(
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
    registry_actions: list[RegistryAction],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel for a tool the agent lost after the version was saved (e.g. a
    republished skill dropped it) doesn't fail the run's tool build."""
    monkeypatch.setattr(
        "tracecat.agent.preset.service.is_org_entitled", AsyncMock(return_value=True)
    )
    preset = await _tunneled_preset(
        session, svc_role, agent_preset_service, agent_preset_create_params
    )
    version = await agent_preset_service.get_current_version_for_preset(preset)
    version.tool_tunnels = {
        "tools.test.test_action": "onprem",
        "core.http_request": "onprem",
    }
    session.add(version)
    await session.commit()

    config = await agent_preset_service.resolve_agent_preset_config(preset_id=preset.id)
    assert config.tool_tunnels == {"tools.test.test_action": "onprem"}

    # The workflow's root config keeps the whole map and prunes after action
    # overrides, which can re-add the tool.
    unpruned = await agent_preset_service.resolve_agent_preset_config(
        preset_id=preset.id, prune_tool_tunnels=False
    )
    assert unpruned.tool_tunnels == {
        "tools.test.test_action": "onprem",
        "core.http_request": "onprem",
    }


@pytest.mark.anyio
async def test_save_without_tunnel_entitlement_prunes_unused_tunnels(
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
    registry_actions: list[RegistryAction],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a plan downgrade, removing the tunneled tool still saves although
    the builder resends the stale map."""
    entitled = AsyncMock(return_value=True)
    monkeypatch.setattr("tracecat.agent.preset.service.is_org_entitled", entitled)
    preset = await _tunneled_preset(
        session, svc_role, agent_preset_service, agent_preset_create_params
    )
    entitled.return_value = False

    preset = await agent_preset_service.update_preset(
        preset,
        AgentPresetUpdate(
            actions=["core.http_request"],
            tool_tunnels={"tools.test.test_action": "onprem"},
        ),
    )

    assert preset.tool_tunnels is None


@pytest.mark.anyio
async def test_compare_versions_reports_tool_tunnel_changes(
    session: AsyncSession,
    svc_role: Role,
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
    registry_actions: list[RegistryAction],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version that only reroutes a tool still shows up in the diff."""
    from tracecat.db.models import WorkspaceTunnel

    monkeypatch.setattr(
        "tracecat.agent.preset.service.is_org_entitled", AsyncMock(return_value=True)
    )
    assert svc_role.workspace_id is not None
    for name in ("onprem", "dmz"):
        session.add(
            WorkspaceTunnel(
                workspace_id=svc_role.workspace_id,
                name=name,
                endpoint="https://pangolin.example.com",
                client_id=f"client-{name}",
                encrypted_client_secret=b"x",
                allowed_targets=[],
            )
        )
    agent_preset_create_params.actions = ["tools.test.test_action"]
    agent_preset_create_params.tool_tunnels = {"tools.test.test_action": "onprem"}
    preset = await agent_preset_service.create_preset(agent_preset_create_params)
    version_1 = await agent_preset_service.get_current_version_for_preset(preset)

    await agent_preset_service.update_preset(
        preset, AgentPresetUpdate(tool_tunnels={"tools.test.test_action": "dmz"})
    )
    version_2 = await agent_preset_service.get_current_version_for_preset(preset)
    await agent_preset_service.update_preset(preset, AgentPresetUpdate(tool_tunnels={}))
    version_3 = await agent_preset_service.get_current_version_for_preset(preset)

    rerouted = await agent_preset_service.compare_versions(version_1, version_2)
    assert [
        (c.tool, c.old_value, c.new_value) for c in rerouted.tool_tunnel_changes
    ] == [("tools.test.test_action", "onprem", "dmz")]
    assert rerouted.total_changes == 1

    removed = await agent_preset_service.compare_versions(version_2, version_3)
    assert [
        (c.tool, c.old_value, c.new_value) for c in removed.tool_tunnel_changes
    ] == [("tools.test.test_action", "dmz", None)]


async def _resource_table(session: AsyncSession, role: Role, name: str) -> Table:
    return await TablesService(session=session, role=role).create_table(
        TableCreate(
            name=name, columns=[TableColumnCreate(name="title", type=SqlType.TEXT)]
        )
    )


async def _resource_skill(
    session: AsyncSession, role: Role, name: str, tables: list[str]
) -> SkillRead:
    skills = SkillService(session, role=role)
    skill = await skills.create_skill(SkillCreate(name=name))
    await _publish_skill_tables(skills, skill.id, name, tables)
    return skill


async def _publish_skill_tables(
    skills: SkillService, skill_id: uuid.UUID, name: str, tables: list[str]
) -> None:
    draft = await skills.get_draft(skill_id)
    assert draft is not None
    table_lines = "".join(f"      - name: {table}\n" for table in tables)
    await skills.patch_draft(
        skill_id=skill_id,
        params=SkillDraftPatch(
            base_revision=draft.draft_revision,
            operations=[
                SkillDraftUpsertTextFileOp(
                    path="SKILL.md",
                    content=(
                        f"---\nname: {name}\nmetadata:\n  resources:\n"
                        f"    tables:\n{table_lines}---\nUse the tables.\n"
                    ),
                )
            ],
        ),
    )
    await skills.publish_skill(skill_id)


@pytest.mark.anyio
async def test_preset_resource_bindings_version_and_merge_with_skills(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    assets = await _resource_table(session, svc_admin_role, "assets")
    skill = await _resource_skill(
        session, svc_admin_role, "asset-skill", ["assets", "alerts"]
    )
    write_alerts = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.WRITE
    )

    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "resource_bindings": [write_alerts],
                "skills": [AgentPresetSkillBindingBase(skill_id=skill.id)],
            }
        )
    )
    first_version_id = preset.current_version_id
    read = await service.build_preset_read(preset)
    assert [(b.name, b.access) for b in read.resource_bindings] == [
        ("alerts", ResourceAccess.WRITE)
    ]

    agent_config = await service._version_to_agent_config(
        await service.get_current_version_for_preset(preset)
    )
    # Preset write wins over the skill's read on the same table.
    assert agent_config.resource_bindings == [
        write_alerts,
        ResourceBinding(
            kind=ResourceKind.TABLE, resource_id=assets.id, access=ResourceAccess.READ
        ),
    ]

    preset = await service.update_preset(
        preset, AgentPresetUpdate(resource_bindings=[])
    )
    assert preset.current_version_id != first_version_id
    assert (await service.build_preset_read(preset)).resource_bindings == []
    first = await service.resources.for_version(first_version_id)
    assert first == [write_alerts]


@pytest.mark.anyio
async def test_unbinding_a_resource_prunes_its_approval_rules(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    await _resource_table(session, svc_admin_role, "assets")
    skill = await _resource_skill(session, svc_admin_role, "asset-skill", ["assets"])
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "resource_bindings": [
                    ResourceBinding(
                        kind=ResourceKind.TABLE,
                        resource_id=alerts.id,
                        access=ResourceAccess.READ,
                    )
                ],
                "skills": [AgentPresetSkillBindingBase(skill_id=skill.id)],
            }
        )
    )
    read = await service.build_preset_read(preset)
    [alerts_tool, *_] = read.resource_bindings[0].tools
    [assets_tool, *_] = read.skill_resource_bindings[0].tools
    old_alerts_name = alerts_tool.name.replace("alerts_", "old_alerts_")
    rules = {
        alerts_tool.name: True,
        old_alerts_name: True,
        assets_tool.name: True,
        "core.http_request": True,
    }
    preset = await service.update_preset(
        preset, AgentPresetUpdate(tool_approvals=rules)
    )
    read = await service.build_preset_read(preset)
    assert read.resource_bindings[0].tools[0].rule_names == [
        alerts_tool.name,
        old_alerts_name,
    ]

    preset = await service.update_preset(
        preset, AgentPresetUpdate(resource_bindings=[])
    )

    # Rules for the unbound table, under any name, are gone; skill ones stay.
    assert preset.tool_approvals == {
        assets_tool.name: True,
        "core.http_request": True,
    }


@pytest.mark.anyio
async def test_downgrading_a_binding_prunes_its_write_tool_rules(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    write = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.WRITE
    )
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(update={"resource_bindings": [write]})
    )
    [binding] = (await service.build_preset_read(preset)).resource_bindings
    tools = {tool.operation: tool.name for tool in binding.tools}
    rules = {tools["search_rows"]: True, tools["insert_row"]: True}
    preset = await service.update_preset(
        preset, AgentPresetUpdate(tool_approvals=rules)
    )

    # The builder resends every rule with the downgrade.
    preset = await service.update_preset(
        preset,
        AgentPresetUpdate(
            resource_bindings=[
                write.model_copy(update={"access": ResourceAccess.READ})
            ],
            tool_approvals=rules,
        ),
    )
    assert preset.tool_approvals == {tools["search_rows"]: True}

    # A write tool rule still stored is hidden on read.
    preset.tool_approvals = rules
    await session.flush()
    await session.refresh(preset)
    read = await service.build_preset_read(preset)
    assert read.tool_approvals == {tools["search_rows"]: True}


@pytest.mark.anyio
async def test_detaching_a_skill_keeps_rules_for_resources_bound_directly(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    await _resource_table(session, svc_admin_role, "assets")
    skill = await _resource_skill(
        session, svc_admin_role, "asset-skill", ["alerts", "assets"]
    )
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "resource_bindings": [
                    ResourceBinding(
                        kind=ResourceKind.TABLE,
                        resource_id=alerts.id,
                        access=ResourceAccess.READ,
                    )
                ],
                "skills": [AgentPresetSkillBindingBase(skill_id=skill.id)],
            }
        )
    )
    read = await service.build_preset_read(preset)
    [alerts_tool, *_] = read.resource_bindings[0].tools
    [assets_tool, *_] = next(
        b.tools for b in read.skill_resource_bindings if b.name == "assets"
    )
    rules = {alerts_tool.name: True, assets_tool.name: True}
    preset = await service.update_preset(
        preset, AgentPresetUpdate(tool_approvals=rules)
    )

    preset = await service.update_preset(
        preset, AgentPresetUpdate(skills=[], tool_approvals=rules)
    )

    # Only the skill's own table loses its rules.
    assert preset.tool_approvals == {alerts_tool.name: True}
    read = await service.build_preset_read(preset)
    assert read.tool_approvals == {alerts_tool.name: True}


async def _skill_tool_names(
    service: AgentPresetService, preset: AgentPreset
) -> dict[tuple[str | None, str], str]:
    read = await service.build_preset_read(preset)
    return {
        (binding.name, tool.operation): tool.name
        for binding in read.skill_resource_bindings
        for tool in binding.tools
    }


@pytest.mark.anyio
async def test_skill_dropping_a_resource_wipes_its_rules_on_following_presets(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    skills = SkillService(session, role=svc_admin_role)
    await _resource_table(session, svc_admin_role, "alerts")
    assets = await _resource_table(session, svc_admin_role, "assets")
    skill = await skills.create_skill(SkillCreate(name="alert-skill"))
    await _publish_skill_markdown(
        skills,
        skill.id,
        "---\nname: alert-skill\nmetadata:\n  resources:\n    tables:\n"
        "      - name: alerts\n        access: write\n"
        "      - name: assets\n        access: write\n---\nUse the tables.\n",
    )
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "resource_bindings": [
                    ResourceBinding(
                        kind=ResourceKind.TABLE,
                        resource_id=assets.id,
                        access=ResourceAccess.READ,
                    )
                ],
                "skills": [AgentPresetSkillBindingBase(skill_id=skill.id)],
            }
        )
    )
    tools = await _skill_tool_names(service, preset)
    rules = {
        tools["alerts", "insert_row"]: True,
        tools["assets", "search_rows"]: True,
        tools["assets", "insert_row"]: True,
        "core.http_request": True,
    }
    preset = await service.update_preset(
        preset, AgentPresetUpdate(tool_approvals=rules)
    )
    assert preset.tool_approvals == rules
    kept = {tools["assets", "search_rows"]: True, "core.http_request": True}

    await _publish_skill_markdown(
        skills, skill.id, "---\nname: alert-skill\n---\nNo tables.\n"
    )
    await session.refresh(preset)
    # The direct read binding keeps its rule; the skill's write rules go.
    assert preset.tool_approvals == kept

    await _publish_skill_markdown(
        skills, skill.id, _table_skill_markdown("alert-skill", "alerts", "write")
    )
    await session.refresh(preset)
    assert preset.tool_approvals == kept


@pytest.mark.anyio
async def test_skill_downgrading_a_resource_wipes_write_rules_on_managed_presets(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    skills = SkillService(session, role=svc_admin_role)
    await _resource_table(session, svc_admin_role, "alerts")
    skill = await skills.create_skill(SkillCreate(name="alert-skill"))
    await _publish_skill_markdown(
        skills, skill.id, _table_skill_markdown("alert-skill", "alerts", "write")
    )
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={"skills": [AgentPresetSkillBindingBase(skill_id=skill.id)]}
        )
    )
    tools = await _skill_tool_names(service, preset)
    rules = {
        tools["alerts", "search_rows"]: True,
        tools["alerts", "insert_row"]: True,
    }
    preset = await service.update_preset(
        preset, AgentPresetUpdate(tool_approvals=rules)
    )
    version_id = preset.current_version_id
    await mark_managed(
        session, svc_admin_role, SyncResourceType.AGENT_PRESET, preset.id
    )

    await _publish_skill_markdown(
        skills, skill.id, _table_skill_markdown("alert-skill", "alerts", "read")
    )
    await session.refresh(preset)
    assert preset.tool_approvals == {tools["alerts", "search_rows"]: True}
    # Versions are immutable snapshots.
    assert preset.current_version_id == version_id
    version = await service.get_current_version_for_preset(preset)
    assert version.tool_approvals == rules


@pytest.mark.anyio
async def test_skill_resource_queries_do_not_grow_with_skill_count(
    session: AsyncSession, svc_admin_role: Role
) -> None:
    await _resource_table(session, svc_admin_role, "alerts")
    await _resource_table(session, svc_admin_role, "assets")
    skills = [
        await _resource_skill(session, svc_admin_role, f"skill-{i}", [table])
        for i, table in enumerate(["alerts", "assets", "alerts"])
    ]
    version_ids = [
        version_id
        for version_id in await session.scalars(
            select(Skill.current_version_id).where(
                Skill.id.in_([skill.id for skill in skills])
            )
        )
        if version_id is not None
    ]
    resources = AgentPresetService(session=session, role=svc_admin_role).resources

    async def count_queries(skill_version_ids: list[uuid.UUID]) -> int:
        queries: list[str] = []

        def capture(
            conn: object,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            queries.append(statement)

        bind = session.get_bind()
        event.listen(bind, "before_cursor_execute", capture)
        try:
            await resources.skill_bindings(skill_version_ids)
        finally:
            event.remove(bind, "before_cursor_execute", capture)
        return len(queries)

    assert await count_queries(version_ids[:1]) == await count_queries(version_ids)
    assert len(await resources.skill_bindings(version_ids)) == 2


@pytest.mark.anyio
async def test_preset_resource_bindings_reject_unknown_and_duplicate(
    agent_preset_service: AgentPresetService,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    unknown = ResourceBinding(
        kind=ResourceKind.CASE, resource_id=uuid.uuid4(), access=ResourceAccess.READ
    )
    with pytest.raises(TracecatValidationError) as exc:
        await agent_preset_service.create_preset(
            agent_preset_create_params.model_copy(
                update={"resource_bindings": [unknown]}
            )
        )
    assert (exc.value.detail or {}).get("code") == "resource_bindings_not_found"

    with pytest.raises(TracecatValidationError) as exc:
        await agent_preset_service.resources.validate([unknown, unknown])
    assert (exc.value.detail or {}).get("code") == "duplicate_resource_bindings"


@pytest.mark.anyio
async def test_bedrock_preset_resource_binding_cap(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    bindings = [
        ResourceBinding(
            kind=ResourceKind.TABLE,
            resource_id=(await _resource_table(session, svc_admin_role, f"t{i}")).id,
            access=ResourceAccess.READ,
        )
        for i in range(BEDROCK_MAX_RESOURCE_BINDINGS + 1)
    ]
    params = agent_preset_create_params.model_copy(
        update={"model_provider": "bedrock", "resource_bindings": bindings}
    )

    with pytest.raises(TracecatValidationError) as exc:
        await service.create_preset(params)
    assert (exc.value.detail or {}).get(
        "code"
    ) == "bedrock_resource_binding_limit_exceeded"

    preset = await service.create_preset(
        params.model_copy(
            update={
                "slug": "bedrock-capped",
                "resource_bindings": bindings[:BEDROCK_MAX_RESOURCE_BINDINGS],
            }
        )
    )
    assert len((await service.build_preset_read(preset)).resource_bindings) == (
        BEDROCK_MAX_RESOURCE_BINDINGS
    )


@pytest.mark.anyio
async def test_missing_skill_table_drops_at_run_and_fails_only_when_skills_change(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    tables = TablesService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    assets = await _resource_table(session, svc_admin_role, "assets")
    skill = await _resource_skill(
        session, svc_admin_role, "asset-skill", ["alerts", "assets"]
    )
    skill_binding = AgentPresetSkillBindingBase(skill_id=skill.id)
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(update={"skills": [skill_binding]})
    )
    await tables.delete_table(assets)

    agent_config = await service._version_to_agent_config(
        await service.get_current_version_for_preset(preset)
    )
    assert agent_config.resource_bindings == [
        ResourceBinding(
            kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.READ
        )
    ]

    # An edit unrelated to skills carries the skill forward.
    previous_version_id = preset.current_version_id
    preset = await service.update_preset(
        preset, AgentPresetUpdate(instructions="Changed instructions.")
    )
    assert preset.current_version_id != previous_version_id

    # Adding the skill to another preset fails at save.
    other = await service.create_preset(
        agent_preset_create_params.model_copy(update={"slug": "no-skills"})
    )
    with pytest.raises(TracecatValidationError) as exc:
        await service.update_preset(other, AgentPresetUpdate(skills=[skill_binding]))
    assert (exc.value.detail or {}).get("code") == "skill_resources_unavailable"
    assert (exc.value.detail or {}).get("missing") == {"table": ["assets"]}


@pytest.mark.anyio
async def test_republished_skill_with_missing_table_keeps_skill_set_saves(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    skill = await _resource_skill(session, svc_admin_role, "asset-skill", ["alerts"])
    skill_binding = AgentPresetSkillBindingBase(skill_id=skill.id)
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(update={"skills": [skill_binding]})
    )
    await _publish_skill_tables(
        SkillService(session, role=svc_admin_role),
        skill.id,
        "asset-skill",
        ["alerts", "missing"],
    )

    # The UI always sends skills; the same set at a new version still saves.
    previous_version_id = preset.current_version_id
    preset = await service.update_preset(
        preset,
        AgentPresetUpdate(instructions="Changed instructions.", skills=[skill_binding]),
    )
    assert preset.current_version_id != previous_version_id

    agent_config = await service._version_to_agent_config(
        await service.get_current_version_for_preset(preset)
    )
    assert agent_config.resource_bindings == [
        ResourceBinding(
            kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.READ
        )
    ]


@pytest.mark.anyio
async def test_preset_read_lists_resource_tools_with_registry_approval_defaults(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _defaults(_self: object, actions: Iterable[str]) -> set[str]:
        return {"core.table.insert_row"} & set(actions)

    monkeypatch.setattr(
        PresetToolPolicyService, "registry_approval_defaults", _defaults
    )
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    await _resource_table(session, svc_admin_role, "assets")
    skill = await _resource_skill(session, svc_admin_role, "asset-skill", ["assets"])
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "resource_bindings": [
                    ResourceBinding(
                        kind=ResourceKind.TABLE,
                        resource_id=alerts.id,
                        access=ResourceAccess.WRITE,
                    )
                ],
                "skills": [AgentPresetSkillBindingBase(skill_id=skill.id)],
            }
        )
    )

    read = await service.build_preset_read(preset)
    [bound] = read.resource_bindings
    assert [
        (tool.operation, tool.access, tool.requires_approval) for tool in bound.tools
    ] == [
        ("search_rows", ResourceAccess.READ, False),
        ("lookup_rows", ResourceAccess.READ, False),
        ("insert_row", ResourceAccess.WRITE, True),
        ("update_row", ResourceAccess.WRITE, False),
    ]

    # Skill-declared resources are listed per skill, with their own tools.
    [from_skill] = read.skill_resource_bindings
    assert (from_skill.skill_id, from_skill.skill_name) == (skill.id, "asset-skill")
    assert (from_skill.name, from_skill.access) == ("assets", ResourceAccess.READ)
    assert [tool.operation for tool in from_skill.tools] == [
        "search_rows",
        "lookup_rows",
    ]
    assert all(
        tool.name.startswith("resource.table.assets_") for tool in from_skill.tools
    )

    version = await service.build_version_read(
        await service.get_current_version_for_preset(preset)
    )
    assert version.skill_resource_bindings == read.skill_resource_bindings


def _without_scopes(role: Role, *prefixes: str) -> Role:
    assert role.scopes is not None
    return role.model_copy(
        update={
            "scopes": frozenset(
                scope for scope in role.scopes if not scope.startswith(prefixes)
            )
        }
    )


@pytest.mark.anyio
async def test_binding_a_resource_needs_its_read_and_update_scopes(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    read_alerts = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.READ
    )
    write_alerts = read_alerts.model_copy(update={"access": ResourceAccess.WRITE})
    no_tables = AgentPresetService(
        session=session, role=_without_scopes(svc_admin_role, "table:")
    )
    with pytest.raises(ScopeDeniedError) as denied:
        await no_tables.create_preset(
            agent_preset_create_params.model_copy(
                update={"resource_bindings": [read_alerts]}
            )
        )
    assert denied.value.missing_scopes == ["table:read"]

    read_only = _without_scopes(svc_admin_role, "table:")
    assert read_only.scopes is not None
    read_only = read_only.model_copy(
        update={"scopes": read_only.scopes | {"table:read"}}
    )
    reader = AgentPresetService(session=session, role=read_only)
    with pytest.raises(ScopeDeniedError) as denied:
        await reader.create_preset(
            agent_preset_create_params.model_copy(
                update={"resource_bindings": [write_alerts]}
            )
        )
    assert denied.value.missing_scopes == ["table:update"]
    preset = await reader.create_preset(
        agent_preset_create_params.model_copy(
            update={"resource_bindings": [read_alerts]}
        )
    )
    with pytest.raises(ScopeDeniedError):
        await reader.update_preset(
            preset, AgentPresetUpdate(resource_bindings=[write_alerts])
        )

    # Editors without table scopes can still save the unchanged list.
    preset = await no_tables.update_preset(
        preset,
        AgentPresetUpdate(instructions="Changed.", resource_bindings=[read_alerts]),
    )
    assert await no_tables.resources.for_version(preset.current_version_id) == [
        read_alerts
    ]


@pytest.mark.anyio
async def test_attaching_a_skill_needs_scopes_for_its_resources(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    await _resource_table(session, svc_admin_role, "alerts")
    skill = await _resource_skill(session, svc_admin_role, "alert-skill", ["alerts"])
    no_tables = AgentPresetService(
        session=session, role=_without_scopes(svc_admin_role, "table:")
    )
    preset = await no_tables.create_preset(agent_preset_create_params)

    with pytest.raises(ScopeDeniedError) as denied:
        await no_tables.update_preset(
            preset,
            AgentPresetUpdate(skills=[AgentPresetSkillBindingBase(skill_id=skill.id)]),
        )
    assert denied.value.missing_scopes == ["table:read"]


@pytest.mark.anyio
async def test_carried_over_skill_with_missing_table_does_not_block_attach(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    await _resource_table(session, svc_admin_role, "assets")
    old = await _resource_skill(session, svc_admin_role, "alert-skill", ["alerts"])
    new = await _resource_skill(session, svc_admin_role, "asset-skill", ["assets"])
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={"skills": [AgentPresetSkillBindingBase(skill_id=old.id)]}
        )
    )
    await TablesService(session=session, role=svc_admin_role).delete_table(alerts)

    preset = await service.update_preset(
        preset,
        AgentPresetUpdate(
            skills=[
                AgentPresetSkillBindingBase(skill_id=old.id),
                AgentPresetSkillBindingBase(skill_id=new.id),
            ]
        ),
    )
    read = await service.build_preset_read(preset)
    assert [b.name for b in read.skill_resource_bindings] == ["assets"]


@pytest.mark.anyio
async def test_skill_table_reference_matches_stored_lowercase_name(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    customers = await _resource_table(session, svc_admin_role, "Customers")
    assert customers.name == "customers"
    skill = await _resource_skill(
        session, svc_admin_role, "customer-skill", ["Customers"]
    )
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={"skills": [AgentPresetSkillBindingBase(skill_id=skill.id)]}
        )
    )
    agent_config = await service._version_to_agent_config(
        await service.get_current_version_for_preset(preset)
    )
    assert agent_config.resource_bindings == [
        ResourceBinding(
            kind=ResourceKind.TABLE,
            resource_id=customers.id,
            access=ResourceAccess.READ,
        )
    ]


@pytest.mark.anyio
async def test_preset_read_hides_resource_names_from_non_readers(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    binding = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.READ
    )
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(update={"resource_bindings": [binding]})
    )

    no_tables = AgentPresetService(
        session=session, role=_without_scopes(svc_admin_role, "table:")
    )
    [hidden] = (await no_tables.build_preset_read(preset)).resource_bindings
    assert (hidden.resource_id, hidden.name, hidden.tools) == (alerts.id, None, [])


@pytest.mark.anyio
async def test_create_preset_drops_rules_for_unbound_resources(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    bound = ResourceBinding(
        kind=ResourceKind.TABLE, resource_id=alerts.id, access=ResourceAccess.READ
    )
    probe = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={"slug": "probe", "resource_bindings": [bound]}
        )
    )
    [tool, *_] = (await service.build_preset_read(probe)).resource_bindings[0].tools

    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={"tool_approvals": {tool.name: True, "core.http_request": True}}
        )
    )
    assert preset.tool_approvals == {"core.http_request": True}


async def _publish_skill_markdown(
    skills: SkillService, skill_id: uuid.UUID, content: str
) -> None:
    draft = await skills.get_draft(skill_id)
    assert draft is not None
    await skills.patch_draft(
        skill_id=skill_id,
        params=SkillDraftPatch(
            base_revision=draft.draft_revision,
            operations=[SkillDraftUpsertTextFileOp(path="SKILL.md", content=content)],
        ),
    )
    await skills.publish_skill(skill_id)


def _table_skill_markdown(name: str, table: str, access: str) -> str:
    return (
        f"---\nname: {name}\nmetadata:\n  resources:\n    tables:\n"
        f"      - name: {table}\n        access: {access}\n---\nUse the table.\n"
    )


@pytest.mark.anyio
async def test_publishing_a_skill_needs_scopes_for_new_declarations(
    session: AsyncSession, svc_admin_role: Role
) -> None:
    await _resource_table(session, svc_admin_role, "alerts")
    admin = SkillService(session, role=svc_admin_role)
    skill = await admin.create_skill(SkillCreate(name="alert-skill"))
    await _publish_skill_markdown(
        admin, skill.id, _table_skill_markdown("alert-skill", "Alerts", "read")
    )
    read_only = _without_scopes(svc_admin_role, "table:")
    assert read_only.scopes is not None
    reader = SkillService(
        session,
        role=read_only.model_copy(update={"scopes": read_only.scopes | {"table:read"}}),
    )

    # Unchanged declarations republish for any editor.
    await _publish_skill_markdown(
        reader, skill.id, _table_skill_markdown("alert-skill", "Alerts", "read")
    )
    # Upgrading to write, under any spelling of the name, needs table:update.
    with pytest.raises(ScopeDeniedError) as denied:
        await _publish_skill_markdown(
            reader, skill.id, _table_skill_markdown("alert-skill", "alerts", "write")
        )
    assert denied.value.missing_scopes == ["table:update"]

    # Tables that do not exist bind nothing, so they are not checked.
    await _publish_skill_markdown(
        reader, skill.id, _table_skill_markdown("alert-skill", "missing", "write")
    )


@pytest.mark.anyio
async def test_restoring_a_skill_version_keeps_and_checks_its_resources(
    session: AsyncSession, svc_admin_role: Role
) -> None:
    await _resource_table(session, svc_admin_role, "alerts")
    admin = SkillService(session, role=svc_admin_role)
    skill = await admin.create_skill(SkillCreate(name="alert-skill"))
    await _publish_skill_markdown(
        admin, skill.id, _table_skill_markdown("alert-skill", "alerts", "write")
    )
    written = await admin.get_skill(skill.id)
    assert written is not None and written.current_version_id is not None
    write_version_id = written.current_version_id
    await _publish_skill_markdown(
        admin, skill.id, _table_skill_markdown("alert-skill", "alerts", "read")
    )

    no_tables = SkillService(session, role=_without_scopes(svc_admin_role, "table:"))
    with pytest.raises(ScopeDeniedError):
        await no_tables.restore_version(skill_id=skill.id, version_id=write_version_id)

    await admin.restore_version(skill_id=skill.id, version_id=write_version_id)
    restored = await admin.get_skill(skill.id)
    assert restored is not None
    resources = await session.scalar(
        select(SkillVersion.resources).where(
            SkillVersion.id == restored.current_version_id
        )
    )
    assert resources == {
        "tables": [{"name": "alerts", "access": "write"}],
        "cases": [],
    }


@pytest.mark.anyio
async def test_restoring_a_preset_version_needs_scopes_for_its_bindings(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    case = await CasesService(session=session, role=svc_admin_role).create_case(
        CaseCreate(
            summary="Phishing report",
            description="Reported by a user",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    write_case = ResourceBinding(
        kind=ResourceKind.CASE, resource_id=case.id, access=ResourceAccess.WRITE
    )
    admin = AgentPresetService(session=session, role=svc_admin_role)
    preset = await admin.create_preset(
        agent_preset_create_params.model_copy(
            update={"resource_bindings": [write_case]}
        )
    )
    with_binding = await admin.get_current_version_for_preset(preset)
    preset = await admin.update_preset(preset, AgentPresetUpdate(resource_bindings=[]))

    case_reader = _without_scopes(svc_admin_role, "case:update")
    with pytest.raises(ScopeDeniedError) as denied:
        await AgentPresetService(session=session, role=case_reader).restore_version(
            preset, with_binding
        )
    assert denied.value.missing_scopes == ["case:update"]

    preset = await admin.restore_version(preset, with_binding)
    assert await admin.resources.for_version(preset.current_version_id) == [write_case]


@pytest.mark.anyio
async def test_reads_drop_approval_rules_of_deleted_resources(
    session: AsyncSession,
    svc_admin_role: Role,
    agent_preset_create_params: AgentPresetCreate,
) -> None:
    cases = CasesService(session=session, role=svc_admin_role)
    case = await cases.create_case(
        CaseCreate(
            summary="Phishing report",
            description="Reported by a user",
            status=CaseStatus.NEW,
            priority=CasePriority.MEDIUM,
            severity=CaseSeverity.LOW,
        )
    )
    service = AgentPresetService(session=session, role=svc_admin_role)
    preset = await service.create_preset(
        agent_preset_create_params.model_copy(
            update={
                "resource_bindings": [
                    ResourceBinding(
                        kind=ResourceKind.CASE,
                        resource_id=case.id,
                        access=ResourceAccess.READ,
                    )
                ]
            }
        )
    )
    [binding] = (await service.build_preset_read(preset)).resource_bindings
    rule = binding.tools[0].name
    preset = await service.update_preset(
        preset,
        AgentPresetUpdate(tool_approvals={rule: True, "core.http_request": True}),
    )

    await cases.delete_case(case)
    await session.refresh(preset)

    # Stored until the next save; reads must not show it.
    assert preset.tool_approvals is not None and rule in preset.tool_approvals
    preset_read = await service.build_preset_read(preset)
    assert preset_read.resource_bindings == []
    assert preset_read.tool_approvals == {"core.http_request": True}
    version = await service.get_current_version_for_preset(preset)
    assert version is not None
    version_read = await service.build_version_read(version)
    assert version_read.tool_approvals == {"core.http_request": True}


@pytest.mark.anyio
async def test_tool_policy_preview_counts_and_reports_over_limit(
    session: AsyncSession,
    svc_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerts = await _resource_table(session, svc_admin_role, "alerts")
    await _resource_table(session, svc_admin_role, "assets")
    asset_skill = await _resource_skill(
        session, svc_admin_role, "asset-skill", ["assets"]
    )
    alert_skill = await _resource_skill(
        session, svc_admin_role, "alert-skill", ["alerts"]
    )
    service = AgentPresetService(session=session, role=svc_admin_role)
    alerts_binding = [
        ResourceBinding(
            kind=ResourceKind.TABLE,
            resource_id=alerts.id,
            access=ResourceAccess.WRITE,
        )
    ]

    # Four tools for write on alerts, two for the skill's read on assets.
    preview = await service.preview_tool_policy(
        AgentPresetToolPolicyPreview(
            skill_ids=[asset_skill.id], resource_bindings=alerts_binding
        )
    )
    assert preview.resource_tool_count == 6

    # Overlapping table deduplicates to 4 tools and reports counts over the limit.
    monkeypatch.setattr(config, "TRACECAT__AGENT_MAX_TOOLS", 1)
    over_limit = await service.preview_tool_policy(
        AgentPresetToolPolicyPreview(
            skill_ids=[alert_skill.id], resource_bindings=alerts_binding
        )
    )
    assert over_limit.max_tools == 1
    assert over_limit.resource_tool_count == 4


@pytest.fixture
def builtin_content_pack_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn on the flag that default-model inheritance ships behind."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )


@pytest.mark.anyio
async def test_preset_model_inheritance_refused_when_flag_off(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without builtin-content-pack, nothing starts inheriting the default model."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    service = AgentPresetService(session=session, role=svc_admin_role)

    with pytest.raises(TracecatValidationError) as create_exc:
        await service.create_preset(
            AgentPresetCreate(
                name="Inherited triage",
                slug="inherited-triage",
                inherit_default_model=True,
            )
        )
    assert create_exc.value.detail == {"code": "inherit_default_model_disabled"}

    pinned = await service.create_preset(
        AgentPresetCreate(
            name="Pinned triage",
            slug="pinned-triage",
            model_name="gpt-4o-mini",
            model_provider="openai",
        )
    )
    with pytest.raises(TracecatValidationError) as update_exc:
        await service.update_preset(
            pinned, AgentPresetUpdate(inherit_default_model=True)
        )
    assert update_exc.value.detail == {"code": "inherit_default_model_disabled"}
    assert pinned.model_name == "gpt-4o-mini"


@pytest.mark.anyio
async def test_sync_import_refuses_inheriting_presets_when_flag_off(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync import of inherit_default_model: true is gated like the API."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    workspace_service = WorkspaceSyncService(
        session,
        role=svc_admin_role,
        provider=VcsProvider.GITHUB,
    )
    spec = WorkspaceSpec(
        agent_presets={
            "p1": AgentPresetResourceSpec(
                id="p1",
                slug="inheriting",
                name="Inheriting",
                inherit_default_model=True,
            )
        }
    )

    with pytest.raises(TracecatValidationError) as exc:
        await AgentPresetAdapter().import_specs(workspace_service, spec)
    assert exc.value.detail == {"code": "inherit_default_model_disabled"}
    assert (
        await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_workspace.id,
                AgentPreset.slug == "inheriting",
            )
        )
        is None
    )


@pytest.mark.anyio
async def test_sync_import_accepts_existing_inheriting_preset_export_when_flag_off(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    builtin_content_pack_on: None,
) -> None:
    preset_service = AgentPresetService(session=session, role=svc_admin_role)
    await preset_service.create_preset(
        AgentPresetCreate(
            name="Inherited triage",
            slug="inherited-triage",
            inherit_default_model=True,
        )
    )
    workspace_service = WorkspaceSyncService(
        session,
        role=svc_admin_role,
        provider=VcsProvider.GITHUB,
    )
    adapter = AgentPresetAdapter()
    projection = await adapter.project(workspace_service)
    spec = WorkspaceSpec(
        agent_presets=cast(dict[str, AgentPresetResourceSpec], projection.specs)
    )

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())

    imported = await adapter.import_specs(workspace_service, spec)

    assert len(imported) == 1
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_workspace.id,
            AgentPreset.slug == "inherited-triage",
        )
    )
    assert preset is not None
    assert is_inherited_model(preset.model_name, preset.model_provider)


@pytest.mark.anyio
async def test_sync_import_cannot_change_pinned_preset_to_inheriting_when_flag_off(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    builtin_content_pack_on: None,
) -> None:
    preset_service = AgentPresetService(session=session, role=svc_admin_role)
    await preset_service.create_preset(
        AgentPresetCreate(
            name="Pinned triage",
            slug="pinned-triage",
            model_name="gpt-4o-mini",
            model_provider="openai",
        )
    )
    workspace_service = WorkspaceSyncService(
        session,
        role=svc_admin_role,
        provider=VcsProvider.GITHUB,
    )
    adapter = AgentPresetAdapter()
    projection = await adapter.project(workspace_service)
    source_id, exported_spec = next(
        (source_id, cast(AgentPresetResourceSpec, spec))
        for source_id, spec in projection.specs.items()
        if cast(AgentPresetResourceSpec, spec).slug == "pinned-triage"
    )
    inheriting_spec = exported_spec.model_copy(
        update={
            "inherit_default_model": True,
            "catalog_id": None,
            "model_name": None,
            "model_provider": None,
            "base_url": None,
        }
    )
    incoming = WorkspaceSpec(agent_presets={source_id: inheriting_spec})

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())

    with pytest.raises(TracecatValidationError) as exc:
        await adapter.import_specs(workspace_service, incoming)
    assert exc.value.detail == {"code": "inherit_default_model_disabled"}
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_workspace.id,
            AgentPreset.slug == "pinned-triage",
        )
    )
    assert preset is not None
    assert not is_inherited_model(preset.model_name, preset.model_provider)


@pytest.mark.anyio
async def test_inheriting_preset_stays_editable_when_flag_off(
    session: AsyncSession,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    monkeypatch: pytest.MonkeyPatch,
    builtin_content_pack_on: None,
) -> None:
    """A preset that already inherits can still be saved after the flag is off."""
    service = AgentPresetService(session=session, role=svc_admin_role)
    preset = await service.create_preset(
        AgentPresetCreate(
            name="Inherited triage",
            slug="inherited-triage",
            inherit_default_model=True,
        )
    )
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())

    updated = await service.update_preset(
        preset,
        AgentPresetUpdate(inherit_default_model=True, instructions="Be brief."),
    )

    assert is_inherited_model(updated.model_name, updated.model_provider)
    assert updated.instructions == "Be brief."


@pytest.mark.anyio
async def test_preset_inherit_default_model_lifecycle_and_runtime_resolution(
    session: AsyncSession,
    svc_organization: Organization,
    svc_workspace: Workspace,
    svc_admin_role: Role,
    builtin_content_pack_on: None,
) -> None:
    """Inheriting presets store no model, track org default changes, and fail cleanly when unset or disabled."""
    service = AgentPresetService(session=session, role=svc_admin_role)

    # Create with inherit_default_model=True when no org default exists at all.
    preset = await service.create_preset(
        AgentPresetCreate(
            name="Inherited triage",
            slug="inherited-triage",
            inherit_default_model=True,
        )
    )
    assert is_inherited_model(preset.model_name, preset.model_provider) is True
    assert preset.model_name == INHERITED_MODEL_SENTINEL
    assert preset.model_provider == INHERITED_MODEL_SENTINEL
    assert preset.catalog_id is None

    read = await service.build_preset_read(preset)
    assert read.inherit_default_model is True
    assert read.model_name is None
    assert read.model_provider is None

    # Running with no org default raises a coded error naming what to set.
    with pytest.raises(PresetDefaultModelUnavailableError) as no_default_exc:
        await service.resolve_agent_preset_config(preset_id=preset.id)
    assert no_default_exc.value.detail == {"code": "default_model_not_set"}
    assert "organization agent settings" in str(no_default_exc.value)

    # Seed two org-enabled models, set model_a as org default.
    model_a = AgentCatalog(
        organization_id=None,
        custom_provider_id=None,
        model_provider="openai",
        model_name="gpt-5-mini",
        model_metadata={},
    )
    model_b = AgentCatalog(
        organization_id=None,
        custom_provider_id=None,
        model_provider="anthropic",
        model_name="claude-sonnet-4-6",
        model_metadata={},
    )
    session.add_all([model_a, model_b])
    await session.flush()
    session.add_all(
        [
            AgentModelAccess(
                organization_id=svc_organization.id,
                workspace_id=None,
                catalog_id=model_a.id,
            ),
            AgentModelAccess(
                organization_id=svc_organization.id,
                workspace_id=None,
                catalog_id=model_b.id,
            ),
        ]
    )
    default_setting = OrganizationSetting(
        organization_id=svc_organization.id,
        key="agent_default_model_catalog_id",
        value=f'"{model_a.id}"'.encode(),
        value_type="json",
        is_encrypted=False,
    )
    session.add(default_setting)
    await session.commit()

    # Runtime resolves model_a.
    resolved_a = await service.resolve_agent_preset_config(preset_id=preset.id)
    assert resolved_a.model_name == "gpt-5-mini"
    assert resolved_a.model_provider == "openai"
    assert resolved_a.catalog_id == model_a.id

    # Restrict workspace access to only model_b -> default model_a is not enabled here.
    session.add(
        AgentModelAccess(
            organization_id=svc_organization.id,
            workspace_id=svc_workspace.id,
            catalog_id=model_b.id,
        )
    )
    await session.commit()

    with pytest.raises(PresetDefaultModelUnavailableError) as not_enabled_exc:
        await service.resolve_agent_preset_config(preset_id=preset.id)
    assert not_enabled_exc.value.detail is not None
    assert not_enabled_exc.value.detail["code"] == "default_model_not_enabled"
    assert "workspace agent model settings" in str(not_enabled_exc.value)

    # Change org default to model_b -> next run picks up model_b automatically.
    default_setting.value = f'"{model_b.id}"'.encode()
    await session.commit()

    resolved_b = await service.resolve_agent_preset_config(preset_id=preset.id)
    assert resolved_b.model_name == "claude-sonnet-4-6"
    assert resolved_b.model_provider == "anthropic"
    assert resolved_b.catalog_id == model_b.id

    # Updating explicit model fields without turning inherit off fails.
    with pytest.raises(TracecatValidationError) as conflict_exc:
        await service.update_preset(
            preset,
            AgentPresetUpdate(
                model_name="claude-sonnet-4-6", model_provider="anthropic"
            ),
        )
    assert conflict_exc.value.detail == {"code": "inherit_default_model_conflict"}

    # Turning inherit off without supplying a model fails.
    with pytest.raises(TracecatValidationError) as required_exc:
        await service.update_preset(
            preset, AgentPresetUpdate(inherit_default_model=False)
        )
    assert required_exc.value.detail == {"code": "preset_model_required"}

    # Switching inherit off with an enabled catalog model cuts version 2.
    pinned = await service.update_preset(
        preset,
        AgentPresetUpdate(
            inherit_default_model=False,
            catalog_id=model_b.id,
            model_name=model_b.model_name,
            model_provider=model_b.model_provider,
        ),
    )
    assert is_inherited_model(pinned.model_name, pinned.model_provider) is False
    assert pinned.model_name == "claude-sonnet-4-6"
    assert pinned.catalog_id == model_b.id

    # Switching back to inherit clears model fields and cuts version 3.
    reinherited = await service.update_preset(
        pinned, AgentPresetUpdate(inherit_default_model=True)
    )
    assert (
        is_inherited_model(reinherited.model_name, reinherited.model_provider) is True
    )
    assert reinherited.model_name == INHERITED_MODEL_SENTINEL
    assert reinherited.model_provider == INHERITED_MODEL_SENTINEL
    assert reinherited.catalog_id is None

    reinherited_read = await service.build_preset_read(reinherited)
    assert reinherited_read.inherit_default_model is True
    assert reinherited_read.model_name is None
    assert reinherited_read.model_provider is None

    versions = (
        await service.list_versions(preset.id, CursorPaginationParams(limit=10))
    ).items
    assert len(versions) == 3
    v2 = await service.get_version(versions[1].id)
    v3 = await service.get_version(versions[0].id)
    assert v2 is not None and v3 is not None
    diff = await service.compare_versions(v2, v3)
    assert any(c.field == "inherit_default_model" for c in diff.scalar_changes)
