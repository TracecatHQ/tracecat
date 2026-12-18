"""Acceptance contract for expanded workspace sync resources.

These tests encode the all-config-resource QA plan for the workspace sync
resource adapter and reconciler implementations.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from tracecat_ee.secrets.references.service import SecretReferencesService

from tests.support.fake_vcs import FakeVcsServer
from tracecat import config
from tracecat.agent.catalog.enums import ReasoningLevel
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES, SERVICE_PRINCIPAL_SCOPES
from tracecat.cases.durations.conversion import to_change_anchor
from tracecat.cases.durations.move_activities import move_definitions
from tracecat.cases.durations.schemas import (
    CaseDurationChangeAnchor,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
)
from tracecat.cases.durations.storage import (
    PLACEHOLDER_TIMESTAMP_PATH,
    StoredAnchor,
    anchor_columns,
    read_stored_anchors,
)
from tracecat.cases.enums import CaseClosureProperty, CaseEventType
from tracecat.db.models import (
    Action,
    AgentCatalog,
    AgentCustomProvider,
    AgentModelAccess,
    AgentPreset,
    AgentPresetSkill,
    AgentPresetVersion,
    AgentPresetVersionSkill,
    CaseDropdownDefinition,
    CaseDropdownOption,
    CaseDurationDefinition,
    CaseFields,
    CaseTag,
    CaseTrigger,
    Form,
    FormSubmission,
    ManagedResource,
    MCPIntegration,
    OrganizationSecretStore,
    Secret,
    Skill,
    SkillDraftFile,
    SkillVersion,
    Table,
    Webhook,
    Workflow,
    Workspace,
    WorkspaceSecretStoreAuthorization,
    WorkspaceSyncResourceMapping,
    WorkspaceVariable,
)
from tracecat.dsl.common import DSLInput
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    ScopeDeniedError,
    TracecatCredentialsError,
    TracecatValidationError,
)
from tracecat.forms.enums import FormStatus
from tracecat.forms.schemas import FormConfig
from tracecat.forms.service import stored_form_config
from tracecat.git.types import GitUrl
from tracecat.integrations.enums import MCPAuthType
from tracecat.logger import logger
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.lock.types import RegistryLock
from tracecat.secrets.enums import SecretSource
from tracecat.secrets.schemas import AwsSecretReferenceUpdate, SecretKeyValue
from tracecat.secrets.service import SecretsService, build_external_secret_reference
from tracecat.sync import PullDiagnostic, PullOptions, PullResult, PushStatus
from tracecat.tables.schemas import TableUpdate
from tracecat.tables.service import BaseTablesService
from tracecat.tiers.enums import Entitlement
from tracecat.workflow.store.import_service import WorkflowImportService
from tracecat.workflow.store.schemas import (
    SecretStoreMappingSelection,
    WorkflowSyncPullRequest,
)
from tracecat.workspace_sync.adapters import (
    AGENT_PRESET_RESOURCE_ADAPTER,
    RESOURCE_ADAPTERS_BY_TYPE,
    SECRET_METADATA_RESOURCE_ADAPTER,
    TABLE_RESOURCE_ADAPTER,
    WORKSPACE_RESOURCE_ADAPTERS,
)
from tracecat.workspace_sync.adapters.base import VersionedSlug
from tracecat.workspace_sync.adapters.case_duration import _load_names
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider
from tracecat.workspace_sync.importer import WorkspaceResourceImportService
from tracecat.workspace_sync.operations.domain import DurableSyncService
from tracecat.workspace_sync.operations.schemas import PreparedSync, SyncOperationCreate
from tracecat.workspace_sync.operations.types import StaleSyncPreviewError
from tracecat.workspace_sync.resources import workflow_references
from tracecat.workspace_sync.schemas import (
    AGENT_PRESET_ROOT,
    CASE_CLOSURE_REQUIREMENTS_ROOT,
    CASE_DROPDOWN_ROOT,
    CASE_DURATION_ROOT,
    CASE_FIELD_ROOT,
    CASE_TAG_ROOT,
    MANIFEST_FILENAME,
    SECRET_METADATA_ROOT,
    SKILL_ROOT,
    TABLE_ROOT,
    VARIABLE_ROOT,
    WORKFLOW_ROOT,
    AgentPresetResourceSpec,
    AgentPresetSubagentRef,
    CaseDurationResourceSpec,
    McpIntegrationHint,
    ResourceRef,
    SecretMetadataResourceSpec,
    SkillFileSpec,
    SkillResourceSpec,
    WorkflowResourceSpec,
    WorkspaceManifest,
    WorkspaceProjection,
    WorkspaceRemoteSnapshot,
    WorkspaceSpec,
    WorkspaceSyncExportPreviewRequest,
    WorkspaceSyncExportRequest,
)
from tracecat.workspace_sync.serialization import (
    canonical_json_text,
    serialize_yaml_model,
)
from tracecat.workspace_sync.service import WorkspaceSyncService
from tracecat.workspace_sync.transport import VcsTreeSnapshot

if TYPE_CHECKING:
    from loguru import Record


EXPECTED_RESOURCE_ROOTS = {
    "workflows": f"{WORKFLOW_ROOT}/",
    "agent_presets": f"{AGENT_PRESET_ROOT}/",
    "skills": f"{SKILL_ROOT}/",
    "tables": f"{TABLE_ROOT}/",
    "case_tags": f"{CASE_TAG_ROOT}/",
    "case_fields": f"{CASE_FIELD_ROOT}/",
    "case_dropdowns": f"{CASE_DROPDOWN_ROOT}/",
    "case_closure_requirements": f"{CASE_CLOSURE_REQUIREMENTS_ROOT}/",
    "case_durations": f"{CASE_DURATION_ROOT}/",
    "variables": f"{VARIABLE_ROOT}/",
    "secret_metadata": f"{SECRET_METADATA_ROOT}/",
}


@dataclass(frozen=True)
class LegacyUpgradeHarness:
    """Shared fixture state for the legacy-repo upgrade acceptance tests.

    Each upgrade test drives the same flow: a ``source`` workspace owns the repo
    and publishes the expanded format, while a ``target`` workspace consumes it.
    Both services talk to the same in-memory ``fake_vcs`` server, which was
    seeded at ``legacy_commit_sha`` with the pre-upgrade workflow-only layout.
    """

    git_url: GitUrl
    fake_vcs: FakeVcsServer
    source_service: WorkspaceSyncService
    target_service: WorkspaceSyncService
    target_role: Role
    legacy_commit_sha: str


@pytest.fixture
def workspace_sync_service() -> WorkspaceSyncService:
    session = AsyncMock()
    role = Role(
        type="service",
        service_id="tracecat-api",
        workspace_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        scopes=SERVICE_PRINCIPAL_SCOPES["tracecat-api"],
    )
    service = WorkspaceSyncService(session=session, role=role)
    # The mocked session cannot answer the managed resource lookup.
    service._managed_ids_by_type = AsyncMock(return_value={})
    return service


def test_every_sync_resource_type_is_adapter_backed() -> None:
    """Invariant: SyncResourceType is exactly the adapter registry's domain."""
    assert set(RESOURCE_ADAPTERS_BY_TYPE) == set(SyncResourceType)
    assert len(RESOURCE_ADAPTERS_BY_TYPE) == len(WORKSPACE_RESOURCE_ADAPTERS)


def test_agent_preset_mcp_hint_contract_keeps_refs_as_strings() -> None:
    """Canonical writes keep the authoritative MCP refs as plain strings."""
    source_id = uuid.uuid4()
    spec = AgentPresetResourceSpec(
        id="qa-mcp-contract",
        slug="qa-mcp-contract",
        name="QA MCP contract",
        mcp_integrations=[str(source_id)],
        mcp_integration_hints={
            source_id: McpIntegrationHint(
                slug="linear_mcp",
                server_type="http",
                auth_type="OAUTH2",
                name="Linear",
            )
        },
    )

    exported = yaml.safe_load(serialize_yaml_model(spec))
    assert exported["mcp_integrations"] == [str(source_id)]
    assert exported["mcp_integration_hints"][str(source_id)]["slug"] == "linear_mcp"


@pytest.mark.anyio
@pytest.mark.parametrize("use_in_chat", [False, True])
async def test_agent_chat_metadata_cross_workspace_git_round_trip(
    session: AsyncSession,
    svc_role: Role,
    use_in_chat: bool,
) -> None:
    repo_url = "git+ssh://git@github.com/TracecatHQ/qa-agent-chat-sync.git"
    git_url = GitUrl(host="github.com", org="TracecatHQ", repo="qa-agent-chat-sync")
    fake_vcs = FakeVcsServer()
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session, workspace_id=svc_role.workspace_id, repo_url=repo_url
    )
    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="qa-agent-chat-target",
        repo_url=repo_url,
    )
    source_service = WorkspaceSyncService(
        session=session, role=svc_role, transport_factory=fake_vcs.transport_factory
    )
    source_snapshot, diagnostics = await source_service.parse_files(
        _combined_git_tree(
            _agent_preset_git_tree(
                source_id="qa-default",
                slug="qa-default",
                name="QA default",
                use_in_chat=use_in_chat,
                is_workspace_default=True,
            ),
            _agent_preset_git_tree(
                source_id="qa-legacy", slug="qa-legacy", name="QA legacy"
            ),
        )
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(source_snapshot.spec)
    source_presets = {
        preset.slug: preset
        for preset in await session.scalars(
            select(AgentPreset).where(AgentPreset.workspace_id == svc_role.workspace_id)
        )
    }
    assert source_presets["qa-legacy"].use_in_chat is False

    exported = await source_service.export_workspace(
        WorkspaceSyncExportRequest(
            message="Export agent chat metadata",
            branch="sync/agent-chat",
            create_pr=False,
        )
    )
    assert exported.commit.sha is not None
    files = fake_vcs.repo_files(git_url, ref=exported.commit.sha)
    default_spec = yaml.safe_load(files[f"{AGENT_PRESET_ROOT}/qa-default/preset.yml"])
    legacy_spec = yaml.safe_load(files[f"{AGENT_PRESET_ROOT}/qa-legacy/preset.yml"])
    assert default_spec["use_in_chat"] is use_in_chat
    assert default_spec["is_workspace_default"] is True
    assert legacy_spec["use_in_chat"] is False
    assert legacy_spec["is_workspace_default"] is False
    exported_snapshot, diagnostics = await source_service.parse_files(files)
    assert diagnostics == []

    target_service = WorkspaceSyncService(
        session=session, role=target_role, transport_factory=fake_vcs.transport_factory
    )
    pulled = await target_service.pull(
        options=PullOptions(commit_sha=exported.commit.sha)
    )
    assert pulled.success is True
    target_presets = {
        preset.slug: preset
        for preset in await session.scalars(
            select(AgentPreset).where(
                AgentPreset.workspace_id == target_role.workspace_id
            )
        )
    }
    assert target_presets["qa-default"].use_in_chat is use_in_chat
    assert target_presets["qa-legacy"].use_in_chat is False
    target_default = await session.scalar(
        select(Workspace.default_agent_preset_id).where(
            Workspace.id == target_role.workspace_id
        )
    )
    assert target_default == target_presets["qa-default"].id
    assert target_default != source_presets["qa-default"].id
    projection = await target_service.project_workspace()
    assert projection.spec.agent_presets == exported_snapshot.spec.agent_presets


@pytest.mark.anyio
@pytest.mark.parametrize(
    (
        "use_in_chat",
        "default_flag",
        "previous_default",
        "expected_chat",
        "expected_default",
    ),
    [
        (None, None, "qa-imported", True, "qa-imported"),
        (None, None, None, True, None),
        (False, False, "qa-imported", False, None),
        (True, True, "qa-unrelated", True, "qa-imported"),
        (False, False, "qa-unrelated", False, "qa-unrelated"),
        (False, True, None, False, "qa-imported"),
    ],
)
async def test_agent_chat_metadata_pull_preserves_versions_and_partial_defaults(
    session: AsyncSession,
    svc_role: Role,
    use_in_chat: bool | None,
    default_flag: bool | None,
    previous_default: str | None,
    expected_chat: bool,
    expected_default: str | None,
) -> None:
    repo_url = "git+ssh://git@github.com/TracecatHQ/qa-agent-chat-pull.git"
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session, workspace_id=svc_role.workspace_id, repo_url=repo_url
    )
    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(
        WorkspaceSpec(
            agent_presets={
                slug: AgentPresetResourceSpec(
                    id=slug, slug=slug, name=slug, use_in_chat=True
                )
                for slug in ("qa-imported", "qa-unrelated")
            }
        )
    )
    presets = {
        preset.slug: preset
        for preset in await session.scalars(
            select(AgentPreset).where(AgentPreset.workspace_id == svc_role.workspace_id)
        )
    }
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == svc_role.workspace_id)
    )
    assert workspace is not None
    workspace.default_agent_preset_id = (
        presets[previous_default].id if previous_default else None
    )
    await session.commit()
    version_id = presets["qa-imported"].current_version_id
    transport = AsyncMock()
    transport.read_files.return_value = VcsTreeSnapshot(
        commit_sha="a" * 40,
        tree_sha="tree-sha",
        files=_agent_preset_git_tree(
            source_id="qa-imported",
            slug="qa-imported",
            name="qa-imported",
            use_in_chat=use_in_chat,
            is_workspace_default=default_flag,
        ),
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        preview = await service.pull(
            options=PullOptions(commit_sha="a" * 40, dry_run=True)
        )
        assert preview.success is True
        preview_diff = "\n".join(diff.diff for diff in preview.resource_diffs or [])
        if use_in_chat is None:
            assert "use_in_chat" not in preview_diff
        if default_flag is None:
            assert "is_workspace_default" not in preview_diff
        await session.refresh(workspace)
        await session.refresh(presets["qa-imported"])
        assert workspace.default_agent_preset_id == (
            presets[previous_default].id if previous_default else None
        )
        assert presets["qa-imported"].use_in_chat is True
        result = await service.pull(options=PullOptions(commit_sha="a" * 40))
    assert result.success is True
    await session.refresh(workspace)
    await session.refresh(presets["qa-imported"])
    assert workspace.default_agent_preset_id == (
        presets[expected_default].id if expected_default else None
    )
    assert presets["qa-imported"].use_in_chat is expected_chat
    assert presets["qa-imported"].current_version_id == version_id


@pytest.mark.anyio
async def test_agent_chat_metadata_rejects_multiple_workspace_defaults(
    session: AsyncSession,
    svc_role: Role,
    workspace_sync_service: WorkspaceSyncService,
) -> None:
    files = _combined_git_tree(
        *(
            _agent_preset_git_tree(
                source_id=slug, slug=slug, name=slug, is_workspace_default=True
            )
            for slug in ("qa-first", "qa-second")
        )
    )
    snapshot, diagnostics = await workspace_sync_service.parse_files(files)
    assert len(diagnostics) == 1
    assert diagnostics[0].error_type == "dependency"
    assert diagnostics[0].details == {
        "agent_preset_source_ids": ["qa-first", "qa-second"]
    }
    with pytest.raises(TracecatValidationError, match="Only one agent preset"):
        await WorkspaceResourceImportService(
            session=session, role=svc_role
        ).import_non_workflow_resources(snapshot.spec)
    assert (
        await session.scalars(
            select(AgentPreset).where(AgentPreset.workspace_id == svc_role.workspace_id)
        )
    ).all() == []


@pytest.mark.anyio
async def test_agent_chat_metadata_import_rolls_back_with_parent_transaction(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    spec = WorkspaceSpec(
        agent_presets={
            "qa-rollback": AgentPresetResourceSpec(
                id="qa-rollback",
                slug="qa-rollback",
                name="QA rollback",
                use_in_chat=True,
                is_workspace_default=True,
            )
        }
    )
    with pytest.raises(TracecatValidationError, match="Synthetic import failure"):
        async with session.begin_nested():
            await WorkspaceResourceImportService(
                session=session, role=svc_role
            ).import_non_workflow_resources(spec)
            assert (
                await session.scalar(
                    select(Workspace.default_agent_preset_id).where(
                        Workspace.id == svc_role.workspace_id
                    )
                )
            ) is not None
            raise TracecatValidationError("Synthetic import failure")
    assert (
        await session.scalar(
            select(Workspace.default_agent_preset_id).where(
                Workspace.id == svc_role.workspace_id
            )
        )
    ) is None
    assert (
        await session.scalar(
            select(AgentPreset.id).where(
                AgentPreset.workspace_id == svc_role.workspace_id
            )
        )
    ) is None


def test_agent_preset_mcp_contract_rejects_stale_hints() -> None:
    """A hint cannot describe an integration absent from the authoritative list."""
    with pytest.raises(ValidationError, match="must reference ids"):
        AgentPresetResourceSpec(
            id="qa-stale-mcp-hint",
            slug="qa-stale-mcp-hint",
            name="QA stale MCP hint",
            mcp_integration_hints={
                uuid.uuid4(): McpIntegrationHint(
                    slug="stale_mcp",
                    server_type="http",
                    auth_type="OAUTH2",
                )
            },
        )


@pytest.mark.anyio
async def test_parse_files_reports_unsupported_manifest_resource_root(
    workspace_sync_service: WorkspaceSyncService,
) -> None:
    files = {
        MANIFEST_FILENAME: json.dumps(
            {
                "version": 2,
                "resources": {
                    **EXPECTED_RESOURCE_ROOTS,
                    "dashboards": "dashboards/",
                },
            }
        ),
        "dashboards/qa.yml": "version: 1\ntype: dashboard\nid: qa\n",
    }

    snapshot, diagnostics = await workspace_sync_service.parse_files(files)

    assert snapshot.spec.workflows == {}
    assert len(diagnostics) == 1
    assert diagnostics[0].workflow_path == MANIFEST_FILENAME
    assert diagnostics[0].error_type == "parse"
    assert "dashboards" in diagnostics[0].message


def test_workflow_references_detects_preset_agent_preset_arg() -> None:
    workflow = _workflow_spec(
        source_id="qa-agent-workflow",
        title="qa-agent-workflow",
        alias="qa-agent-workflow",
        folder_path="QA/Root",
        actions=[
            {
                "ref": "triage",
                "action": "ai.preset_agent",
                "args": {
                    "preset": "qa-triage-parent",
                    "user_prompt": "Review the alert.",
                },
            }
        ],
    )

    references = workflow_references(DSLInput.model_validate(workflow["definition"]))

    assert references.preset_slugs == {"qa-triage-parent"}
    assert references.versioned_preset_slugs == set()

    workflow["definition"]["actions"][0]["args"]["preset_version"] = 2
    references = workflow_references(DSLInput.model_validate(workflow["definition"]))

    assert references.preset_slugs == set()
    assert references.versioned_preset_slugs == {VersionedSlug("qa-triage-parent", 2)}


def test_workflow_references_ignores_templated_and_empty_references() -> None:
    workflow = _workflow_spec(
        source_id="qa-dynamic-workflow",
        title="qa-dynamic-workflow",
        alias="qa-dynamic-workflow",
        folder_path="QA/Root",
        actions=[
            {
                "ref": "triage",
                "action": "ai.preset_agent",
                "args": {
                    "preset": "${{ TRIGGER.triage_preset }}",
                    "user_prompt": "Review the alert.",
                },
            },
            {
                "ref": "triage_versioned",
                "action": "ai.preset_agent",
                "args": {
                    "preset": "${{ ACTIONS.triage.result.preset }}",
                    "preset_version": 2,
                    "user_prompt": "Review the alert.",
                },
            },
            {
                "ref": "unconfigured",
                "action": "ai.preset_agent",
                "args": {"preset": "", "user_prompt": "Review the alert."},
            },
            {
                "ref": "route",
                "action": "core.workflow.execute",
                "args": {
                    "workflow_alias": "${{ ACTIONS.triage.result.alias }}",
                    "workflow_id": "wf_00000000000000000000000000000001",
                },
            },
            {
                "ref": "static",
                "action": "core.workflow.execute",
                "args": {"workflow_alias": "qa-child"},
            },
        ],
    )

    references = workflow_references(DSLInput.model_validate(workflow["definition"]))

    assert references.execute_aliases == {"qa-child"}
    assert references.execute_ids == set()
    assert references.preset_slugs == set()
    assert references.versioned_preset_slugs == set()


@pytest.mark.anyio
async def test_full_expanded_fixture_parses_every_resource_type(
    workspace_sync_service: WorkspaceSyncService,
) -> None:
    snapshot, diagnostics = await workspace_sync_service.parse_files(
        _expanded_full_git_tree(include_schedules=False)
    )

    assert diagnostics == []
    assert len(snapshot.spec.workflows) == 3
    assert len(snapshot.spec.agent_presets) == 2
    assert len(snapshot.spec.skills) == 1
    assert len(snapshot.spec.tables) == 1
    assert len(snapshot.spec.case_tags) == 1
    assert len(snapshot.spec.case_dropdowns) == 1
    assert len(snapshot.spec.case_durations) == 1
    assert len(snapshot.spec.case_fields) == 1
    assert len(snapshot.spec.variables) == 1
    assert len(snapshot.spec.secret_metadata) == 1


@pytest.mark.anyio
async def test_pull_dry_run_reports_per_resource_counts(
    workspace_sync_service: WorkspaceSyncService,
) -> None:
    files = _expanded_selected_git_tree()
    transport = AsyncMock()
    transport.read_files.return_value = VcsTreeSnapshot(
        commit_sha="b" * 40,
        tree_sha="tree-sha",
        files=files,
    )
    workspace_sync_service._workspace_git_url = AsyncMock(
        return_value=GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-qa")
    )
    workspace_sync_service.project_workspace = AsyncMock(
        return_value=WorkspaceProjection(
            manifest=WorkspaceManifest(),
            spec=WorkspaceSpec(),
            files={MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())},
        )
    )
    workspace_sync_service._validate_workflow_import = AsyncMock(return_value=[])

    with (
        patch(
            "tracecat.workspace_sync.service.vcs_transport_for_provider",
            return_value=transport,
        ),
        patch.object(
            SECRET_METADATA_RESOURCE_ADAPTER,
            "_existing_secrets",
            AsyncMock(return_value={}),
        ),
    ):
        result = await workspace_sync_service.pull(
            options=PullOptions(commit_sha="b" * 40, dry_run=True)
        )

    assert result.success is True
    resource_counts = result.resource_counts
    assert resource_counts is not None
    assert resource_counts["workflow"].found == 2
    assert resource_counts["agent_preset"].found == 2
    assert resource_counts["skill"].found == 1
    assert resource_counts["table"].found == 1
    assert resource_counts["case_tag"].found == 1
    assert resource_counts["variable"].found == 1
    assert resource_counts["secret_metadata"].found == 1


@pytest.mark.anyio
@pytest.mark.usefixtures("registry_version_with_manifest")
async def test_pull_dry_run_validation_does_not_normalize_existing_workflow(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    workflow = Workflow(
        workspace_id=svc_role.workspace_id,
        title="QA preview workflow",
        description="Existing workflow missing system resource rows",
        alias="qa-preview",
    )
    session.add(workflow)
    await session.flush()
    snapshot = WorkspaceRemoteSnapshot(
        commit_sha="d" * 40,
        files={},
        spec=WorkspaceSpec(
            workflows={
                "qa-preview": WorkflowResourceSpec.model_validate(
                    _workflow_spec(
                        source_id="qa-preview",
                        title="QA preview workflow",
                        alias="qa-preview",
                        folder_path="QA/Preview",
                        actions=[
                            {
                                "ref": "shape",
                                "action": "core.transform.reshape",
                                "args": {"value": "${{ TRIGGER.value }}"},
                            }
                        ],
                    )
                )
            }
        ),
    )

    diagnostics = await WorkspaceSyncService(
        session=session,
        role=svc_role,
    )._validate_workflow_import(snapshot)

    assert diagnostics == []
    assert (
        await session.scalar(select(Webhook).where(Webhook.workflow_id == workflow.id))
    ) is None
    assert (
        await session.scalar(
            select(CaseTrigger).where(CaseTrigger.workflow_id == workflow.id)
        )
    ) is None


def _drop_file(path: str) -> Callable[[dict[str, str]], None]:
    def mutate(files: dict[str, str]) -> None:
        del files[path]

    return mutate


def _edit_yaml_file(
    path: str,
    edit: Callable[[dict[str, Any]], object],
    *,
    write_to: str | None = None,
) -> Callable[[dict[str, str]], None]:
    def mutate(files: dict[str, str]) -> None:
        data = yaml.safe_load(files[path])
        edit(data)
        files[write_to or path] = _yaml(data)

    return mutate


_ROOT_WORKFLOW_PATH = f"{WORKFLOW_ROOT}/qa-root/definition.yml"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mutate", "matches"),
    [
        pytest.param(
            _drop_file(f"{WORKFLOW_ROOT}/qa-child/definition.yml"),
            lambda d: d.error_type == "dependency" and "qa-child" in d.message,
            id="missing-child-workflow-alias",
        ),
        pytest.param(
            _edit_yaml_file(_ROOT_WORKFLOW_PATH, lambda w: w.update(alias="qa-child")),
            lambda d: (
                d.error_type == "dependency"
                and "duplicate workflow alias" in d.message.lower()
                and "qa-child" in d.message
                and d.details.get("workflow_source_ids") == ["qa-child", "qa-root"]
            ),
            id="duplicate-workflow-alias",
        ),
        pytest.param(
            _edit_yaml_file(
                f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml",
                lambda skill: skill.update(
                    id="qa-enrichment-skill-copy",
                    name="qa-enrichment-skill-copy",
                    current_version=None,
                    files=[],
                ),
                write_to=f"{SKILL_ROOT}/qa-enrichment-skill-copy/skill.yml",
            ),
            lambda d: (
                d.workflow_path == f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml"
                and d.error_type == "validation"
                and "duplicate skill slug" in d.message.lower()
                and d.details.get("identity") == ["qa-enrichment-skill"]
                and d.details.get("source_ids")
                == ["qa-enrichment-skill", "qa-enrichment-skill-copy"]
            ),
            id="duplicate-skill-slug",
        ),
        pytest.param(
            _edit_yaml_file(
                f"{VARIABLE_ROOT}/default/qa_config.yml",
                lambda variable: variable.update(id="default/qa_config_copy"),
                write_to=f"{VARIABLE_ROOT}/default/qa_config_copy.yml",
            ),
            lambda d: (
                d.workflow_path == f"{VARIABLE_ROOT}/default/qa_config.yml"
                and d.error_type == "validation"
                and "duplicate variable target" in d.message.lower()
                and d.details.get("identity") == ["default", "qa_config"]
                and d.details.get("source_ids")
                == ["default/qa_config", "default/qa_config_copy"]
            ),
            id="duplicate-variable-environment-name",
        ),
        pytest.param(
            _edit_yaml_file(
                _ROOT_WORKFLOW_PATH,
                lambda w: w["definition"]["actions"][1]["args"].update(
                    preset_slug="missing-preset"
                ),
            ),
            lambda d: d.error_type == "dependency" and "missing-preset" in d.message,
            id="missing-preset-slug",
        ),
        pytest.param(
            _drop_file(f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml"),
            lambda d: (
                d.error_type == "dependency" and "qa-enrichment-skill" in d.message
            ),
            id="missing-skill-binding",
        ),
        pytest.param(
            _edit_yaml_file(
                f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml",
                lambda preset: preset.update(
                    skills=[{"slug": "qa-enrichment-skill", "version": 1}]
                ),
            ),
            lambda d: d.error_type == "validation" and "skills.0.version" in d.message,
            id="version-pinned-skill-binding",
        ),
        pytest.param(
            _edit_yaml_file(
                f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml",
                lambda secret: secret.update(
                    values={"API_KEY": "do-not-export", "BASE_URL": "do-not-export"}
                ),
            ),
            lambda d: (
                d.error_type == "validation" and "secret value" in d.message.lower()
            ),
            id="secret-values-in-git",
        ),
        *(
            pytest.param(
                _edit_yaml_file(
                    f"{VARIABLE_ROOT}/default/qa_config.yml",
                    lambda variable, field=value_field: variable.update(
                        {field: {"mode": "do-not-export"}}
                    ),
                ),
                lambda d: (
                    d.error_type == "validation"
                    and "variable value" in d.message.lower()
                ),
                id=f"variable-{value_field}-in-git",
            )
            for value_field in ("value", "values")
        ),
        pytest.param(
            _edit_yaml_file(
                f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml",
                lambda preset: preset.update(subagents=[{"slug": "qa-triage-parent"}]),
            ),
            lambda d: d.error_type == "dependency" and "cyclic" in d.message.lower(),
            id="cyclic-preset-subagent",
        ),
    ],
)
async def test_invalid_selected_tree_reports_parse_diagnostic(
    workspace_sync_service: WorkspaceSyncService,
    mutate: Callable[[dict[str, str]], None],
    matches: Callable[[PullDiagnostic], bool],
) -> None:
    files = _expanded_selected_git_tree()
    mutate(files)

    _, diagnostics = await workspace_sync_service.parse_files(files)

    assert any(matches(diagnostic) for diagnostic in diagnostics)


@pytest.mark.anyio
async def test_import_selected_fixture_reconciles_supported_non_workflow_resources(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_selected_git_tree(),
        commit_sha="c" * 40,
    )

    assert diagnostics == []
    imported_resources = await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    imported_counts: dict[str, int] = {}
    for imported in imported_resources:
        imported_counts[imported.resource_type.value] = (
            imported_counts.get(imported.resource_type.value, 0) + 1
        )

    assert imported_counts["agent_preset"] == 2
    assert imported_counts["skill"] == 1
    assert imported_counts["table"] == 1
    assert imported_counts["case_tag"] == 1
    assert imported_counts["variable"] == 1
    assert imported_counts["secret_metadata"] == 1

    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    parent_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == workspace_id,
            AgentPreset.slug == "qa-triage-parent",
        )
    )
    assert parent_preset is not None
    assert parent_preset.agents["enabled"] is True
    assert parent_preset.agents["subagents"][0]["preset"] == "qa-evidence-child"
    assert parent_preset.base_url == "https://models.example.test/v1"
    assert parent_preset.output_type == {"type": "json_schema", "name": "qa_triage"}
    assert parent_preset.namespaces == ["tools.qa_enrichment"]
    assert parent_preset.mcp_integrations == ["qa-mcp"]
    assert parent_preset.retries == 4
    # The spec's legacy enable_thinking key still imports.
    assert parent_preset.reasoning_effort == ReasoningLevel.OFF
    assert parent_preset.enable_thinking is False
    assert parent_preset.enable_internet_access is True
    first_parent_version_id = parent_preset.current_version_id

    second_imported_resources = await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    second_imported_counts: dict[str, int] = {}
    for imported in second_imported_resources:
        second_imported_counts[imported.resource_type.value] = (
            second_imported_counts.get(imported.resource_type.value, 0) + 1
        )

    assert second_imported_counts == imported_counts
    await session.refresh(parent_preset)
    assert parent_preset.current_version_id == first_parent_version_id
    preset_versions = list(
        (
            await session.scalars(
                select(AgentPresetVersion).where(
                    AgentPresetVersion.workspace_id == workspace_id,
                    AgentPresetVersion.preset_id == parent_preset.id,
                )
            )
        ).all()
    )
    assert len(preset_versions) == 1

    skill = await session.scalar(
        select(Skill).where(
            Skill.workspace_id == workspace_id,
            Skill.slug == "qa-enrichment-skill",
        )
    )
    assert skill is not None
    skill_version = await session.scalar(
        select(SkillVersion).where(
            SkillVersion.workspace_id == workspace_id,
            SkillVersion.skill_id == skill.id,
            SkillVersion.version == 1,
        )
    )
    assert skill_version is not None
    assert skill_version.name == "qa-enrichment-skill"
    draft_paths = list(
        (
            await session.scalars(
                select(SkillDraftFile.path)
                .where(
                    SkillDraftFile.workspace_id == workspace_id,
                    SkillDraftFile.skill_id == skill.id,
                )
                .order_by(SkillDraftFile.path.asc())
            )
        ).all()
    )
    assert set(draft_paths) == {"SKILL.md", "enrich.py"}
    assert await session.scalar(
        select(Table).where(
            Table.workspace_id == workspace_id,
            Table.name == "qa_indicators",
        )
    )
    assert await session.scalar(
        select(CaseTag).where(
            CaseTag.workspace_id == workspace_id,
            CaseTag.ref == "qa-alert",
        )
    )
    variable = await session.scalar(
        select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == workspace_id,
            WorkspaceVariable.name == "qa_config",
            WorkspaceVariable.environment == "default",
        )
    )
    assert variable is not None
    assert variable.description == "QA config variable"
    assert variable.tags == {"qa-sync": ""}
    secret = await session.scalar(
        select(Secret).where(
            Secret.workspace_id == workspace_id,
            Secret.name == "qa_threatintel",
            Secret.environment == "default",
        )
    )
    assert secret is not None
    assert secret.description == "QA threat intel credentials"


@pytest.mark.anyio
async def test_project_workspace_exports_supported_non_workflow_resources(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_full_git_tree(include_schedules=False),
        commit_sha="d" * 40,
    )

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
            CaseDropdownDefinition.ref == "qa_resolution_reason",
        )
    )
    assert dropdown is not None
    assert dropdown.is_ordered is True
    assert dropdown.icon_name == "ListChecks"
    assert dropdown.position == 4
    assert dropdown.required_on_closure is True

    projection = await service.project_workspace()
    files = projection.files
    expected_non_workflow_paths = {
        path
        for path in _expected_full_paths()
        if not path.startswith(f"{WORKFLOW_ROOT}/")
    }

    assert expected_non_workflow_paths <= set(files)
    assert not any(path.startswith(f"{WORKFLOW_ROOT}/") for path in files)
    _assert_secret_metadata_has_no_values(files)
    _assert_variable_exports_have_no_values(files)

    assert f"{TABLE_ROOT}/qa_indicators/rows.jsonl" not in files
    table_spec = yaml.safe_load(files[f"{TABLE_ROOT}/qa_indicators/table.yml"])
    assert "rows_path" not in table_spec
    assert "rows" not in table_spec
    skill = yaml.safe_load(files[f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml"])
    assert {file["path"] for file in skill["files"]} == {
        "SKILL.md",
        "enrich.py",
    }
    parent_preset = yaml.safe_load(
        files[f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml"]
    )
    assert parent_preset["folder_path"] == "/QA/Agents/"
    assert parent_preset["tags"] == ["qa-sync"]
    assert parent_preset["instructions"] == (
        "Use the enrichment skill and escalate high severity."
    )
    assert not any("/versions/" in path for path in files)


@pytest.mark.anyio
async def test_large_agent_preset_workspace_preview_matches_export(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config,
        "TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode(),
    )
    repo_url = "git+ssh://git@github.com/TracecatHQ/large-workspace-sync-test.git"
    git_url = GitUrl(
        host="github.com",
        org="TracecatHQ",
        repo="large-workspace-sync-test",
    )
    fake_vcs = FakeVcsServer()
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
    )
    service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=fake_vcs.transport_factory,
    )
    source_files = _large_agent_preset_git_tree()
    snapshot, diagnostics = await service.parse_files(
        source_files,
        commit_sha="7" * 40,
    )
    assert diagnostics == []
    imported = await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    assert (
        sum(
            resource.resource_type is SyncResourceType.AGENT_PRESET
            for resource in imported
        )
        == 37
    )

    preview = await service.preview_export_workspace(
        WorkspaceSyncExportPreviewRequest()
    )
    export = await service.export_workspace(
        WorkspaceSyncExportRequest(
            message="Export generated large workspace",
            branch="sync/large-workspace",
            create_pr=False,
        )
    )

    expected_paths = set(source_files)
    assert preview.resource_counts[SyncResourceType.AGENT_PRESET.value] == 37
    assert len(expected_paths) == 38
    assert set(preview.files) == expected_paths
    assert set(export.files) == expected_paths
    assert export.commit.sha is not None
    assert set(fake_vcs.repo_files(git_url, ref=export.commit.sha)) == expected_paths


@pytest.mark.anyio
async def test_agent_preset_projection_excludes_soft_deleted_presets(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Workspace export excludes soft-deleted preset heads."""
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_full_git_tree(include_schedules=False),
        commit_sha="d" * 40,
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    parent_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-triage-parent",
        )
    )
    assert parent_preset is not None
    parent_preset.deleted_at = datetime.now(UTC)
    session.add(parent_preset)
    await session.flush()

    projection = await service.project_workspace()

    assert f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml" not in projection.files


@pytest.mark.anyio
async def test_skill_projection_exports_only_desired_head_content(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Skill projection contains desired head content, not version history."""
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_full_git_tree(include_schedules=False),
        commit_sha="d" * 40,
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    pinning_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-triage-parent",
        )
    )
    assert pinning_preset is not None
    pinning_preset.deleted_at = datetime.now(UTC)
    session.add(pinning_preset)
    await session.flush()

    projection = await service.project_workspace()

    assert f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml" in projection.files
    assert f"{SKILL_ROOT}/qa-enrichment-skill/files/SKILL.md" in projection.files
    assert not any("/versions/" in path for path in projection.files)


@pytest.mark.anyio
async def test_skill_projection_omits_unpublished_skills(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Draft-only Skills do not enter the exported or mapped sync surface."""

    draft_only = Skill(
        workspace_id=svc_role.workspace_id,
        name="draft-only-skill",
        slug="draft-only-skill",
    )
    session.add(draft_only)
    await session.flush()

    projection = await WorkspaceSyncService(
        session=session,
        role=svc_role,
    ).project_workspace()
    mapping = await session.scalar(
        select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == svc_role.workspace_id,
            WorkspaceSyncResourceMapping.local_id == draft_only.id,
        )
    )

    assert f"{SKILL_ROOT}/draft-only-skill/skill.yml" not in projection.files
    assert mapping is None
    assert draft_only.current_version_id is None


@pytest.mark.anyio
async def test_agent_preset_import_ignores_soft_deleted_source_id_mapping(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Workspace import does not adopt a mapped soft-deleted preset row."""
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_selected_git_tree(),
        commit_sha="d" * 40,
    )
    assert diagnostics == []
    soft_deleted_preset = AgentPreset(
        workspace_id=workspace_id,
        slug="qa-triage-parent",
        name="Soft-deleted QA triage",
        model_name="gpt-4o-mini",
        model_provider="openai",
        deleted_at=datetime.now(UTC),
    )
    session.add(soft_deleted_preset)
    await session.flush()
    session.add(
        WorkspaceSyncResourceMapping(
            workspace_id=workspace_id,
            provider=VcsProvider.GITHUB.value,
            resource_type=SyncResourceType.AGENT_PRESET.value,
            source_id="qa-triage-parent",
            source_path=f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml",
            local_id=soft_deleted_preset.id,
        )
    )
    await session.flush()

    imported_resources = await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    imported_parent = next(
        resource
        for resource in imported_resources
        if resource.resource_type is SyncResourceType.AGENT_PRESET
        and resource.source_id == "qa-triage-parent"
    )
    assert imported_parent.local_id != soft_deleted_preset.id
    active_parent = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == workspace_id,
            AgentPreset.slug == "qa-triage-parent",
            AgentPreset.deleted_at.is_(None),
        )
    )
    assert active_parent is not None
    assert imported_parent.local_id == active_parent.id
    await session.refresh(soft_deleted_preset)
    assert soft_deleted_preset.deleted_at is not None


@pytest.mark.anyio
async def test_agent_preset_import_resolves_subagent_to_active_preset(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Subagent slug resolution must skip a soft-deleted preset holding the slug."""
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_selected_git_tree(),
        commit_sha="d" * 40,
    )
    assert diagnostics == []
    # A soft-deleted preset keeps its slug and a resolvable current version, so an
    # unfiltered slug lookup could bind it as the parent's subagent target.
    soft_deleted_child = AgentPreset(
        workspace_id=workspace_id,
        slug="qa-evidence-child",
        name="Soft-deleted QA evidence child",
        model_name="gpt-4o-mini",
        model_provider="openai",
        deleted_at=datetime.now(UTC),
    )
    session.add(soft_deleted_child)
    await session.flush()
    soft_deleted_version = AgentPresetVersion(
        workspace_id=workspace_id,
        preset_id=soft_deleted_child.id,
        version=1,
        model_name="gpt-4o-mini",
        model_provider="openai",
    )
    session.add(soft_deleted_version)
    await session.flush()
    soft_deleted_child.current_version_id = soft_deleted_version.id
    session.add(soft_deleted_child)
    await session.flush()

    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    active_child = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == workspace_id,
            AgentPreset.slug == "qa-evidence-child",
            AgentPreset.deleted_at.is_(None),
        )
    )
    assert active_child is not None
    assert active_child.id != soft_deleted_child.id
    parent_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == workspace_id,
            AgentPreset.slug == "qa-triage-parent",
            AgentPreset.deleted_at.is_(None),
        )
    )
    assert parent_preset is not None
    assert parent_preset.agents["enabled"] is True
    assert [
        subagent["preset_id"] for subagent in parent_preset.agents["subagents"]
    ] == [str(active_child.id)]


@pytest.mark.anyio
async def test_agent_preset_subagent_target_skips_soft_deleted_preset(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A subagent slug held only by a soft-deleted preset must not resolve."""
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    soft_deleted_child = AgentPreset(
        workspace_id=workspace_id,
        slug="qa-soft-deleted-only-child",
        name="Soft-deleted QA child",
        model_name="gpt-4o-mini",
        model_provider="openai",
        deleted_at=datetime.now(UTC),
    )
    session.add(soft_deleted_child)
    await session.flush()
    soft_deleted_version = AgentPresetVersion(
        workspace_id=workspace_id,
        preset_id=soft_deleted_child.id,
        version=1,
        model_name="gpt-4o-mini",
        model_provider="openai",
    )
    session.add(soft_deleted_version)
    await session.flush()
    soft_deleted_child.current_version_id = soft_deleted_version.id
    session.add(soft_deleted_child)
    await session.flush()
    importer = WorkspaceResourceImportService(session=session, role=svc_role)

    target = await AGENT_PRESET_RESOURCE_ADAPTER._resolved_subagent_target(
        importer,
        AgentPresetSubagentRef(slug="qa-soft-deleted-only-child"),
    )

    assert target is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider", "repo_url", "git_url"),
    [
        (
            VcsProvider.GITHUB,
            "git+ssh://git@github.com/TracecatHQ/git-sync-qa.git",
            GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-qa"),
        ),
        (
            VcsProvider.GITLAB,
            "git+ssh://git@gitlab.example.test/TracecatHQ/platform/git-sync-qa.git",
            GitUrl(
                host="gitlab.example.test",
                org="TracecatHQ/platform",
                repo="git-sync-qa",
            ),
        ),
    ],
)
async def test_source_export_target_pull_preserves_projected_workspace(
    session: AsyncSession,
    svc_role: Role,
    provider: VcsProvider,
    repo_url: str,
    git_url: GitUrl,
) -> None:
    """Round-trip a workspace through VCS and assert target parity.

    This is the black-box acceptance flow for workspace sync: a source workspace
    pushes canonical sync files to a shared repo, a target workspace pulls them,
    and both workspaces project back to the same canonical file set. The second
    push/pull cycle proves in-place updates preserve parity after renames,
    metadata edits, and an added resource.
    """
    assert svc_role.workspace_id is not None
    fake_vcs = FakeVcsServer()
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
        provider=provider,
    )
    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="target-workspace",
        repo_url=repo_url,
        provider=provider,
    )
    source_service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        provider=provider,
        transport_factory=fake_vcs.transport_factory,
    )
    target_service = WorkspaceSyncService(
        session=session,
        role=target_role,
        provider=provider,
        transport_factory=fake_vcs.transport_factory,
    )
    seed_transport = fake_vcs.transport_factory(
        provider,
        session=session,
        role=svc_role,
    )
    seed_commit = await seed_transport.write_files(
        url=git_url,
        files=_expanded_full_git_tree(include_schedules=False),
        message="Seed source workspace",
        branch="seed/source",
        create_pr=False,
    )
    assert seed_commit.sha is not None

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        source_pull = await source_service.pull(
            options=PullOptions(commit_sha=seed_commit.sha),
        )
        assert source_pull.success is True
        source_table = await session.scalar(
            select(Table).where(
                Table.workspace_id == svc_role.workspace_id,
                Table.name == "qa_indicators",
            )
        )
        assert source_table is not None
        table_source_ids = await TABLE_RESOURCE_ADAPTER.source_ids_by_local_id(
            source_service
        )
        assert table_source_ids.get(source_table.id) == "qa_indicators"

        first_export = await source_service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Push source workspace",
                branch="sync/source-to-target",
                create_pr=False,
            )
        )
        assert first_export.commit.status is PushStatus.COMMITTED
        assert first_export.commit.sha is not None

        first_target_pull = await target_service.pull(
            options=PullOptions(commit_sha=first_export.commit.sha),
        )
        assert first_target_pull.success is True
        await _assert_projected_workspaces_match(
            source_service,
            target_service,
        )

        # Exercise a representative update batch before the second push/pull:
        # mapped-resource renames, metadata edits, and one new resource.
        await _mutate_source_workspace_for_roundtrip_update(session, role=svc_role)
        renamed_source_table = await session.scalar(
            select(Table).where(
                Table.workspace_id == svc_role.workspace_id,
                Table.name == "qa_indicators_roundtrip",
            )
        )
        assert renamed_source_table is not None
        assert renamed_source_table.id == source_table.id
        renamed_table_source_ids = await TABLE_RESOURCE_ADAPTER.source_ids_by_local_id(
            source_service
        )
        assert renamed_table_source_ids.get(renamed_source_table.id) == "qa_indicators"
        second_export = await source_service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Push source workspace update",
                branch="sync/source-to-target",
                create_pr=False,
            )
        )
        assert second_export.commit.status is PushStatus.COMMITTED
        assert second_export.commit.sha is not None
        source_projection = await source_service.project_workspace(
            create_missing_mappings=False
        )
        # The renamed table moved to a folder named after its new name, and
        # kept its source id, so the target updates the same table in place.
        assert f"{TABLE_ROOT}/qa_indicators/table.yml" not in source_projection.files
        renamed_table_spec = yaml.safe_load(
            source_projection.files[f"{TABLE_ROOT}/qa_indicators_roundtrip/table.yml"]
        )
        assert renamed_table_spec["id"] == "qa_indicators"
        # Confirm the fake VCS commit stores exactly what source projection emits.
        assert (
            fake_vcs.repo_files(git_url, ref=second_export.commit.sha)
            == source_projection.files
        )

        second_target_pull = await target_service.pull(
            options=PullOptions(commit_sha=second_export.commit.sha),
        )

    assert second_target_pull.success is True
    await _assert_projected_workspaces_match(
        source_service,
        target_service,
    )


@pytest.mark.anyio
async def test_selected_export_by_source_id_targets_mapped_resource_after_rename(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Export one selected resource by Git source id after a local rename.

    UI/API callers can target a resource by ``source_id`` rather than a local DB
    UUID. That path must resolve through ``WorkspaceSyncResourceMapping`` so a
    mutable local ref/name change does not make us export the wrong resource. The
    source workspace starts with two case tags: one mapped tag that gets renamed
    locally, and one unmapped neighbor. Exporting by the mapped tag's original
    source id should push only that tag, then the destination should import only
    that intended resource.
    """
    assert svc_role.workspace_id is not None
    # ======================================================================
    # ARRANGE: source imports a mapped resource from Git
    # ======================================================================
    repo_url = "git+ssh://git@github.com/TracecatHQ/git-sync-source-id-qa.git"
    git_url = GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-source-id-qa")
    fake_vcs = FakeVcsServer()
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
    )
    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="target-source-id-workspace",
        repo_url=repo_url,
    )
    source_service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=fake_vcs.transport_factory,
    )
    target_service = WorkspaceSyncService(
        session=session,
        role=target_role,
        transport_factory=fake_vcs.transport_factory,
    )
    seed_transport = fake_vcs.transport_factory(
        VcsProvider.GITHUB,
        session=session,
        role=svc_role,
    )
    seed_commit = await seed_transport.write_files(
        url=git_url,
        files=_expanded_full_git_tree(include_schedules=False),
        message="Seed source workspace for source-id selection",
        branch="seed/source",
        create_pr=False,
    )
    assert seed_commit.sha is not None

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        source_pull = await source_service.pull(
            options=PullOptions(commit_sha=seed_commit.sha)
        )
        assert source_pull.success is True

        # ==================================================================
        # SOURCE MUTATION: rename the mapped resource and add a neighbor
        # ==================================================================
        # Rename the mapped tag locally so its ref no longer matches its Git
        # source id, then add an unmapped neighbor. A correct source-id export
        # must follow the mapping (not the mutable ref) and must leave the
        # neighbor behind.
        selected_tag = await session.scalar(
            select(CaseTag).where(
                CaseTag.workspace_id == svc_role.workspace_id,
                CaseTag.ref == "qa-alert",
            )
        )
        assert selected_tag is not None
        selected_tag_id = selected_tag.id
        selected_tag.ref = "qa-alert-renamed-locally"
        selected_tag.name = "QA alert selected by source id"
        neighbor_tag = CaseTag(
            workspace_id=svc_role.workspace_id,
            ref="qa-neighbor",
            name="QA neighbor should stay local",
            color="#303030",
        )
        session.add_all([selected_tag, neighbor_tag])
        await session.flush()
        # Even after the rename, the mapping still resolves the original source
        # id back to the same local row.
        await _assert_mapping_targets(
            session,
            role=svc_role,
            resource_type=SyncResourceType.CASE_TAG,
            source_id="qa-alert",
            local_id=selected_tag_id,
        )

        # ==================================================================
        # EXPORT: source_id selection resolves to the renamed mapped row
        # ==================================================================
        # Select by the original source id; this must resolve through the
        # mapping to the locally-renamed row, not match on the mutable ref/name.
        selected_export = await source_service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Push selected case tag by source id",
                branch="sync/source-id-selection",
                create_pr=False,
                resources=[
                    ResourceRef(
                        resource_type=SyncResourceType.CASE_TAG,
                        source_id="qa-alert",
                    )
                ],
            )
        )
        assert selected_export.commit.status is PushStatus.COMMITTED
        assert selected_export.commit.sha is not None
        selected_remote_files = fake_vcs.repo_files(
            git_url,
            ref=selected_export.commit.sha,
        )
        # Only the selected tag (plus the synthesised manifest) is pushed; the
        # unmapped neighbor is never written.
        # Every tag lives in one bundle file.
        selected_path = f"{CASE_TAG_ROOT}/_all.yml"
        assert set(selected_remote_files) == {MANIFEST_FILENAME, selected_path}
        bundled = yaml.safe_load(selected_remote_files[selected_path])["tags"]
        # The exported entry keeps the canonical source id while carrying the
        # local name edit, confirming the row (not the ref) was resolved.
        assert bundled == [
            {
                "id": "qa-alert",
                "name": "QA alert selected by source id",
                "color": "#D92D20",
            }
        ]

        # ==================================================================
        # PULL: destination materialises only the intended selected resource
        # ==================================================================
        # The destination upgrades by pulling the selection commit, importing
        # exactly the one resource that was pushed.
        target_pull = await target_service.pull(
            options=PullOptions(commit_sha=selected_export.commit.sha)
        )

    assert target_pull.success is True
    target_workspace_id = target_role.workspace_id
    assert target_workspace_id is not None
    # The destination holds exactly the selected tag — keyed by the canonical
    # source id, carrying the local name edit — and nothing from the neighbor.
    target_tags = list(
        (
            await session.scalars(
                select(CaseTag).where(CaseTag.workspace_id == target_workspace_id)
            )
        ).all()
    )
    assert len(target_tags) == 1
    target_tag = target_tags[0]
    assert target_tag.ref == "qa-alert"
    assert target_tag.name == "QA alert selected by source id"
    # ...and the destination records its own mapping back to the source id.
    await _assert_mapping_targets(
        session,
        role=target_role,
        resource_type=SyncResourceType.CASE_TAG,
        source_id="qa-alert",
        local_id=target_tag.id,
    )


@pytest.mark.anyio
async def test_case_tags_move_into_one_bundle_and_partial_pushes_keep_others(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A repository with one file per tag upgrades to one bundle file.

    The source pulls a repository written before bundling, and a full push
    rewrites its tags into ``case_tags/_all.yml``. A teammate then adds a tag
    to that bundle. A partial push of one tag must keep the teammate's tag,
    preview only its own change, and a fresh workspace must import both.
    """
    assert svc_role.workspace_id is not None
    repo_url = "git+ssh://git@github.com/TracecatHQ/git-sync-tag-bundle-qa.git"
    git_url = GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-tag-bundle-qa")
    bundle_path = f"{CASE_TAG_ROOT}/_all.yml"
    branch = "sync/tag-bundle"
    fake_vcs = FakeVcsServer()
    await _set_workspace_git_repo_url(
        session, workspace_id=svc_role.workspace_id, repo_url=repo_url
    )
    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="target-tag-bundle-workspace",
        repo_url=repo_url,
    )
    service = WorkspaceSyncService(
        session=session, role=svc_role, transport_factory=fake_vcs.transport_factory
    )
    transport = fake_vcs.transport_factory(
        VcsProvider.GITHUB, session=session, role=svc_role
    )
    seed = await transport.write_files(
        url=git_url,
        files=_expanded_full_git_tree(include_schedules=False),
        message="Seed with one file per tag",
        branch="seed/tags",
        create_pr=False,
    )
    assert seed.sha is not None

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        # The old per-tag file still pulls.
        pulled = await service.pull(options=PullOptions(commit_sha=seed.sha))
        assert pulled.success is True, pulled.diagnostics

        # A full push moves the tag into the bundle and deletes the old file.
        full = await service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Full push", branch=branch, create_pr=False
            )
        )
        assert full.commit.sha is not None
        files = fake_vcs.repo_files(git_url, ref=full.commit.sha)
        assert f"{CASE_TAG_ROOT}/qa-alert.yml" not in files
        assert [tag["id"] for tag in yaml.safe_load(files[bundle_path])["tags"]] == [
            "qa-alert"
        ]

        # A teammate adds a tag this workspace has never pulled.
        bundle = yaml.safe_load(files[bundle_path])
        bundle["tags"].append({"id": "teammate", "name": "Teammate tag"})
        await transport.write_files(
            url=git_url,
            files={bundle_path: yaml.safe_dump(bundle, sort_keys=False)},
            message="Teammate adds a tag",
            branch=branch,
            create_pr=False,
        )

        tag = await session.scalar(
            select(CaseTag).where(
                CaseTag.workspace_id == svc_role.workspace_id,
                CaseTag.ref == "qa-alert",
            )
        )
        assert tag is not None
        tag.name = "QA alert v2"
        session.add(tag)
        await session.flush()
        selection = [
            ResourceRef(resource_type=SyncResourceType.CASE_TAG, source_id="qa-alert")
        ]

        # The preview lists only the tag that changed, not the whole bundle.
        preview = await service.preview_export_workspace(
            WorkspaceSyncExportPreviewRequest(resources=selection, compare_ref=branch)
        )
        assert [
            (diff.source_id, diff.change_type, diff.source_path)
            for diff in preview.resource_diffs
        ] == [("qa-alert", "modified", bundle_path)]

        partial = await service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Rename one tag",
                branch=branch,
                create_pr=False,
                resources=selection,
            )
        )
        assert partial.commit.sha is not None
        tags = yaml.safe_load(
            fake_vcs.repo_files(git_url, ref=partial.commit.sha)[bundle_path]
        )["tags"]
        assert tags == [
            {"id": "qa-alert", "name": "QA alert v2", "color": "#D92D20"},
            {"id": "teammate", "name": "Teammate tag"},
        ]

        # A fresh workspace imports both tags from the bundle.
        target_service = WorkspaceSyncService(
            session=session,
            role=target_role,
            transport_factory=fake_vcs.transport_factory,
        )
        target_pull = await target_service.pull(
            options=PullOptions(commit_sha=partial.commit.sha)
        )
        assert target_pull.success is True, target_pull.diagnostics
    target_names = set(
        await session.scalars(
            select(CaseTag.name).where(CaseTag.workspace_id == target_role.workspace_id)
        )
    )
    assert target_names == {"QA alert v2", "Teammate tag"}


@pytest.mark.anyio
@pytest.mark.parametrize("root", [f"{CASE_TAG_ROOT}/", "config/tags/"])
async def test_pull_preview_diffs_bundled_tags_under_any_manifest_root(
    session: AsyncSession,
    svc_role: Role,
    root: str,
) -> None:
    """A renamed tag shows in the pull preview wherever the manifest puts tags."""
    session.add(
        CaseTag(workspace_id=svc_role.workspace_id, ref="urgent", name="Urgent")
    )
    await session.flush()
    manifest = WorkspaceManifest.model_validate({"resources": {"case_tags": root}})
    bundle_path = f"{root}_all.yml"
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        {
            MANIFEST_FILENAME: canonical_json_text(manifest),
            bundle_path: _yaml(
                {"version": 1, "tags": [{"id": "urgent", "name": "Urgent v2"}]}
            ),
        },
        commit_sha="e" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(snapshot, sync_schedules=False)

    assert [(diff.source_id, diff.change_type, diff.source_path) for diff in diffs] == [
        ("urgent", "modified", bundle_path)
    ]


@pytest.mark.anyio
async def test_agent_preset_only_export_lazily_includes_dependency_closure(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    repo_url = "git+ssh://git@github.com/TracecatHQ/git-sync-preset-closure-qa.git"
    git_url = GitUrl(
        host="github.com",
        org="TracecatHQ",
        repo="git-sync-preset-closure-qa",
    )
    fake_vcs = FakeVcsServer()
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
    )
    service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=fake_vcs.transport_factory,
    )
    await _import_expanded_non_workflow_resources(
        session,
        role=svc_role,
        service=service,
    )
    parent_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-triage-parent",
        )
    )
    assert parent_preset is not None
    assert parent_preset.current_version_id is not None
    parent_version = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.workspace_id == svc_role.workspace_id,
            AgentPresetVersion.id == parent_preset.current_version_id,
        )
    )
    assert parent_version is not None
    parent_version.instructions = (
        "Use ${{ VARS.qa_config }} and "
        "${{ SECRETS.qa_threatintel.BASE_URL }}. "
        "Mention qa_indicators as prose only."
    )
    session.add(parent_version)
    await session.flush()

    export = await service.export_workspace(
        WorkspaceSyncExportRequest(
            message="Export preset closure",
            branch="sync/preset-closure",
            create_pr=False,
            resources=[ResourceRef(resource_type=SyncResourceType.AGENT_PRESET)],
        )
    )

    assert export.commit.status is PushStatus.COMMITTED
    assert export.commit.sha is not None
    files = fake_vcs.repo_files(git_url, ref=export.commit.sha)
    assert not any(path.startswith(f"{WORKFLOW_ROOT}/") for path in files)
    assert f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml" in files
    assert f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml" in files
    assert f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml" in files
    assert f"{SKILL_ROOT}/qa-enrichment-skill/files/SKILL.md" in files
    assert not any("/versions/" in path for path in files)
    assert f"{VARIABLE_ROOT}/default/qa_config.yml" in files
    assert f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml" in files
    assert f"{TABLE_ROOT}/qa_indicators/table.yml" not in files
    assert not any(path.startswith(f"{CASE_TAG_ROOT}/") for path in files)
    assert not any(path.startswith(f"{CASE_FIELD_ROOT}/") for path in files)
    assert not any(path.startswith(f"{CASE_DROPDOWN_ROOT}/") for path in files)
    assert not any(path.startswith(f"{CASE_DURATION_ROOT}/") for path in files)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "preview_request",
    [
        pytest.param(
            WorkspaceSyncExportPreviewRequest(
                resources=[ResourceRef(resource_type=SyncResourceType.AGENT_PRESET)]
            ),
            id="agent_preset_type_export",
        ),
        pytest.param(WorkspaceSyncExportPreviewRequest(), id="full_export"),
    ],
)
async def test_export_includes_current_subagent_head_only(
    preview_request: WorkspaceSyncExportPreviewRequest,
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _head_subagent_git_tree(),
        commit_sha="2" * 40,
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    preview = await service.preview_export_workspace(preview_request)

    assert f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml" in preview.files
    assert not any("/versions/" in path for path in preview.files)


@pytest.mark.anyio
async def test_round_trip_preserves_head_owned_skill_topology(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Round-tripping desired heads recreates current content and head edges."""
    repo_url = "git+ssh://git@github.com/TracecatHQ/git-sync-versioned-agent-qa.git"
    git_url = GitUrl(
        host="github.com",
        org="TracecatHQ",
        repo="git-sync-versioned-agent-qa",
    )
    fake_vcs = FakeVcsServer()
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
    )
    # A second workspace, sharing the same repo, receives the pull leg of the
    # round trip so import and pull cannot accidentally read the same rows.
    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="versioned-agent-target",
        repo_url=repo_url,
    )
    source_service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=fake_vcs.transport_factory,
    )
    target_service = WorkspaceSyncService(
        session=session,
        role=target_role,
        transport_factory=fake_vcs.transport_factory,
    )

    # Seed the source workspace by parsing the fixture tree and importing it; the
    # tree is well-formed, so parsing must not surface any diagnostics.
    source_snapshot, diagnostics = await source_service.parse_files(
        _versioned_agent_skill_git_tree(),
        commit_sha="1" * 40,
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(source_snapshot.spec)

    # Export the source workspace back to Git: this is the leg that must emit the
    # pinned version snapshots, not just the current head of each skill.
    export = await source_service.export_workspace(
        WorkspaceSyncExportRequest(
            message="Export versioned agent skill bindings",
            branch="sync/versioned-agent-bindings",
            create_pr=False,
        )
    )

    assert export.commit.status is PushStatus.COMMITTED
    assert export.commit.sha is not None
    exported_files = fake_vcs.repo_files(git_url, ref=export.commit.sha)
    assert f"{SKILL_ROOT}/skill-a/skill.yml" in exported_files
    assert f"{SKILL_ROOT}/skill-a/files/SKILL.md" in exported_files
    assert not any("/versions/" in path for path in exported_files)

    # Pull the exported commit into the independent target workspace.
    pull = await target_service.pull(options=PullOptions(commit_sha=export.commit.sha))

    assert pull.success is True
    target_workspace_id = target_role.workspace_id
    assert target_workspace_id is not None
    skill = await session.scalar(
        select(Skill).where(
            Skill.workspace_id == target_workspace_id,
            Skill.slug == "skill-a",
        )
    )
    assert skill is not None
    # Pulling desired head content mints one local version in the target.
    skill_versions = {
        version.version: version.name
        for version in (
            await session.scalars(
                select(SkillVersion)
                .where(
                    SkillVersion.workspace_id == target_workspace_id,
                    SkillVersion.skill_id == skill.id,
                )
                .order_by(SkillVersion.version.asc())
            )
        ).all()
    }
    assert skill_versions == {1: "skill-a-current"}
    # Both mutable preset heads point to the imported skill's current version.
    binding_rows = await session.execute(
        select(AgentPreset.slug, SkillVersion.version)
        .select_from(AgentPreset)
        .join(
            AgentPresetSkill,
            AgentPresetSkill.preset_id == AgentPreset.id,
        )
        .join(
            SkillVersion,
            AgentPresetSkill.skill_version_id == SkillVersion.id,
        )
        .where(AgentPreset.workspace_id == target_workspace_id)
        .order_by(AgentPreset.slug.asc())
    )
    bindings = dict(binding_rows.tuples().all())
    assert bindings == {"agent-x": 1, "agent-y": 1}
    # Newly minted immutable versions retain rollback shadows for the same edge.
    version_binding_rows = await session.execute(
        select(AgentPreset.slug, SkillVersion.version)
        .select_from(AgentPreset)
        .join(
            AgentPresetVersionSkill,
            AgentPresetVersionSkill.preset_version_id == AgentPreset.current_version_id,
        )
        .join(
            SkillVersion,
            AgentPresetVersionSkill.skill_version_id == SkillVersion.id,
        )
        .where(AgentPreset.workspace_id == target_workspace_id)
        .order_by(AgentPreset.slug.asc())
    )
    version_bindings = dict(version_binding_rows.tuples().all())
    assert version_bindings == {"agent-x": 1, "agent-y": 1}


@pytest.mark.anyio
async def test_full_workspace_export_uses_desired_heads_for_workflow_dependencies(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A full export follows workflow dependencies without exporting history."""
    repo_url = "git+ssh://git@github.com/TracecatHQ/git-sync-workflow-pin-qa.git"
    git_url = GitUrl(
        host="github.com",
        org="TracecatHQ",
        repo="git-sync-workflow-pin-qa",
    )
    fake_vcs = FakeVcsServer()
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
    )
    source_service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=fake_vcs.transport_factory,
    )
    # Seed the remote with the fixture tree directly, then pull it into the
    # workspace so the export below has live local rows to project from.
    seed_transport = fake_vcs.transport_factory(
        VcsProvider.GITHUB,
        session=session,
        role=svc_role,
    )
    seed_commit = await seed_transport.write_files(
        url=git_url,
        files=_workflow_agent_head_git_tree(),
        message="Seed workflow pinned agent version",
        branch="seed/workflow-pinned-agent",
        create_pr=False,
    )
    assert seed_commit.sha is not None

    # Stub the registry lock so pulling the workflow does not require resolving
    # real action bindings; this test only exercises the export closure.
    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        source_pull = await source_service.pull(
            options=PullOptions(commit_sha=seed_commit.sha)
        )
        assert source_pull.success is True

        # Export the entire workspace (no resource filter) to capture the full
        # transitive closure of the workflow's pinned references.
        export = await source_service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Export workflow pinned agent version",
                branch="sync/workflow-pinned-agent",
                create_pr=False,
            )
        )

    assert export.commit.status is PushStatus.COMMITTED
    assert export.commit.sha is not None
    exported_files = fake_vcs.repo_files(git_url, ref=export.commit.sha)
    assert f"{WORKFLOW_ROOT}/workflow-pins-agent/definition.yml" in exported_files
    assert f"{AGENT_PRESET_ROOT}/agent-x/preset.yml" in exported_files
    assert f"{SKILL_ROOT}/skill-a/skill.yml" in exported_files
    assert not any("/versions/" in path for path in exported_files)


@pytest.mark.anyio
async def test_single_workflow_export_includes_dependency_closure(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    repo_url = "git+ssh://git@github.com/TracecatHQ/git-sync-workflow-publish-qa.git"
    git_url = GitUrl(
        host="github.com",
        org="TracecatHQ",
        repo="git-sync-workflow-publish-qa",
    )
    fake_vcs = FakeVcsServer()
    assert svc_role.workspace_id is not None
    await _set_workspace_git_repo_url(
        session,
        workspace_id=svc_role.workspace_id,
        repo_url=repo_url,
    )
    service = WorkspaceSyncService(
        session=session,
        role=svc_role,
        transport_factory=fake_vcs.transport_factory,
    )
    seed_transport = fake_vcs.transport_factory(
        VcsProvider.GITHUB,
        session=session,
        role=svc_role,
    )
    seed_commit = await seed_transport.write_files(
        url=git_url,
        files=_expanded_selected_git_tree(),
        message="Seed workflow publish dependencies",
        branch="seed/workflow-publish-dependencies",
        create_pr=False,
    )
    assert seed_commit.sha is not None

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        pull = await service.pull(options=PullOptions(commit_sha=seed_commit.sha))
        assert pull.success is True

        root_workflow = await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == "qa-root",
            )
        )
        assert root_workflow is not None
        root_spec = yaml.safe_load(
            _expanded_selected_git_tree()[f"{WORKFLOW_ROOT}/qa-root/definition.yml"]
        )

        export = await service.export_workflow(
            workflow=root_workflow,
            dsl=DSLInput.model_validate(root_spec["definition"]),
            params=WorkspaceSyncExportRequest(
                message="Publish root workflow",
                branch="sync/workflow-publish-dependencies",
                create_pr=False,
            ),
        )

    assert export.commit.status is PushStatus.COMMITTED
    assert export.commit.sha is not None
    exported_files = fake_vcs.repo_files(git_url, ref=export.commit.sha)
    # Workflow folders are named after titles; the source ids stay inside.
    assert f"{WORKFLOW_ROOT}/qa-root-orchestrator/definition.yml" in exported_files
    assert f"{WORKFLOW_ROOT}/qa-child-enrichment/definition.yml" in exported_files
    assert f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml" in exported_files
    assert f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml" in exported_files
    assert f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml" in exported_files
    assert f"{SKILL_ROOT}/qa-enrichment-skill/files/SKILL.md" in exported_files
    assert not any("/versions/" in path for path in exported_files)
    assert f"{VARIABLE_ROOT}/default/qa_config.yml" in exported_files
    assert f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml" in exported_files
    assert f"{TABLE_ROOT}/qa_indicators/table.yml" in exported_files


@pytest.mark.anyio
async def test_legacy_pull_rejects_before_non_workflow_import(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An old-format Pull stops before any non-workflow import can start."""
    assert svc_role.workspace_id is not None
    # ======================================================================
    # ARRANGE: destination starts from a healthy legacy workflow-only pull
    # ======================================================================
    harness = await _legacy_upgrade_harness(
        session,
        source_role=svc_role,
        repo_name="git-sync-upgrade-rollback-qa",
        target_workspace_name="target-upgrade-rollback-workspace",
        legacy_files=_legacy_workflow_only_git_tree(),
    )

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        # Neither updated instance imports anything from the legacy repository.
        source_legacy_pull = await harness.source_service.pull(
            options=PullOptions(commit_sha=harness.legacy_commit_sha)
        )
        target_legacy_pull = await harness.target_service.pull(
            options=PullOptions(commit_sha=harness.legacy_commit_sha)
        )
        assert source_legacy_pull.success is False
        assert target_legacy_pull.success is False
        assert target_legacy_pull.diagnostics[0].details == {
            "code": "workspace_format_outdated"
        }
        assert "Push" in target_legacy_pull.diagnostics[0].message


@pytest.mark.anyio
async def test_project_workspace_preserves_workflow_source_id_after_rename(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with (
        _serve_remote_commits(
            service,
            (
                "u" * 40,
                _workflow_git_tree(
                    source_id="qa-workflow",
                    alias="qa-workflow",
                    title="QA workflow",
                ),
            ),
        ),
        patch(
            "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
            AsyncMock(return_value=RegistryLock(origins={}, actions={})),
        ),
    ):
        pull_result = await service.pull(options=PullOptions(commit_sha="u" * 40))

    assert pull_result.success is True
    workflow = await session.scalar(
        select(Workflow).where(
            Workflow.workspace_id == svc_role.workspace_id,
            Workflow.alias == "qa-workflow",
        )
    )
    assert workflow is not None
    workflow.alias = "qa-workflow-renamed"
    session.add(workflow)
    await session.flush()

    projection = await service.project_workspace(create_missing_mappings=False)
    legacy_path = f"{WORKFLOW_ROOT}/qa-workflow/definition.yml"
    # The folder follows the title, not the alias or the source id.
    readable_path = f"{WORKFLOW_ROOT}/QA-workflow/definition.yml"

    assert legacy_path not in projection.files
    assert projection.paths[SyncResourceType.WORKFLOW] == {"qa-workflow": readable_path}
    workflow_spec = yaml.safe_load(projection.files[readable_path])
    assert workflow_spec["id"] == "qa-workflow"
    assert workflow_spec["alias"] == "qa-workflow-renamed"


@pytest.mark.anyio
async def test_push_moves_legacy_id_folders_and_renames_without_new_identity(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Readable folders: upgrade an id-named repo, then rename a workflow.

    1. The repo starts in the legacy layout: ``workflows/<source id>/``.
    2. A full push moves the workflow to a folder named after its title and
       deletes the id folder.
    3. A single-workflow push after a title change moves the folder again and
       deletes the old one.
    4. A second workspace pulls each commit and keeps updating the same
       workflow: the ``id`` in the file, not the folder, is the identity.
    """
    source_id = "wf-legacy-id"
    legacy_path = f"{WORKFLOW_ROOT}/{source_id}/definition.yml"
    first_path = f"{WORKFLOW_ROOT}/Triage-alerts/definition.yml"
    renamed_path = f"{WORKFLOW_ROOT}/Triage-incidents/definition.yml"
    legacy_files = _workflow_git_tree(
        source_id=source_id, alias="triage", title="Triage alerts"
    )
    harness = await _legacy_upgrade_harness(
        session,
        source_role=svc_role,
        repo_name="git-sync-readable-paths-qa",
        target_workspace_name="target-readable-paths-workspace",
        legacy_files=legacy_files,
    )
    target_workspace_id = harness.target_role.workspace_id
    assert target_workspace_id is not None

    async def target_workflows() -> list[Workflow]:
        return list(
            (
                await session.scalars(
                    select(Workflow).where(
                        Workflow.workspace_id == target_workspace_id,
                        Workflow.alias == "triage",
                    )
                )
            ).all()
        )

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        # Both workspaces read the legacy layout.
        source_pull = await harness.source_service.pull(
            options=PullOptions(commit_sha=harness.legacy_commit_sha)
        )
        target_pull = await harness.target_service.pull(
            options=PullOptions(commit_sha=harness.legacy_commit_sha)
        )
        assert source_pull.success is True
        assert target_pull.success is True
        [target_workflow] = await target_workflows()
        target_workflow_id = target_workflow.id

        # A full push moves the workflow to its readable folder.
        upgrade = await harness.source_service.export_workspace(
            WorkspaceSyncExportRequest(
                message="Move to readable folders", branch="main", create_pr=False
            )
        )
        assert upgrade.commit.sha is not None
        files = harness.fake_vcs.repo_files(harness.git_url, ref=upgrade.commit.sha)
        assert legacy_path not in files
        assert yaml.safe_load(files[first_path])["id"] == source_id

        upgrade_pull = await harness.target_service.pull(
            options=PullOptions(commit_sha=upgrade.commit.sha)
        )
        assert upgrade_pull.success is True
        assert [workflow.id for workflow in await target_workflows()] == [
            target_workflow_id
        ]

        # Rename the workflow and push only that workflow.
        source_workflow = await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == "triage",
            )
        )
        assert source_workflow is not None
        definition = yaml.safe_load(legacy_files[legacy_path])["definition"]
        renamed_dsl = DSLInput.model_validate(
            {**definition, "title": "Triage incidents"}
        )
        rename = await harness.source_service.export_workflow(
            workflow=source_workflow,
            dsl=renamed_dsl,
            params=WorkspaceSyncExportRequest(
                message="Rename triage workflow", branch="main", create_pr=False
            ),
        )
        assert rename.commit.sha is not None
        files = harness.fake_vcs.repo_files(harness.git_url, ref=rename.commit.sha)
        assert first_path not in files
        assert legacy_path not in files
        renamed_spec = yaml.safe_load(files[renamed_path])
        assert renamed_spec["id"] == source_id
        assert renamed_spec["definition"]["title"] == "Triage incidents"

        rename_pull = await harness.target_service.pull(
            options=PullOptions(commit_sha=rename.commit.sha)
        )

    assert rename_pull.success is True
    # Still one workflow in the target, the same row as before.
    [renamed_target] = await target_workflows()
    assert renamed_target.id == target_workflow_id
    # The target records where it read the workflow, for its own next push.
    await _assert_mapping_targets(
        session,
        role=harness.target_role,
        resource_type=SyncResourceType.WORKFLOW,
        source_id=source_id,
        local_id=target_workflow_id,
    )
    target_mapping = await session.scalar(
        select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == target_workspace_id,
            WorkspaceSyncResourceMapping.source_id == source_id,
        )
    )
    assert target_mapping is not None
    assert target_mapping.source_path == renamed_path


@pytest.mark.anyio
async def test_project_workspace_preserves_mapped_source_ids_after_renames(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        _expanded_full_git_tree(include_schedules=False),
        commit_sha="p" * 40,
    )

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await service.project_workspace()

    tag = await session.scalar(
        select(CaseTag).where(
            CaseTag.workspace_id == svc_role.workspace_id,
            CaseTag.ref == "qa-alert",
        )
    )
    dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
            CaseDropdownDefinition.ref == "qa_resolution_reason",
        )
    )
    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == svc_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_to_triage",
        )
    )
    variable = await session.scalar(
        select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == svc_role.workspace_id,
            WorkspaceVariable.name == "qa_config",
            WorkspaceVariable.environment == "default",
        )
    )
    secret = await session.scalar(
        select(Secret).where(
            Secret.workspace_id == svc_role.workspace_id,
            Secret.name == "qa_threatintel",
            Secret.environment == "default",
        )
    )
    case_fields = await session.scalar(
        select(CaseFields).where(CaseFields.workspace_id == svc_role.workspace_id)
    )
    parent_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-triage-parent",
        )
    )
    table = await session.scalar(
        select(Table).where(
            Table.workspace_id == svc_role.workspace_id,
            Table.name == "qa_indicators",
        )
    )
    skill = await session.scalar(
        select(Skill).where(
            Skill.workspace_id == svc_role.workspace_id,
            Skill.slug == "qa-enrichment-skill",
        )
    )
    assert tag is not None
    assert dropdown is not None
    assert duration is not None
    assert variable is not None
    assert secret is not None
    assert case_fields is not None
    assert parent_preset is not None
    assert table is not None
    assert skill is not None

    tag.name = "QA alert renamed"
    tag.ref = "qa-alert-renamed"
    dropdown.name = "QA resolution reason renamed"
    dropdown.ref = "qa_resolution_reason_renamed"
    duration.name = "qa_time_to_triage_renamed"
    variable.name = "qa_config_renamed"
    secret.name = "qa_threatintel_renamed"
    case_schema = dict(case_fields.schema or {})
    case_schema["qa_vendor_ref"] = case_schema.pop("qa_external_ref")
    case_fields.schema = case_schema
    case_field_mapping = await session.scalar(
        select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == svc_role.workspace_id,
            WorkspaceSyncResourceMapping.resource_type
            == SyncResourceType.CASE_FIELD.value,
            WorkspaceSyncResourceMapping.source_id == "qa_external_ref",
        )
    )
    assert case_field_mapping is not None
    case_field_mapping.local_id = uuid.uuid5(case_fields.id, "qa_vendor_ref")
    parent_preset.name = "QA triage parent 9000"
    parent_preset.slug = "qa-triage-parent-9000"
    skill.slug = "qa-enrichment-restored"
    session.add_all(
        [tag, dropdown, duration, variable, secret, case_fields, parent_preset, skill]
    )
    session.add(case_field_mapping)
    await session.flush()
    await BaseTablesService(session=session, role=svc_role).update_table(
        table,
        TableUpdate(name="qa_indicators_renamed"),
    )

    projection = await service.project_workspace(create_missing_mappings=False)

    # Each renamed resource moves to a path named after its new name, while
    # the ``id`` inside the file keeps its original source id.
    expected = [
        (
            f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml",
            f"{CASE_DROPDOWN_ROOT}/QA-resolution-reason-renamed.yml",
            "qa_resolution_reason",
            {"name": "QA resolution reason renamed"},
        ),
        (
            f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml",
            f"{CASE_DURATION_ROOT}/qa_time_to_triage_renamed.yml",
            "qa_time_to_triage",
            {"name": "qa_time_to_triage_renamed"},
        ),
        (
            f"{VARIABLE_ROOT}/default/qa_config.yml",
            f"{VARIABLE_ROOT}/default/qa_config_renamed.yml",
            "default/qa_config",
            {"name": "qa_config_renamed"},
        ),
        (
            f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml",
            f"{SECRET_METADATA_ROOT}/default/qa_threatintel_renamed.yml",
            "default/qa_threatintel",
            {"name": "qa_threatintel_renamed"},
        ),
        (
            f"{CASE_FIELD_ROOT}/qa_external_ref.yml",
            f"{CASE_FIELD_ROOT}/qa_vendor_ref.yml",
            "qa_external_ref",
            {"name": "qa_vendor_ref"},
        ),
        (
            f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml",
            f"{AGENT_PRESET_ROOT}/qa-triage-parent-9000/preset.yml",
            "qa-triage-parent",
            {"slug": "qa-triage-parent-9000", "name": "QA triage parent 9000"},
        ),
        (
            f"{TABLE_ROOT}/qa_indicators/table.yml",
            f"{TABLE_ROOT}/qa_indicators_renamed/table.yml",
            "qa_indicators",
            {"name": "qa_indicators_renamed"},
        ),
        (
            f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml",
            f"{SKILL_ROOT}/qa-enrichment-restored/skill.yml",
            "qa-enrichment-skill",
            {"slug": "qa-enrichment-restored", "name": "qa-enrichment-skill"},
        ),
    ]
    for old_path, new_path, source_id, fields in expected:
        assert old_path not in projection.files
        resource_spec = yaml.safe_load(projection.files[new_path])
        assert resource_spec["id"] == source_id
        for key, value in fields.items():
            assert resource_spec[key] == value
    # Tags share one bundle file, so a renamed tag stays in it with its id.
    assert f"{CASE_TAG_ROOT}/qa-alert.yml" not in projection.files
    bundled_tags = yaml.safe_load(projection.files[f"{CASE_TAG_ROOT}/_all.yml"])
    assert bundled_tags["tags"] == [
        {"id": "qa-alert", "name": "QA alert renamed", "color": "#D92D20"}
    ]
    # Skill companion files move with the skill folder.
    assert f"{SKILL_ROOT}/qa-enrichment-restored/files/SKILL.md" in projection.files
    assert not any(
        path.startswith(f"{SKILL_ROOT}/qa-enrichment-skill/")
        for path in projection.files
    )


@pytest.mark.anyio
async def test_pull_table_source_id_rename_reassigns_existing_local_mapping(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "u" * 40,
            _table_git_tree(
                source_id="qa_indicators",
                name="qa_indicators",
            ),
        ),
        (
            "v" * 40,
            _table_git_tree(
                source_id="qa_indicators_v2",
                name="qa_indicators",
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="u" * 40))

        assert first_result.success is True
        first_table = await session.scalar(
            select(Table).where(
                Table.workspace_id == svc_role.workspace_id,
                Table.name == "qa_indicators",
            )
        )
        assert first_table is not None
        first_table_id = first_table.id

        second_result = await service.pull(options=PullOptions(commit_sha="v" * 40))

    assert second_result.success is True
    tables = list(
        (
            await session.scalars(
                select(Table).where(
                    Table.workspace_id == svc_role.workspace_id,
                )
            )
        ).all()
    )
    assert len(tables) == 1
    assert tables[0].id == first_table_id
    mappings = list(
        (
            await session.scalars(
                select(WorkspaceSyncResourceMapping).where(
                    WorkspaceSyncResourceMapping.workspace_id == svc_role.workspace_id,
                    WorkspaceSyncResourceMapping.resource_type
                    == SyncResourceType.TABLE.value,
                )
            )
        ).all()
    )
    assert len(mappings) == 1
    assert mappings[0].source_id == "qa_indicators_v2"
    assert mappings[0].source_path == f"{TABLE_ROOT}/qa_indicators_v2/table.yml"
    assert mappings[0].local_id == first_table_id


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("build_tree", "model", "identity_column", "alpha", "beta"),
    [
        pytest.param(
            lambda source_id, identity: _table_git_tree(
                source_id=source_id, name=identity
            ),
            Table,
            Table.name,
            "alpha_table",
            "beta_table",
            id="table-name",
        ),
        pytest.param(
            lambda source_id, identity: _agent_preset_git_tree(
                source_id=source_id, slug=identity, name=identity.title()
            ),
            AgentPreset,
            AgentPreset.slug,
            "alpha",
            "beta",
            id="agent-preset-slug",
        ),
        pytest.param(
            lambda source_id, identity: _workflow_git_tree(
                source_id=source_id,
                alias=identity,
                title=identity.replace("-", " ").capitalize(),
            ),
            Workflow,
            Workflow.alias,
            "alpha-workflow",
            "beta-workflow",
            id="workflow-alias",
        ),
        pytest.param(
            lambda source_id, identity: _case_duration_git_tree(
                source_id=source_id, name=identity
            ),
            CaseDurationDefinition,
            CaseDurationDefinition.name,
            "alpha_duration",
            "beta_duration",
            id="case-duration-name",
        ),
    ],
)
async def test_pull_identity_swap_reuses_source_id_mappings(
    session: AsyncSession,
    svc_role: Role,
    build_tree: Callable[[str, str], dict[str, str]],
    model: Any,
    identity_column: Any,
    alpha: str,
    beta: str,
) -> None:
    """Swapping identities between two mapped resources keeps each local row."""
    service = WorkspaceSyncService(session=session, role=svc_role)

    async def ids_by_identity() -> dict[str, uuid.UUID]:
        rows = await session.execute(
            select(identity_column, model.id).where(
                model.workspace_id == svc_role.workspace_id
            )
        )
        return dict(rows.tuples().all())

    with (
        _serve_remote_commits(
            service,
            (
                "o" * 40,
                _combined_git_tree(
                    build_tree("resource-a", alpha), build_tree("resource-b", beta)
                ),
            ),
            (
                "p" * 40,
                _combined_git_tree(
                    build_tree("resource-a", beta), build_tree("resource-b", alpha)
                ),
            ),
        ),
        patch(
            "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
            AsyncMock(return_value=RegistryLock(origins={}, actions={})),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="o" * 40))
        first_ids = await ids_by_identity()
        second_result = await service.pull(options=PullOptions(commit_sha="p" * 40))

    assert first_result.success is True
    assert second_result.success is True
    assert set(first_ids) == {alpha, beta}
    assert await ids_by_identity() == {
        alpha: first_ids[beta],
        beta: first_ids[alpha],
    }


@pytest.mark.anyio
async def test_pull_older_agent_preset_content_rolls_forward_a_new_version(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    older_files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{AGENT_PRESET_ROOT}/qa-draft/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "qa-draft",
                "slug": "qa-draft",
                "name": "QA draft",
                "instructions": "Restore the older desired configuration.",
            }
        ),
    }

    with _serve_remote_commits(
        service,
        (
            "d" * 40,
            _agent_preset_git_tree(
                source_id="qa-draft",
                slug="qa-draft",
                name="QA draft",
            ),
        ),
        ("e" * 40, older_files),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="d" * 40))
        preset = await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_role.workspace_id,
                AgentPreset.slug == "qa-draft",
            )
        )
        assert preset is not None
        first_version_id = preset.current_version_id
        second_result = await service.pull(options=PullOptions(commit_sha="e" * 40))

    assert first_result.success is True
    assert second_result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-draft",
        )
    )
    assert preset is not None
    assert preset.current_version_id is not None
    assert preset.current_version_id != first_version_id
    assert preset.instructions == "Restore the older desired configuration."


@pytest.mark.anyio
async def test_pull_older_skill_content_rolls_forward_a_new_version(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    older_content = (
        "---\nname: qa-enrichment-skill\n"
        "description: Deterministic enrichment helper\n---\nOlder instructions\n"
    )
    older_files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml": _yaml(
            {
                "version": 1,
                "type": "skill",
                "id": "qa-enrichment-skill",
                "slug": "qa-enrichment-skill",
                "name": "qa-enrichment-skill",
                "description": "Deterministic enrichment helper",
                "files": [
                    {
                        "path": "SKILL.md",
                        "sha256": hashlib.sha256(older_content.encode()).hexdigest(),
                    }
                ],
            }
        ),
        f"{SKILL_ROOT}/qa-enrichment-skill/files/SKILL.md": older_content,
    }

    async def draft_paths_for(skill_id: uuid.UUID) -> list[str]:
        return list(
            (
                await session.scalars(
                    select(SkillDraftFile.path)
                    .where(
                        SkillDraftFile.workspace_id == svc_role.workspace_id,
                        SkillDraftFile.skill_id == skill_id,
                    )
                    .order_by(SkillDraftFile.path.asc())
                )
            ).all()
        )

    with _serve_remote_commits(
        service,
        (
            "d" * 40,
            _skill_git_tree(
                source_id="qa-enrichment-skill",
                slug="qa-enrichment-skill",
                name="qa-enrichment-skill",
            ),
        ),
        ("e" * 40, older_files),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="d" * 40))
        skill = await session.scalar(
            select(Skill).where(
                Skill.workspace_id == svc_role.workspace_id,
                Skill.slug == "qa-enrichment-skill",
            )
        )
        assert skill is not None
        assert skill.current_version_id is not None
        first_version_id = skill.current_version_id
        assert await draft_paths_for(skill.id) == ["SKILL.md"]
        second_result = await service.pull(options=PullOptions(commit_sha="e" * 40))

    assert first_result.success is True
    assert second_result.success is True
    skill = await session.scalar(
        select(Skill).where(
            Skill.workspace_id == svc_role.workspace_id,
            Skill.slug == "qa-enrichment-skill",
        )
    )
    assert skill is not None
    assert skill.current_version_id is not None
    assert skill.current_version_id != first_version_id
    assert await draft_paths_for(skill.id) == ["SKILL.md"]


@pytest.mark.anyio
async def test_pull_unchanged_skill_ignores_inferred_content_type(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    git_tree = _skill_git_tree(
        source_id="qa-enrichment-skill",
        slug="qa-enrichment-skill",
        name="qa-enrichment-skill",
    )

    with _serve_remote_commits(service, ("f" * 40, git_tree), ("g" * 40, git_tree)):
        first_result = await service.pull(options=PullOptions(commit_sha="f" * 40))
        skill = await session.scalar(
            select(Skill).where(
                Skill.workspace_id == svc_role.workspace_id,
                Skill.slug == "qa-enrichment-skill",
            )
        )
        assert skill is not None
        assert skill.current_version_id is not None
        first_version_id = skill.current_version_id

        with patch(
            "tracecat.agent.skill.service.SkillService._guess_content_type",
            return_value="application/octet-stream",
        ):
            second_result = await service.pull(options=PullOptions(commit_sha="g" * 40))

    assert first_result.success is True
    assert second_result.success is True
    await session.refresh(skill)
    assert skill.current_version_id == first_version_id
    version_ids = list(
        (
            await session.scalars(
                select(SkillVersion.id).where(
                    SkillVersion.workspace_id == svc_role.workspace_id,
                    SkillVersion.skill_id == skill.id,
                )
            )
        ).all()
    )
    assert version_ids == [first_version_id]


@pytest.mark.anyio
async def test_pull_skill_slug_rename_reuses_source_id_mapping(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "h" * 40,
            _skill_git_tree(
                source_id="qa-enrichment-skill",
                slug="qa-enrichment-skill",
                name="qa-enrichment-skill",
            ),
        ),
        (
            "i" * 40,
            _skill_git_tree(
                source_id="qa-enrichment-skill",
                slug="qa-enrichment-restored",
                name="qa-enrichment-restored",
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="h" * 40))
        assert first_result.success is True
        first_skill = await session.scalar(
            select(Skill).where(
                Skill.workspace_id == svc_role.workspace_id,
                Skill.slug == "qa-enrichment-skill",
            )
        )
        assert first_skill is not None
        first_skill_id = first_skill.id

        second_result = await service.pull(options=PullOptions(commit_sha="i" * 40))

    assert second_result.success is True
    skills = list(
        (
            await session.scalars(
                select(Skill).where(Skill.workspace_id == svc_role.workspace_id)
            )
        ).all()
    )
    assert len(skills) == 1
    assert skills[0].id == first_skill_id
    assert skills[0].slug == "qa-enrichment-restored"
    assert skills[0].name == "qa-enrichment-restored"
    version = await session.scalar(
        select(SkillVersion).where(
            SkillVersion.workspace_id == svc_role.workspace_id,
            SkillVersion.skill_id == first_skill_id,
            SkillVersion.version == 1,
        )
    )
    assert version is not None
    assert version.name == "qa-enrichment-skill"
    current_version = await session.scalar(
        select(SkillVersion).where(
            SkillVersion.workspace_id == svc_role.workspace_id,
            SkillVersion.id == skills[0].current_version_id,
        )
    )
    assert current_version is not None
    assert current_version.version == 2
    assert current_version.name == "qa-enrichment-restored"


@pytest.mark.anyio
async def test_import_skill_rejects_missing_declared_file_content(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    spec = WorkspaceSpec(
        skills={
            "qa-enrichment-skill": SkillResourceSpec(
                id="qa-enrichment-skill",
                slug="qa-enrichment-skill",
                name="qa-enrichment-skill",
                files=[
                    SkillFileSpec(
                        path="SKILL.md",
                        sha256=hashlib.sha256(b"missing").hexdigest(),
                    )
                ],
                file_contents={},
            )
        }
    )

    with pytest.raises(TracecatValidationError, match="no content was provided"):
        await WorkspaceResourceImportService(
            session=session,
            role=svc_role,
        ).import_non_workflow_resources(spec)


@pytest.mark.anyio
async def test_project_workspace_preserves_binary_skill_file(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    binary_content = b"\x89PNG\r\n\x1a\n\xff\x00"
    encoded_content = base64.b64encode(binary_content).decode("ascii")
    binary_sha256 = hashlib.sha256(binary_content).hexdigest()
    skill_content = "---\nname: binary-skill\n---\nBinary asset instructions\n"
    skill_sha256 = hashlib.sha256(skill_content.encode()).hexdigest()
    spec = WorkspaceSpec(
        skills={
            "binary-skill": SkillResourceSpec(
                id="binary-skill",
                slug="binary-skill",
                name="binary-skill",
                files=[
                    SkillFileSpec(path="SKILL.md", sha256=skill_sha256),
                    SkillFileSpec(
                        path="assets/logo.png",
                        sha256=binary_sha256,
                        encoding="base64",
                    ),
                ],
                file_contents={
                    "SKILL.md": skill_content,
                    "assets/logo.png": f"{encoded_content[:4]}\n{encoded_content[4:]}\n",
                },
            )
        }
    )

    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(spec)

    projection = await WorkspaceSyncService(
        session=session,
        role=svc_role,
    ).project_workspace()

    skill_path = f"{SKILL_ROOT}/binary-skill/skill.yml"
    file_path = f"{SKILL_ROOT}/binary-skill/files/assets/logo.png"
    projected_spec = yaml.safe_load(projection.files[skill_path])
    assert sorted(projected_spec["files"], key=lambda item: item["path"]) == [
        {"path": "SKILL.md", "sha256": skill_sha256},
        {
            "path": "assets/logo.png",
            "sha256": binary_sha256,
            "encoding": "base64",
        },
    ]
    assert projection.files[file_path] == encoded_content


@pytest.mark.anyio
@pytest.mark.parametrize("conflicting_names", [False, True])
async def test_pull_skill_slug_swap_reuses_source_id_mappings(
    session: AsyncSession,
    svc_role: Role,
    conflicting_names: bool,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "s" * 40,
            _combined_git_tree(
                _skill_git_tree(
                    source_id="skill-a",
                    slug="alpha-skill",
                    name="alpha-skill",
                ),
                _skill_git_tree(
                    source_id="skill-b",
                    slug="beta-skill",
                    name="beta-skill",
                ),
            ),
        ),
        (
            "t" * 40,
            _combined_git_tree(
                _skill_git_tree(
                    source_id="skill-a",
                    slug="beta-skill",
                    name="alpha-skill" if conflicting_names else "beta-skill",
                ),
                _skill_git_tree(
                    source_id="skill-b",
                    slug="alpha-skill",
                    name="alpha-skill",
                ),
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="s" * 40))
        alpha_id = await session.scalar(
            select(Skill.id).where(
                Skill.workspace_id == svc_role.workspace_id,
                Skill.slug == "alpha-skill",
            )
        )
        beta_id = await session.scalar(
            select(Skill.id).where(
                Skill.workspace_id == svc_role.workspace_id,
                Skill.slug == "beta-skill",
            )
        )
        previous_heads = dict(
            (await session.execute(select(Skill.id, Skill.current_version_id)))
            .tuples()
            .all()
        )
        second_result = await service.pull(options=PullOptions(commit_sha="t" * 40))

    assert first_result.success is True
    assert second_result.success is not conflicting_names
    assert alpha_id is not None
    assert beta_id is not None
    skills = {
        skill.slug: skill.id
        for skill in (
            await session.scalars(
                select(Skill).where(Skill.workspace_id == svc_role.workspace_id)
            )
        ).all()
    }
    if conflicting_names:
        assert skills == {"alpha-skill": alpha_id, "beta-skill": beta_id}
        assert (
            dict(
                (await session.execute(select(Skill.id, Skill.current_version_id)))
                .tuples()
                .all()
            )
            == previous_heads
        )
    else:
        assert skills == {"alpha-skill": beta_id, "beta-skill": alpha_id}


@pytest.mark.anyio
async def test_pull_workflow_source_id_rename_reuses_alias_mapping(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with (
        _serve_remote_commits(
            service,
            (
                "y" * 40,
                _workflow_git_tree(
                    source_id="old-triage",
                    alias="triage-alert",
                    title="Triage alert",
                ),
            ),
            (
                "z" * 40,
                _workflow_git_tree(
                    source_id="new-triage",
                    alias="triage-alert",
                    title="Triage alert",
                ),
            ),
        ),
        patch(
            "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
            AsyncMock(return_value=RegistryLock(origins={}, actions={})),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="y" * 40))
        assert first_result.success is True
        first_workflow = await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == "triage-alert",
            )
        )
        assert first_workflow is not None
        first_workflow_id = first_workflow.id

        second_result = await service.pull(options=PullOptions(commit_sha="z" * 40))

    assert second_result.success is True
    workflows = list(
        (
            await session.scalars(
                select(Workflow).where(Workflow.workspace_id == svc_role.workspace_id)
            )
        ).all()
    )
    assert len(workflows) == 1
    assert workflows[0].id == first_workflow_id
    assert workflows[0].alias == "triage-alert"
    assert (
        await _mapping_for(
            session,
            role=svc_role,
            resource_type=SyncResourceType.WORKFLOW,
            source_id="old-triage",
        )
        is None
    )
    await _assert_mapping_targets(
        session,
        role=svc_role,
        resource_type=SyncResourceType.WORKFLOW,
        source_id="new-triage",
        local_id=first_workflow_id,
    )


@pytest.mark.anyio
async def test_pull_case_dropdown_ref_swap_reuses_source_id_mappings(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "h" * 40,
            _combined_git_tree(
                _case_dropdown_git_tree(
                    source_id="alpha_reason",
                    name="Alpha reason",
                ),
                _case_dropdown_git_tree(
                    source_id="beta_reason",
                    name="Beta reason",
                ),
            ),
        ),
        (
            "i" * 40,
            _combined_git_tree(
                _case_dropdown_git_tree(
                    source_id="alpha_reason",
                    name="Alpha reason",
                ),
                _case_dropdown_git_tree(
                    source_id="beta_reason",
                    name="Beta reason",
                ),
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="h" * 40))
        assert first_result.success is True
        alpha = await session.scalar(
            select(CaseDropdownDefinition).where(
                CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
                CaseDropdownDefinition.ref == "alpha_reason",
            )
        )
        beta = await session.scalar(
            select(CaseDropdownDefinition).where(
                CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
                CaseDropdownDefinition.ref == "beta_reason",
            )
        )
        assert alpha is not None
        assert beta is not None
        alpha_id, beta_id = alpha.id, beta.id

        # Swap the refs locally between pulls, parking one row under a temporary
        # ref so this setup does not itself trip the unique constraint. The
        # mappings still resolve "alpha_reason" -> alpha and "beta_reason" -> beta.
        alpha.ref = "tmp_swap_reason"
        session.add(alpha)
        await session.flush()
        beta.ref = "alpha_reason"
        session.add(beta)
        await session.flush()
        alpha.ref = "beta_reason"
        session.add(alpha)
        await session.flush()

        # The second pull restores each row to its mapped ref. Without a parking
        # phase, writing "alpha_reason" back onto alpha collides with beta, which
        # still owns it mid-loop.
        second_result = await service.pull(options=PullOptions(commit_sha="i" * 40))

    assert second_result.success is True
    dropdowns = {
        dropdown.ref: dropdown.id
        for dropdown in (
            await session.scalars(
                select(CaseDropdownDefinition).where(
                    CaseDropdownDefinition.workspace_id == svc_role.workspace_id
                )
            )
        ).all()
    }
    assert dropdowns == {"alpha_reason": alpha_id, "beta_reason": beta_id}


@pytest.mark.anyio
async def test_pull_case_field_name_swap_reuses_source_id_mappings(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "f" * 40,
            _combined_git_tree(
                _case_field_git_tree(source_id="field-a", name="alpha_field"),
                _case_field_git_tree(source_id="field-b", name="beta_field"),
            ),
        ),
        (
            "g" * 40,
            _combined_git_tree(
                _case_field_git_tree(source_id="field-a", name="beta_field"),
                _case_field_git_tree(source_id="field-b", name="alpha_field"),
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="f" * 40))
        definition = await session.scalar(
            select(CaseFields).where(CaseFields.workspace_id == svc_role.workspace_id)
        )
        assert definition is not None
        schema_id = definition.id
        first_local_ids = {
            "field-a": uuid.uuid5(schema_id, "alpha_field"),
            "field-b": uuid.uuid5(schema_id, "beta_field"),
        }
        second_result = await service.pull(options=PullOptions(commit_sha="g" * 40))

    assert first_result.success is True
    assert second_result.success is True
    definition = await session.scalar(
        select(CaseFields).where(CaseFields.workspace_id == svc_role.workspace_id)
    )
    assert definition is not None
    assert set(definition.schema) == {"alpha_field", "beta_field"}
    mappings = {
        mapping.source_id: mapping.local_id
        for mapping in (
            await session.scalars(
                select(WorkspaceSyncResourceMapping).where(
                    WorkspaceSyncResourceMapping.workspace_id == svc_role.workspace_id,
                    WorkspaceSyncResourceMapping.resource_type
                    == SyncResourceType.CASE_FIELD.value,
                )
            )
        ).all()
    }
    assert mappings["field-a"] == uuid.uuid5(schema_id, "beta_field")
    assert mappings["field-b"] == uuid.uuid5(schema_id, "alpha_field")
    assert mappings != first_local_ids


@pytest.mark.anyio
async def test_pull_simple_resource_renames_reuse_source_id_mappings(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "s" * 40,
            _simple_resource_rename_git_tree(
                tag_name="QA alert",
                dropdown_name="QA resolution reason",
                duration_name="QA time to triage",
                variable_name="qa_config",
                secret_name="qa_threatintel",
            ),
        ),
        (
            "t" * 40,
            _simple_resource_rename_git_tree(
                tag_name="QA alert renamed",
                dropdown_name="QA resolution reason renamed",
                duration_name="QA time to triage renamed",
                variable_name="qa_config_renamed",
                secret_name="qa_threatintel_renamed",
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="s" * 40))
        assert first_result.success is True
        first_tag = await session.scalar(
            select(CaseTag).where(
                CaseTag.workspace_id == svc_role.workspace_id,
                CaseTag.ref == "qa-alert",
            )
        )
        first_dropdown = await session.scalar(
            select(CaseDropdownDefinition).where(
                CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
                CaseDropdownDefinition.ref == "qa_resolution_reason",
            )
        )
        first_duration = await session.scalar(
            select(CaseDurationDefinition).where(
                CaseDurationDefinition.workspace_id == svc_role.workspace_id,
                CaseDurationDefinition.name == "QA time to triage",
            )
        )
        first_variable = await session.scalar(
            select(WorkspaceVariable).where(
                WorkspaceVariable.workspace_id == svc_role.workspace_id,
                WorkspaceVariable.name == "qa_config",
                WorkspaceVariable.environment == "default",
            )
        )
        first_secret = await session.scalar(
            select(Secret).where(
                Secret.workspace_id == svc_role.workspace_id,
                Secret.name == "qa_threatintel",
                Secret.environment == "default",
            )
        )
        assert first_tag is not None
        assert first_dropdown is not None
        assert first_duration is not None
        assert first_variable is not None
        assert first_secret is not None
        first_ids = {
            "tag": first_tag.id,
            "dropdown": first_dropdown.id,
            "duration": first_duration.id,
            "variable": first_variable.id,
            "secret": first_secret.id,
        }

        second_result = await service.pull(options=PullOptions(commit_sha="t" * 40))

    assert second_result.success is True
    tags = list(
        (
            await session.scalars(
                select(CaseTag).where(CaseTag.workspace_id == svc_role.workspace_id)
            )
        ).all()
    )
    dropdowns = list(
        (
            await session.scalars(
                select(CaseDropdownDefinition).where(
                    CaseDropdownDefinition.workspace_id == svc_role.workspace_id
                )
            )
        ).all()
    )
    durations = list(
        (
            await session.scalars(
                select(CaseDurationDefinition).where(
                    CaseDurationDefinition.workspace_id == svc_role.workspace_id
                )
            )
        ).all()
    )
    variables = list(
        (
            await session.scalars(
                select(WorkspaceVariable).where(
                    WorkspaceVariable.workspace_id == svc_role.workspace_id
                )
            )
        ).all()
    )
    secrets = list(
        (
            await session.scalars(
                select(Secret).where(Secret.workspace_id == svc_role.workspace_id)
            )
        ).all()
    )

    assert len(tags) == 1
    assert tags[0].id == first_ids["tag"]
    assert tags[0].name == "QA alert renamed"
    assert tags[0].ref == "qa-alert"
    assert len(dropdowns) == 1
    assert dropdowns[0].id == first_ids["dropdown"]
    assert dropdowns[0].name == "QA resolution reason renamed"
    assert dropdowns[0].ref == "qa_resolution_reason"
    assert len(durations) == 1
    assert durations[0].id == first_ids["duration"]
    assert durations[0].name == "QA time to triage renamed"
    assert len(variables) == 1
    assert variables[0].id == first_ids["variable"]
    assert variables[0].name == "qa_config_renamed"
    assert variables[0].environment == "default"
    assert len(secrets) == 1
    assert secrets[0].id == first_ids["secret"]
    assert secrets[0].name == "qa_threatintel_renamed"
    assert secrets[0].environment == "default"


@pytest.mark.anyio
async def test_agent_preset_import_resolves_parent_before_child_order(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{AGENT_PRESET_ROOT}/a-parent/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "a-parent",
                "slug": "a-parent",
                "name": "A parent",
                "subagents": [{"slug": "z-child"}],
            }
        ),
        f"{AGENT_PRESET_ROOT}/z-child/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "z-child",
                "slug": "z-child",
                "name": "Z child",
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="h" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    parent = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "a-parent",
        )
    )
    child = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "z-child",
        )
    )
    assert parent is not None
    assert child is not None
    assert child.current_version_id is not None
    assert parent.agents["enabled"] is True
    assert parent.agents["subagents"][0]["preset_version_id"] == str(
        child.current_version_id
    )


@pytest.mark.anyio
async def test_agent_preset_sync_preserves_subagent_options(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{AGENT_PRESET_ROOT}/a-parent/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "a-parent",
                "slug": "a-parent",
                "name": "A parent",
                "subagents": [
                    {
                        "slug": "z-child",
                        "name": "evidence-child",
                        "description": "Collect evidence",
                        "max_turns": 3,
                    }
                ],
            }
        ),
        f"{AGENT_PRESET_ROOT}/z-child/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "z-child",
                "slug": "z-child",
                "name": "Z child",
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="j" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    parent = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "a-parent",
        )
    )
    child = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "z-child",
        )
    )
    assert parent is not None
    assert child is not None
    assert child.current_version_id is not None
    imported_subagent = parent.agents["subagents"][0]
    assert imported_subagent["preset_version_id"] == str(child.current_version_id)
    assert imported_subagent["preset_version"] == 1
    assert imported_subagent["name"] == "evidence-child"
    assert imported_subagent["description"] == "Collect evidence"
    assert imported_subagent["max_turns"] == 3

    projection = await service.project_workspace(create_missing_mappings=False)
    parent_spec = yaml.safe_load(
        projection.files[f"{AGENT_PRESET_ROOT}/a-parent/preset.yml"]
    )
    assert parent_spec["subagents"] == [
        {
            "slug": "z-child",
            "name": "evidence-child",
            "description": "Collect evidence",
            "max_turns": 3,
        }
    ]


@pytest.mark.anyio
async def test_agent_preset_import_creates_new_version_without_mutating_history(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)

    with _serve_remote_commits(
        service,
        (
            "i" * 40,
            _agent_preset_git_tree(
                source_id="qa-versioned",
                slug="qa-versioned",
                name="QA versioned",
                instructions="Original instructions",
            ),
        ),
        (
            "j" * 40,
            _agent_preset_git_tree(
                source_id="qa-versioned",
                slug="qa-versioned",
                name="QA versioned",
                instructions="Updated instructions",
                version_number=2,
            ),
        ),
    ):
        first_result = await service.pull(options=PullOptions(commit_sha="i" * 40))
        second_result = await service.pull(options=PullOptions(commit_sha="j" * 40))

    assert first_result.success is True
    assert second_result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-versioned",
        )
    )
    assert preset is not None
    versions = list(
        (
            await session.scalars(
                select(AgentPresetVersion)
                .where(
                    AgentPresetVersion.workspace_id == svc_role.workspace_id,
                    AgentPresetVersion.preset_id == preset.id,
                )
                .order_by(AgentPresetVersion.version.asc())
            )
        ).all()
    )
    assert [version.instructions for version in versions] == [
        "Original instructions",
        "Updated instructions",
    ]
    assert preset.current_version_id == versions[-1].id


@pytest.mark.anyio
async def test_agent_preset_sync_preserves_enabled_local_catalog_id(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider="openai",
        model_name="gpt-5.5",
    )
    files = _agent_preset_git_tree(
        source_id="qa-catalog-backed",
        slug="qa-catalog-backed",
        name="QA catalog backed",
    )
    preset_path = f"{AGENT_PRESET_ROOT}/qa-catalog-backed/preset.yml"
    preset_spec = yaml.safe_load(files[preset_path])
    preset_spec["catalog_id"] = str(catalog.id)
    preset_spec["model_provider"] = catalog.model_provider
    preset_spec["model_name"] = catalog.model_name
    files[preset_path] = _yaml(preset_spec)

    snapshot, diagnostics = await service.parse_files(files, commit_sha="l" * 40)

    assert diagnostics == []
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-catalog-backed",
        )
    )
    assert preset is not None
    assert preset.catalog_id == catalog.id
    version = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.workspace_id == svc_role.workspace_id,
            AgentPresetVersion.preset_id == preset.id,
        )
    )
    assert version is not None
    assert version.catalog_id == catalog.id

    projection = await service.project_workspace(create_missing_mappings=False)
    projected_spec = yaml.safe_load(projection.files[preset_path])
    assert projected_spec["catalog_id"] == str(catalog.id)


@pytest.mark.anyio
async def test_agent_preset_sync_correlates_catalog_backed_desired_head(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    local_catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider="custom-model-provider",
        model_name="qa-custom-model",
    )

    source_catalog_id = uuid.uuid4()
    source_base_url = "https://source-model-gateway.example.com"
    files = _agent_preset_git_tree(
        source_id="qa-cross-environment-catalog",
        slug="qa-cross-environment-catalog",
        name="QA cross-environment catalog",
        version_number=2,
    )
    current_path = f"{AGENT_PRESET_ROOT}/qa-cross-environment-catalog/preset.yml"
    _patch_yaml_file(
        files,
        current_path,
        {
            "catalog_id": str(source_catalog_id),
            "model_provider": "custom-model-provider",
            "model_name": "qa-custom-model",
            "base_url": source_base_url,
        },
    )
    snapshot, diagnostics = await service.parse_files(files, commit_sha="m" * 40)
    assert diagnostics == []
    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-cross-environment-catalog",
        )
    )
    assert preset is not None
    assert preset.catalog_id == local_catalog.id
    versions = list(
        (
            await session.scalars(
                select(AgentPresetVersion)
                .where(AgentPresetVersion.preset_id == preset.id)
                .order_by(AgentPresetVersion.version)
            )
        ).all()
    )
    assert [version.version for version in versions] == [1]
    assert {version.catalog_id for version in versions} == {local_catalog.id}
    assert {version.base_url for version in versions} == {None}


@pytest.mark.anyio
async def test_agent_preset_correlation_clears_source_base_url_for_openai(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Remapping a cross-environment catalog UUID must clear its base URL.

    The deployment-local URL must not send the target's provider credentials to
    the source deployment's endpoint because OpenAI and Anthropic honor a preset
    base URL override at the gateway.
    """
    service = WorkspaceSyncService(session=session, role=svc_role)
    local_catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider="openai",
        model_name="gpt-5.2",
    )

    files = _agent_preset_git_tree(
        source_id="qa-openai-cross-env",
        slug="qa-openai-cross-env",
        name="QA OpenAI cross-environment catalog",
    )
    preset_path = f"{AGENT_PRESET_ROOT}/qa-openai-cross-env/preset.yml"
    _patch_yaml_file(
        files,
        preset_path,
        {
            "catalog_id": str(uuid.uuid4()),
            "model_provider": "openai",
            "model_name": "gpt-5.2",
            "base_url": "https://source-deployment.example.com/v1",
        },
    )

    snapshot, diagnostics = await service.parse_files(files, commit_sha="n" * 40)
    assert diagnostics == []
    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-openai-cross-env",
        )
    )
    assert preset is not None
    assert preset.catalog_id == local_catalog.id
    assert preset.base_url is None
    version = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.workspace_id == svc_role.workspace_id,
            AgentPresetVersion.preset_id == preset.id,
        )
    )
    assert version is not None
    assert version.catalog_id == local_catalog.id
    assert version.base_url is None


@pytest.mark.anyio
async def test_agent_preset_dry_run_correlates_catalog_id_without_spurious_diff(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A correlated catalog UUID must not cause a spurious dry-run modification.

    A cross-environment catalog UUID that correlates to the enabled local model must
    not surface as a spurious agent-preset modification in the dry-run preview; the
    preview must match what a real import would change (nothing).
    """
    service = WorkspaceSyncService(session=session, role=svc_role)
    local_catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider="custom-model-provider",
        model_name="qa-preview-correlated-model",
    )

    files = _agent_preset_git_tree(
        source_id="qa-preview-correlated",
        slug="qa-preview-correlated",
        name="QA preview correlated",
    )
    preset_path = f"{AGENT_PRESET_ROOT}/qa-preview-correlated/preset.yml"
    _patch_yaml_file(
        files,
        preset_path,
        {
            "catalog_id": str(uuid.uuid4()),
            "model_provider": "custom-model-provider",
            "model_name": "qa-preview-correlated-model",
        },
    )

    snapshot, diagnostics = await service.parse_files(files, commit_sha="o" * 40)
    assert diagnostics == []
    import_result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert import_result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-preview-correlated",
        )
    )
    assert preset is not None
    assert preset.catalog_id == local_catalog.id

    transport = AsyncMock(
        read_files=AsyncMock(
            return_value=VcsTreeSnapshot(
                commit_sha="p" * 40,
                tree_sha="preview-tree",
                files=files,
            )
        )
    )
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(
            host="github.com",
            org="TracecatHQ",
            repo="git-sync-catalog-preview-qa",
        )
    )

    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        result = await service.pull(
            options=PullOptions(commit_sha="p" * 40, dry_run=True)
        )

    assert result.success is True
    assert result.diagnostics == []
    assert result.resource_diffs == []
    assert result.message == "Dry run completed - 0 resource change(s) detected"


@pytest.mark.anyio
async def test_agent_preset_sync_requires_an_ambiguous_catalog_choice_per_pull(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An ambiguous target must be selected for each preview/apply interaction."""
    model_provider = "custom-model-provider"
    model_name = "qa-shared-choice-model"
    catalog_rows: list[AgentCatalog] = []
    for display_name, base_url in (
        ("QA Provider East", "https://east.models.example.com/v1"),
        ("QA Provider West", "https://west.models.example.com/v1"),
    ):
        provider = AgentCustomProvider(
            organization_id=svc_role.organization_id,
            display_name=display_name,
            base_url=base_url,
        )
        session.add(provider)
        await session.flush()
        catalog = await _enable_org_catalog(
            session,
            org_id=svc_role.organization_id,
            custom_provider_id=provider.id,
            model_provider=model_provider,
            model_name=model_name,
        )
        catalog_rows.append(catalog)

    source_catalog_id = uuid.uuid4()
    source_id = "qa-catalog-choice"
    files = _agent_preset_git_tree(
        source_id=source_id,
        slug=source_id,
        name="QA catalog choice",
    )
    version_one_path = f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml"
    _patch_yaml_file(
        files,
        version_one_path,
        {
            "catalog_id": str(source_catalog_id),
            "model_provider": model_provider,
            "model_name": model_name,
            "base_url": "https://source.models.example.com/v1",
        },
    )

    transport = AsyncMock(
        read_files=AsyncMock(
            return_value=VcsTreeSnapshot(
                commit_sha="r" * 40,
                tree_sha="choice-tree-1",
                files=files,
            )
        )
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(
            host="github.com",
            org="TracecatHQ",
            repo="git-sync-catalog-choice-qa",
        )
    )

    chosen_catalog = catalog_rows[1]
    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        ambiguous_preview = await service.pull(
            options=PullOptions(commit_sha="r" * 40, dry_run=True)
        )

        assert ambiguous_preview.success is False
        assert ambiguous_preview.resource_diffs == []
        requirements = ambiguous_preview.catalog_mapping_requirements or []
        assert len(requirements) == 1
        requirement = requirements[0]
        assert requirement.reason == "ambiguous"
        assert requirement.source_catalog_id == source_catalog_id
        assert {candidate.catalog_id for candidate in requirement.candidates} == {
            row.id for row in catalog_rows
        }
        assert [affected.version for affected in requirement.affected_presets] == [None]
        assert (
            await session.scalar(
                select(AgentPreset).where(
                    AgentPreset.workspace_id == svc_role.workspace_id,
                    AgentPreset.slug == source_id,
                )
            )
            is None
        )

        invalid_apply = await service.pull(
            options=PullOptions(
                commit_sha="r" * 40,
                catalog_mappings={source_catalog_id: uuid.uuid4()},
            )
        )
        assert invalid_apply.success is False
        assert (invalid_apply.catalog_mapping_requirements or [])[0].reason == (
            "invalid_selection"
        )

        selected_preview = await service.pull(
            options=PullOptions(
                commit_sha="r" * 40,
                dry_run=True,
                catalog_mappings={source_catalog_id: chosen_catalog.id},
            )
        )
        assert selected_preview.success is True

        applied = await service.pull(
            options=PullOptions(
                commit_sha="r" * 40,
                catalog_mappings={source_catalog_id: chosen_catalog.id},
            )
        )
        assert applied.success is True

        next_preview = await service.pull(
            options=PullOptions(commit_sha="r" * 40, dry_run=True)
        )
        assert next_preview.success is False
        assert len(next_preview.catalog_mapping_requirements or []) == 1

    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == source_id,
        )
    )
    assert preset is not None
    version_one = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.preset_id == preset.id,
            AgentPresetVersion.version == 1,
        )
    )
    assert version_one is not None
    assert version_one.catalog_id == chosen_catalog.id
    assert version_one.base_url is None


@pytest.mark.anyio
async def test_workspace_sync_catalog_mapping_rewrites_preset_and_nested_workflow(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """One explicit source choice must govern every reference in the snapshot."""
    model_provider = "custom-model-provider"
    model_name = "qa-shared-preset-workflow-model"
    candidates = await _enable_duplicate_catalog_candidates(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    chosen_catalog = candidates[1]
    source_catalog_id = uuid.uuid4()
    preset_source_id = "qa-shared-catalog-preset"
    workflow_source_id = "qa-shared-catalog-workflow"
    workflow_alias = "qa-shared-catalog-workflow"
    files = _combined_git_tree(
        _agent_preset_git_tree(
            source_id=preset_source_id,
            slug=preset_source_id,
            name="QA shared catalog preset",
        ),
        _workflow_agent_git_tree(
            source_id=workflow_source_id,
            alias=workflow_alias,
            title="QA shared catalog workflow",
            action_ref="run_shared_agent",
            action_args={
                "user_prompt": "Investigate the event.",
                "model": {
                    "model_provider": model_provider,
                    "model_name": model_name,
                    "catalog_id": str(source_catalog_id),
                    "base_url": "https://source-nested.models.example.com/v1",
                },
            },
        ),
    )
    preset_version_path = f"{AGENT_PRESET_ROOT}/{preset_source_id}/preset.yml"
    _patch_yaml_file(
        files,
        preset_version_path,
        {
            "catalog_id": str(source_catalog_id),
            "model_provider": model_provider,
            "model_name": model_name,
            "base_url": "https://source-preset.models.example.com/v1",
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, parse_diagnostics = await service.parse_files(
        files,
        commit_sha="s" * 40,
    )
    assert parse_diagnostics == []

    mappings = {source_catalog_id: chosen_catalog.id}
    prepared = await service._prepare_snapshot_for_import(
        snapshot,
        requested_catalog_mappings=mappings,
    )

    assert prepared.diagnostics == []
    assert prepared.catalog_mapping_requirements == []
    prepared_version = prepared.snapshot.spec.agent_presets[preset_source_id]
    assert prepared_version.catalog_id == chosen_catalog.id
    assert prepared_version.base_url is None
    prepared_action_args = (
        prepared.snapshot.spec.workflows[workflow_source_id].definition.actions[0].args
    )
    assert "catalog_id" not in prepared_action_args
    assert "base_url" not in prepared_action_args
    prepared_nested_model = prepared_action_args["model"]
    assert isinstance(prepared_nested_model, dict)
    assert prepared_nested_model["catalog_id"] == str(chosen_catalog.id)
    assert prepared_nested_model["base_url"] is None

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        result = await service._import_snapshot(
            snapshot,
            sync_schedules=False,
            requested_catalog_mappings=mappings,
        )

    assert result.success is True
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == preset_source_id,
        )
    )
    assert preset is not None
    imported_version = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.preset_id == preset.id,
            AgentPresetVersion.version == 1,
        )
    )
    assert imported_version is not None
    assert imported_version.catalog_id == chosen_catalog.id
    assert imported_version.base_url is None
    imported_args = await _imported_workflow_action_args(
        session,
        workspace_id=svc_role.workspace_id,
        workflow_alias=workflow_alias,
        action_type="ai.agent",
    )
    assert "catalog_id" not in imported_args
    assert "base_url" not in imported_args
    imported_nested_model = imported_args["model"]
    assert isinstance(imported_nested_model, dict)
    assert imported_nested_model["catalog_id"] == str(chosen_catalog.id)
    assert imported_nested_model["base_url"] is None


@pytest.mark.anyio
async def test_workspace_sync_workflow_catalog_ambiguity_blocks_preview_and_apply(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Workflow-only ambiguity must report the same requirement on both paths."""
    model_provider = "custom-model-provider"
    model_name = "qa-workflow-ambiguous-model"
    candidates = await _enable_duplicate_catalog_candidates(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    source_catalog_id = uuid.uuid4()
    workflow_source_id = "qa-workflow-ambiguous"
    workflow_title = "QA workflow ambiguous"
    action_ref = "run_ambiguous_agent"
    files = _workflow_agent_git_tree(
        source_id=workflow_source_id,
        alias=workflow_source_id,
        title=workflow_title,
        action_ref=action_ref,
        action_args={
            "user_prompt": "Investigate the event.",
            "model_provider": model_provider,
            "model_name": model_name,
            "catalog_id": str(source_catalog_id),
        },
    )
    transport = AsyncMock(
        read_files=AsyncMock(
            return_value=VcsTreeSnapshot(
                commit_sha="t" * 40,
                tree_sha="workflow-ambiguity-tree",
                files=files,
            )
        )
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(
            host="github.com",
            org="TracecatHQ",
            repo="git-sync-workflow-ambiguity-qa",
        )
    )

    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        preview = await service.pull(
            options=PullOptions(commit_sha="t" * 40, dry_run=True)
        )
        apply = await service.pull(options=PullOptions(commit_sha="t" * 40))

    assert preview.success is False
    assert apply.success is False
    assert preview.catalog_mapping_requirements == (apply.catalog_mapping_requirements)
    requirements = preview.catalog_mapping_requirements or []
    assert len(requirements) == 1
    requirement = requirements[0]
    assert requirement.reason == "ambiguous"
    assert requirement.source_catalog_id == source_catalog_id
    assert {candidate.catalog_id for candidate in requirement.candidates} == {
        candidate.id for candidate in candidates
    }
    assert requirement.affected_presets == []
    assert len(requirement.affected_workflows) == 1
    affected = requirement.affected_workflows[0]
    assert affected.workflow_source_id == workflow_source_id
    assert affected.workflow_path == (
        f"{WORKFLOW_ROOT}/{workflow_source_id}/definition.yml"
    )
    assert affected.workflow_title == workflow_title
    assert affected.action_ref == action_ref
    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == workflow_source_id,
            )
        )
        is None
    )


@pytest.mark.anyio
async def test_workspace_sync_workflow_catalog_auto_resolves_single_candidate(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    model_provider = "custom-model-provider"
    model_name = "qa-workflow-single-model"
    local_catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    source_catalog_id = uuid.uuid4()
    workflow_alias = "qa-workflow-single-catalog"
    files = _workflow_agent_git_tree(
        source_id=workflow_alias,
        alias=workflow_alias,
        title="QA workflow single catalog",
        action_ref="run_single_agent",
        action_type="ai.action",
        action_args={
            "user_prompt": "Investigate the event.",
            "catalog_id": str(source_catalog_id),
            "base_url": "https://source-flat.models.example.com/v1",
            "model": {
                "model_provider": model_provider,
                "model_name": model_name,
                "base_url": "https://source-nested.models.example.com/v1",
            },
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="u" * 40)
    assert diagnostics == []

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True
    imported_args = await _imported_workflow_action_args(
        session,
        workspace_id=svc_role.workspace_id,
        workflow_alias=workflow_alias,
        action_type="ai.action",
    )
    assert imported_args["catalog_id"] == str(local_catalog.id)
    assert imported_args["base_url"] is None
    imported_nested_model = imported_args["model"]
    assert isinstance(imported_nested_model, dict)
    assert imported_nested_model["base_url"] is None


@pytest.mark.anyio
async def test_workspace_sync_workflow_catalog_rejects_non_candidate_selection(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    model_provider = "custom-model-provider"
    model_name = "qa-workflow-invalid-selection-model"
    await _enable_duplicate_catalog_candidates(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    non_candidate = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name="qa-different-model",
    )
    source_catalog_id = uuid.uuid4()
    workflow_alias = "qa-workflow-invalid-selection"
    files = _workflow_agent_git_tree(
        source_id=workflow_alias,
        alias=workflow_alias,
        title="QA workflow invalid selection",
        action_ref="run_invalid_selection_agent",
        action_args={
            "user_prompt": "Investigate the event.",
            "model_provider": model_provider,
            "model_name": model_name,
            "catalog_id": str(source_catalog_id),
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="v" * 40)
    assert diagnostics == []

    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_catalog_mappings={source_catalog_id: non_candidate.id},
    )

    assert result.success is False
    requirements = result.catalog_mapping_requirements or []
    assert len(requirements) == 1
    assert requirements[0].reason == "invalid_selection"
    assert requirements[0].affected_presets == []
    assert [affected.action_ref for affected in requirements[0].affected_workflows] == [
        "run_invalid_selection_agent"
    ]
    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == workflow_alias,
            )
        )
        is None
    )


@pytest.mark.anyio
async def test_workspace_sync_preserves_templated_workflow_catalog_id(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A templated catalog_id is a runtime value: never blocked, never rewritten."""
    model_provider = "custom-model-provider"
    model_name = "qa-workflow-templated-catalog-model"
    await _enable_duplicate_catalog_candidates(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    model_args = {
        "model_provider": model_provider,
        "model_name": model_name,
        "catalog_id": "${{ VARS.catalog_id }}",
    }
    workflow_alias = "qa-workflow-templated-catalog"
    files = _workflow_agent_git_tree(
        source_id=workflow_alias,
        alias=workflow_alias,
        title="QA workflow templated catalog ID",
        action_ref="run_templated_agent",
        action_args={
            "user_prompt": "Investigate the event.",
            "model": dict(model_args),
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="x" * 40)
    assert diagnostics == []

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True, result.diagnostics
    assert result.diagnostics == []
    workflow = await session.scalar(
        select(Workflow).where(
            Workflow.workspace_id == svc_role.workspace_id,
            Workflow.alias == workflow_alias,
        )
    )
    assert workflow is not None
    action = next(a for a in workflow.actions if a.ref == "run_templated_agent")
    assert yaml.safe_load(action.inputs)["model"] == model_args


@pytest.mark.anyio
async def test_mcp_integration_exact_match_auto_resolves_without_interaction(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An exact slug/server_type/auth_type hint resolves with no user choice."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear",
    )
    source_mcp_id = uuid.uuid4()
    source_id = "qa-mcp-exact"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP exact"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        {
            "mcp_integrations": [str(source_mcp_id)],
            "mcp_integration_hints": {
                str(source_mcp_id): _mcp_hint(slug="linear_mcp", name="Linear")
            },
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="m" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert prepared.mcp_integration_mapping_requirements == []
    prepared_version = prepared.snapshot.spec.agent_presets[source_id]
    assert prepared_version.mcp_integrations == [str(local.id)]
    assert prepared_version.mcp_integration_hints == {
        local.id: McpIntegrationHint(
            slug="linear_mcp",
            server_type="http",
            auth_type="OAUTH2",
            name="Linear",
        )
    }

    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == source_id,
        )
    )
    assert preset is not None
    version = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.preset_id == preset.id,
            AgentPresetVersion.version == 1,
        )
    )
    assert version is not None
    assert version.mcp_integrations == [str(local.id)]


@pytest.mark.anyio
async def test_mcp_integration_hint_mismatch_requires_a_mapping_choice(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A partial correlation-key match must block the pull and offer candidates."""
    other = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="zzz_other",
        name="Other",
    )
    slug_match = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear stdio",
        server_type="stdio",
    )
    source_mcp_id = uuid.uuid4()
    source_id = "qa-mcp-mismatch"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP mismatch"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        {
            # server_type http vs the local stdio row: not an exact match.
            **_mcp_fields(source_mcp_id, slug="linear_mcp", name="Linear"),
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="n" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    requirements = prepared.mcp_integration_mapping_requirements
    assert len(requirements) == 1
    requirement = requirements[0]
    assert requirement.source_mcp_integration_id == source_mcp_id
    assert requirement.reason == "unresolved"
    assert requirement.slug == "linear_mcp"
    # Slug-matched candidate leads the picker.
    assert [candidate.mcp_integration_id for candidate in requirement.candidates] == [
        slug_match.id,
        other.id,
    ]
    assert [affected.version for affected in requirement.affected_presets] == [None]
    assert [
        diagnostic.details["code"]
        for diagnostic in prepared.diagnostics
        if diagnostic.details
    ] == ["mcp_integration_mapping_required"]

    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is False
    assert (result.mcp_integration_mapping_requirements or [])[0] == requirement
    assert (
        await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_role.workspace_id,
                AgentPreset.slug == source_id,
            )
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize("legacy_manifest", [False, True])
async def test_mcp_integration_selection_applies_only_to_current_pull(
    session: AsyncSession,
    svc_role: Role,
    legacy_manifest: bool,
) -> None:
    """An explicit choice resolves one pull without creating durable state.

    Legacy manifests without hints also require a choice on every pull.
    """
    chosen = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="chosen_mcp",
        name="Chosen",
    )
    source_mcp_id = uuid.uuid4()
    source_id = "qa-mcp-selection"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP selection"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        {"mcp_integrations": [str(source_mcp_id)]}
        if legacy_manifest
        else _mcp_fields(source_mcp_id, slug="unmatched_mcp"),
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="o" * 40)
    assert diagnostics == []

    unresolved = await service._prepare_snapshot_for_import(snapshot)
    assert len(unresolved.mcp_integration_mapping_requirements) == 1
    if legacy_manifest:
        assert unresolved.mcp_integration_mapping_requirements[0].slug is None
        assert unresolved.mcp_integration_mapping_requirements[0].reason == (
            "unresolved"
        )

    mappings = {source_mcp_id: chosen.id}
    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_mcp_integration_mappings=mappings,
    )
    assert result.success is True, result.diagnostics

    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == source_id,
        )
    )
    assert preset is not None
    version = await session.scalar(
        select(AgentPresetVersion).where(
            AgentPresetVersion.preset_id == preset.id,
            AgentPresetVersion.version == 1,
        )
    )
    assert version is not None
    assert version.mcp_integrations == [str(chosen.id)]

    replayed = await service._prepare_snapshot_for_import(snapshot)
    assert len(replayed.mcp_integration_mapping_requirements) == 1
    assert replayed.mcp_integration_mapping_requirements[0].reason == "unresolved"


@pytest.mark.anyio
async def test_repeat_preview_after_applied_mcp_pull_shows_no_diffs(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An applied pull must preview clean: no phantom diffs from MCP metadata."""
    await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear",
    )
    source_mcp_id = uuid.uuid4()
    source_id = "qa-mcp-repeat-preview"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP repeat preview"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        {
            "model_name": "gpt-5.5",
            "model_provider": "openai",
            **_mcp_fields(source_mcp_id, slug="linear_mcp"),
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="x" * 40)
    assert diagnostics == []

    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.mcp_integration_mapping_requirements == []
    diffs = await service._resource_diffs_for_pull(
        prepared.snapshot, sync_schedules=False
    )
    assert diffs == [], [
        (diff.source_path, diff.change_type, diff.diff) for diff in diffs
    ]


@pytest.mark.anyio
async def test_mcp_integration_conflicting_meta_requires_choice_not_first_wins(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Conflicting identity hints for one source UUID must never pick a winner."""
    local_a = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear",
    )
    await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="github_mcp",
        name="GitHub",
    )
    # Reproduce the direct-ID fast path: the source UUID is already local and
    # the first hint matches it, but another version supplies a conflicting hint.
    source_mcp_id = local_a.id
    first_source_id = "qa-mcp-conflict-a"
    second_source_id = "qa-mcp-conflict-b"
    files = _combined_git_tree(
        _agent_preset_git_tree(
            source_id=first_source_id,
            slug=first_source_id,
            name="QA MCP conflict A",
        ),
        _agent_preset_git_tree(
            source_id=second_source_id,
            slug=second_source_id,
            name="QA MCP conflict B",
        ),
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{first_source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="linear_mcp"),
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{second_source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="github_mcp"),
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="w" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    requirements = prepared.mcp_integration_mapping_requirements
    assert len(requirements) == 1
    assert requirements[0].reason == "conflicting_metadata"
    for preset_source_id in (first_source_id, second_source_id):
        assert _mcp_entry_ids(
            prepared.snapshot.spec.agent_presets[preset_source_id].mcp_integrations
        ) == [str(source_mcp_id)]

    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_mcp_integration_mappings={source_mcp_id: local_a.id},
    )
    assert result.success is True, result.diagnostics

    replayed = await service._prepare_snapshot_for_import(snapshot)
    assert len(replayed.mcp_integration_mapping_requirements) == 1
    assert replayed.mcp_integration_mapping_requirements[0].reason == (
        "conflicting_metadata"
    )


@pytest.mark.anyio
async def test_mcp_integration_name_drift_preserves_exact_correlation(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Display-name drift does not conflict when correlation fields match."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Current Linear name",
    )
    source_mcp_id = uuid.uuid4()
    first_source_id = "qa-mcp-name-drift-a"
    second_source_id = "qa-mcp-name-drift-b"
    files = _combined_git_tree(
        _agent_preset_git_tree(
            source_id=first_source_id,
            slug=first_source_id,
            name="QA MCP name drift A",
        ),
        _agent_preset_git_tree(
            source_id=second_source_id,
            slug=second_source_id,
            name="QA MCP name drift B",
        ),
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{first_source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="linear_mcp", name="Linear"),
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{second_source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="linear_mcp", name="Linear renamed"),
    )

    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="n" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert prepared.mcp_integration_mapping_requirements == []
    for preset_source_id in (first_source_id, second_source_id):
        assert _mcp_entry_ids(
            prepared.snapshot.spec.agent_presets[preset_source_id].mcp_integrations
        ) == [str(local.id)]


@pytest.mark.anyio
async def test_mcp_integration_zero_local_integrations_blocks_without_candidates(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """With nothing to choose from, only a blocking diagnostic is emitted."""
    source_mcp_id = uuid.uuid4()
    source_id = "qa-mcp-empty"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP empty"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="linear_mcp"),
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="q" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.mcp_integration_mapping_requirements == []
    assert len(prepared.diagnostics) == 1
    diagnostic = prepared.diagnostics[0]
    assert diagnostic.error_type == "dependency"
    assert diagnostic.details is not None
    assert diagnostic.details["code"] == "mcp_integration_mapping_required"

    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is False


@pytest.mark.anyio
async def test_mcp_preview_allows_two_sources_selecting_the_same_target(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Source UUIDs may independently resolve to one local integration."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="shared_preview_mcp",
        name="Shared preview",
    )
    first_source_id = uuid.uuid4()
    second_source_id = uuid.uuid4()
    source_id = "qa-mcp-preview-conflict"
    files = _agent_preset_git_tree(
        source_id=source_id,
        slug=source_id,
        name="QA MCP preview conflict",
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        {
            "mcp_integrations": [
                str(first_source_id),
                str(second_source_id),
            ]
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="c" * 40)
    assert diagnostics == []
    requested = {
        first_source_id: local.id,
        second_source_id: local.id,
    }

    prepared = await service._prepare_snapshot_for_import(
        snapshot,
        requested_mcp_integration_mappings=requested,
    )
    assert prepared.diagnostics == []
    assert prepared.mcp_integration_mapping_requirements == []
    assert _mcp_entry_ids(
        prepared.snapshot.spec.agent_presets[source_id].mcp_integrations
    ) == [str(local.id), str(local.id)]

    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_mcp_integration_mappings=requested,
    )
    assert result.success is True, result.diagnostics


@pytest.mark.anyio
async def test_mcp_integration_refs_in_workflow_agent_args_are_correlated(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """``ai.agent`` raw args carry the same source UUIDs and must be rewritten."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear",
    )
    source_mcp_id = uuid.uuid4()
    preset_source_id = "qa-mcp-shared-preset"
    workflow_alias = "qa-mcp-shared-workflow"
    files = _combined_git_tree(
        _agent_preset_git_tree(
            source_id=preset_source_id,
            slug=preset_source_id,
            name="QA MCP shared preset",
        ),
        _workflow_agent_git_tree(
            source_id=workflow_alias,
            alias=workflow_alias,
            title="QA MCP shared workflow",
            action_ref="run_mcp_agent",
            action_args={
                "user_prompt": "Investigate the event.",
                "mcp_integrations": [str(source_mcp_id)],
            },
        ),
    )
    # The workflow ref reuses the preset's hint: source UUIDs are shared.
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{preset_source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="linear_mcp", name="Linear"),
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="u" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert prepared.mcp_integration_mapping_requirements == []
    prepared_args = (
        prepared.snapshot.spec.workflows[workflow_alias].definition.actions[0].args
    )
    assert prepared_args["mcp_integrations"] == [str(local.id)]

    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True, result.diagnostics
    imported_args = await _imported_workflow_action_args(
        session,
        workspace_id=svc_role.workspace_id,
        workflow_alias=workflow_alias,
        action_type="ai.agent",
    )
    assert imported_args["mcp_integrations"] == [str(local.id)]


@pytest.mark.anyio
async def test_workflow_only_local_mcp_id_resolves_directly(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A workflow-only live local UUID needs neither hints nor a choice."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="workflow_local_mcp",
        name="Workflow local",
    )
    workflow_alias = "qa-workflow-local-mcp"
    files = _workflow_agent_git_tree(
        source_id=workflow_alias,
        alias=workflow_alias,
        title="QA workflow local MCP",
        action_ref="run_local_mcp_agent",
        action_args={
            "user_prompt": "Investigate the event.",
            "mcp_integrations": [str(local.id)],
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="l" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert prepared.mcp_integration_mapping_requirements == []
    assert prepared.snapshot.spec.workflows[workflow_alias].definition.actions[0].args[
        "mcp_integrations"
    ] == [str(local.id)]
    with patch(
        "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
        AsyncMock(return_value=RegistryLock(origins={}, actions={})),
    ):
        result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics


@pytest.mark.anyio
async def test_mcp_integration_correlation_preserves_reference_order(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Rewriting must preserve each version's reference order."""
    first = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="zzz_last_slug",
        name="Z",
    )
    second = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="aaa_first_slug",
        name="A",
    )
    source_first = uuid.uuid4()
    source_second = uuid.uuid4()
    source_id = "qa-mcp-order"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP order"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        {
            "mcp_integrations": [str(source_first), str(source_second)],
            "mcp_integration_hints": {
                str(source_first): _mcp_hint(slug="zzz_last_slug"),
                str(source_second): _mcp_hint(slug="aaa_first_slug"),
            },
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="v" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert _mcp_entry_ids(
        prepared.snapshot.spec.agent_presets[source_id].mcp_integrations
    ) == [str(first.id), str(second.id)]


@pytest.mark.anyio
async def test_mcp_integration_unused_selection_reports_source_not_found(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A selection for a source absent from the snapshot must be reported."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear",
    )
    source_mcp_id = uuid.uuid4()
    absent_source_id = uuid.uuid4()
    source_id = "qa-mcp-unused"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP unused"
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
        _mcp_fields(source_mcp_id, slug="linear_mcp", name="Linear"),
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="w" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(
        snapshot,
        requested_mcp_integration_mappings={absent_source_id: local.id},
    )
    assert [
        diagnostic.details["code"]
        for diagnostic in prepared.diagnostics
        if diagnostic.details
    ] == ["mcp_integration_mapping_source_not_found"]


@pytest.mark.anyio
async def test_agent_preset_export_emits_mcp_hints(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Export keeps authoritative ids and publishes portable identity hints."""
    local = await _create_mcp_integration(
        session,
        workspace_id=svc_role.workspace_id,
        slug="linear_mcp",
        name="Linear",
    )
    source_id = "qa-mcp-export"
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA MCP export"
    )
    version_path = f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml"
    _patch_yaml_file(files, version_path, {"mcp_integrations": [str(local.id)]})
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="y" * 40)
    assert diagnostics == []
    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_mcp_integration_mappings={local.id: local.id},
    )
    assert result.success is True, result.diagnostics

    projection = await service.project_workspace(create_missing_mappings=False)
    exported = yaml.safe_load(projection.files[version_path])
    assert exported["mcp_integrations"] == [str(local.id)]
    assert exported["mcp_integration_hints"] == {
        str(local.id): {
            "slug": "linear_mcp",
            "server_type": "http",
            "auth_type": "OAUTH2",
            "name": "Linear",
        }
    }


def _untyped_catalog_preset_git_tree(
    *, source_id: str, catalog_id: str
) -> dict[str, str]:
    """Preset tree whose version has a catalog_id but no model tuple."""
    files = _agent_preset_git_tree(
        source_id=source_id, slug=source_id, name="QA untyped catalog"
    )
    version_path = f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml"
    version_spec = yaml.safe_load(files[version_path])
    version_spec["catalog_id"] = catalog_id
    files[version_path] = _yaml(version_spec)
    return files


@pytest.mark.anyio
async def test_workspace_sync_preserves_enabled_catalog_id_without_model_tuple(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """model_provider/model_name inherit defaults; an enabled UUID needs no tuple."""
    catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider="custom-model-provider",
        model_name="qa-untyped-catalog-model",
    )
    source_id = "qa-untyped-catalog-enabled"
    files = _untyped_catalog_preset_git_tree(
        source_id=source_id, catalog_id=str(catalog.id)
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="y" * 40)
    assert diagnostics == []

    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True, result.diagnostics
    assert result.diagnostics == []
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == source_id,
        )
    )
    assert preset is not None
    version = await session.scalar(
        select(AgentPresetVersion).where(AgentPresetVersion.preset_id == preset.id)
    )
    assert version is not None
    assert version.catalog_id == catalog.id


@pytest.mark.anyio
async def test_workspace_sync_rejects_non_local_catalog_id_without_model_tuple(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    source_catalog_id = uuid.uuid4()
    source_id = "qa-untyped-catalog-foreign"
    files = _untyped_catalog_preset_git_tree(
        source_id=source_id, catalog_id=str(source_catalog_id)
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="z" * 40)
    assert diagnostics == []

    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is False
    assert len(result.diagnostics) == 1
    assert "non-local" in result.diagnostics[0].message
    assert result.diagnostics[0].details == {
        "preset_slug": source_id,
        "catalog_id": str(source_catalog_id),
    }
    assert (
        await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_role.workspace_id,
                AgentPreset.slug == source_id,
            )
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize("resource_kind", ["preset", "workflow"])
async def test_workspace_sync_rejects_enabled_catalog_model_identity_mismatch(
    session: AsyncSession,
    svc_role: Role,
    resource_kind: str,
) -> None:
    local_catalog = await _enable_org_catalog(
        session,
        org_id=svc_role.organization_id,
        model_provider="local-provider",
        model_name="local-model",
    )
    source_id = f"qa-{resource_kind}-catalog-mismatch"
    if resource_kind == "preset":
        files = _agent_preset_git_tree(
            source_id=source_id,
            slug=source_id,
            name="QA catalog mismatch preset",
        )
        _patch_yaml_file(
            files,
            f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml",
            {
                "catalog_id": str(local_catalog.id),
                "model_provider": "manifest-provider",
                "model_name": "manifest-model",
                "base_url": "https://edited-manifest.example.com/v1",
            },
        )
    else:
        files = _workflow_agent_git_tree(
            source_id=source_id,
            alias=source_id,
            title="QA catalog mismatch workflow",
            action_ref="run_mismatched_agent",
            action_args={
                "user_prompt": "Investigate the event.",
                "catalog_id": str(local_catalog.id),
                "model_provider": "manifest-provider",
                "model_name": "manifest-model",
                "base_url": "https://edited-manifest.example.com/v1",
            },
        )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="w" * 40)
    assert diagnostics == []

    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is False
    mismatch_diagnostics = [
        diagnostic
        for diagnostic in result.diagnostics
        if diagnostic.details.get("code") == "catalog_model_identity_mismatch"
    ]
    assert len(mismatch_diagnostics) == 1
    details = mismatch_diagnostics[0].details
    assert details["catalog_id"] == str(local_catalog.id)
    assert details["manifest_model"] == {
        "model_provider": "manifest-provider",
        "model_name": "manifest-model",
    }
    assert details["local_model"] == {
        "model_provider": "local-provider",
        "model_name": "local-model",
    }
    assert (
        await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_role.workspace_id,
                AgentPreset.slug == source_id,
            )
        )
        is None
    )
    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == source_id,
            )
        )
        is None
    )


@pytest.mark.anyio
async def test_workspace_sync_preserves_matching_enabled_catalog_identity_and_urls(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    model_provider = "custom-model-provider"
    model_name = "qa-enabled-matching-model"
    candidates = await _enable_duplicate_catalog_candidates(
        session,
        org_id=svc_role.organization_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    selected_catalog = candidates[1]
    preset_source_id = "qa-enabled-matching-preset"
    workflow_source_id = "qa-enabled-matching-workflow"
    preset_base_url = "https://same-deployment-preset.example.com/v1"
    flat_base_url = "https://same-deployment-flat.example.com/v1"
    nested_base_url = "https://same-deployment-nested.example.com/v1"
    files = _combined_git_tree(
        _agent_preset_git_tree(
            source_id=preset_source_id,
            slug=preset_source_id,
            name="QA enabled matching preset",
        ),
        _workflow_agent_git_tree(
            source_id=workflow_source_id,
            alias=workflow_source_id,
            title="QA enabled matching workflow",
            action_ref="run_enabled_agent",
            action_args={
                "user_prompt": "Investigate the event.",
                "model_provider": model_provider,
                "model_name": model_name,
                "catalog_id": str(selected_catalog.id),
                "base_url": flat_base_url,
                "model": {
                    "model_provider": model_provider,
                    "model_name": model_name,
                    "catalog_id": str(selected_catalog.id),
                    "base_url": nested_base_url,
                },
            },
        ),
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{preset_source_id}/preset.yml",
        {
            "catalog_id": str(selected_catalog.id),
            "model_provider": model_provider,
            "model_name": model_name,
            "base_url": preset_base_url,
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="x" * 40)
    assert diagnostics == []

    prepared = await service._prepare_snapshot_for_import(snapshot)

    assert prepared.diagnostics == []
    assert prepared.catalog_mapping_requirements == []
    prepared_version = prepared.snapshot.spec.agent_presets[preset_source_id]
    assert prepared_version.catalog_id == selected_catalog.id
    assert prepared_version.base_url == preset_base_url
    prepared_args = (
        prepared.snapshot.spec.workflows[workflow_source_id].definition.actions[0].args
    )
    assert prepared_args["catalog_id"] == str(selected_catalog.id)
    assert prepared_args["base_url"] == flat_base_url
    prepared_model = prepared_args["model"]
    assert isinstance(prepared_model, dict)
    assert prepared_model["catalog_id"] == str(selected_catalog.id)
    assert prepared_model["base_url"] == nested_base_url


@pytest.mark.anyio
async def test_workspace_sync_detects_catalog_identity_conflict_across_resources(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    source_catalog_id = uuid.uuid4()
    preset_source_id = "qa-conflicting-catalog-preset"
    workflow_source_id = "qa-conflicting-catalog-workflow"
    files = _combined_git_tree(
        _agent_preset_git_tree(
            source_id=preset_source_id,
            slug=preset_source_id,
            name="QA conflicting catalog preset",
        ),
        _workflow_agent_git_tree(
            source_id=workflow_source_id,
            alias=workflow_source_id,
            title="QA conflicting catalog workflow",
            action_ref="run_conflicting_agent",
            action_args={
                "user_prompt": "Investigate the event.",
                "catalog_id": str(source_catalog_id),
                "model_provider": "workflow-provider",
                "model_name": "workflow-model",
            },
        ),
    )
    _patch_yaml_file(
        files,
        f"{AGENT_PRESET_ROOT}/{preset_source_id}/preset.yml",
        {
            "catalog_id": str(source_catalog_id),
            "model_provider": "preset-provider",
            "model_name": "preset-model",
        },
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="z" * 40)
    assert diagnostics == []

    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is False
    assert [diagnostic.details.get("code") for diagnostic in result.diagnostics] == [
        "catalog_model_identity_conflict"
    ]
    assert (
        await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_role.workspace_id,
                AgentPreset.slug == preset_source_id,
            )
        )
        is None
    )
    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == svc_role.workspace_id,
                Workflow.alias == workflow_source_id,
            )
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("dry_run", "create_disabled_match"),
    [(False, False), (False, True), (True, False)],
)
async def test_agent_preset_sync_reports_unavailable_catalog_model_before_writes(
    session: AsyncSession,
    svc_role: Role,
    *,
    dry_run: bool,
    create_disabled_match: bool,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    if create_disabled_match:
        session.add(
            AgentCatalog(
                id=uuid.uuid4(),
                organization_id=svc_role.organization_id,
                model_provider="custom-model-provider",
                model_name="qa-unavailable-model",
            )
        )
        await session.flush()

    files = _agent_preset_git_tree(
        source_id="qa-unavailable-catalog",
        slug="qa-unavailable-catalog",
        name="QA unavailable catalog",
    )
    preset_path = f"{AGENT_PRESET_ROOT}/qa-unavailable-catalog/preset.yml"
    _patch_yaml_file(
        files,
        preset_path,
        {
            "catalog_id": str(uuid.uuid4()),
            "model_provider": "custom-model-provider",
            "model_name": "qa-unavailable-model",
        },
    )
    transport = AsyncMock(
        read_files=AsyncMock(
            return_value=VcsTreeSnapshot(
                commit_sha="n" * 40,
                tree_sha="preview-tree",
                files=files,
            )
        )
    )
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(
            host="github.com",
            org="TracecatHQ",
            repo="git-sync-catalog-preview-qa",
        )
    )

    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        result = await service.pull(
            options=PullOptions(commit_sha="n" * 40, dry_run=dry_run)
        )

    assert result.success is False
    assert result.message == "Import failed: 1 validation error(s) found"
    assert len(result.diagnostics) == 1
    diagnostic = result.diagnostics[0]
    assert diagnostic.error_type == "dependency"
    assert diagnostic.workflow_path == preset_path
    assert "no matching enabled model" in diagnostic.message
    assert "qa-unavailable-model" in diagnostic.message
    assert (
        await session.scalar(
            select(AgentPreset).where(
                AgentPreset.workspace_id == svc_role.workspace_id,
                AgentPreset.slug == "qa-unavailable-catalog",
            )
        )
        is None
    )


@pytest.mark.anyio
async def test_case_tag_import_allows_in_batch_name_swap(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    tag_a = CaseTag(
        workspace_id=svc_role.workspace_id,
        ref="tag-a",
        name="Alpha",
        color="#101010",
    )
    tag_b = CaseTag(
        workspace_id=svc_role.workspace_id,
        ref="tag-b",
        name="Beta",
        color="#202020",
    )
    session.add_all([tag_a, tag_b])
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_TAG_ROOT}/tag-a.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "tag-a",
                "name": "Beta",
                "color": "#303030",
            }
        ),
        f"{CASE_TAG_ROOT}/tag-b.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "tag-b",
                "name": "Alpha",
                "color": "#404040",
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="m" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(tag_a)
    await session.refresh(tag_b)
    assert tag_a.name == "Beta"
    assert tag_a.color == "#303030"
    assert tag_b.name == "Alpha"
    assert tag_b.color == "#404040"


@pytest.mark.anyio
async def test_case_tag_import_allows_mapped_ref_swap(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    tag_a = CaseTag(
        workspace_id=svc_role.workspace_id,
        ref="tag-b",
        name="Alpha",
        color="#101010",
    )
    tag_b = CaseTag(
        workspace_id=svc_role.workspace_id,
        ref="tag-a",
        name="Beta",
        color="#202020",
    )
    session.add_all([tag_a, tag_b])
    await session.flush()
    session.add_all(
        [
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.CASE_TAG.value,
                source_id="tag-a",
                source_path=f"{CASE_TAG_ROOT}/tag-a.yml",
                local_id=tag_a.id,
            ),
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.CASE_TAG.value,
                source_id="tag-b",
                source_path=f"{CASE_TAG_ROOT}/tag-b.yml",
                local_id=tag_b.id,
            ),
        ]
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_TAG_ROOT}/tag-a.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "tag-a",
                "name": "Alpha",
                "color": "#303030",
            }
        ),
        f"{CASE_TAG_ROOT}/tag-b.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "tag-b",
                "name": "Beta",
                "color": "#404040",
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="r" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(tag_a)
    await session.refresh(tag_b)
    assert tag_a.ref == "tag-a"
    assert tag_a.color == "#303030"
    assert tag_b.ref == "tag-b"
    assert tag_b.color == "#404040"


@pytest.mark.anyio
async def test_case_tag_import_reuses_source_id_mapping_after_local_rename(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    tag = CaseTag(
        workspace_id=svc_role.workspace_id,
        name="Renamed Alert",
        ref="renamed-alert",
        color="#202020",
    )
    session.add(tag)
    await session.flush()
    session.add(
        WorkspaceSyncResourceMapping(
            workspace_id=svc_role.workspace_id,
            provider=VcsProvider.GITHUB.value,
            resource_type=SyncResourceType.CASE_TAG.value,
            source_id="qa-alert",
            source_path=f"{CASE_TAG_ROOT}/qa-alert.yml",
            local_id=tag.id,
        )
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_TAG_ROOT}/qa-alert.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "qa-alert",
                "name": "Original Alert",
                "color": "#303030",
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="c" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(tag)
    tags = list(
        (
            await session.scalars(
                select(CaseTag).where(CaseTag.workspace_id == svc_role.workspace_id)
            )
        ).all()
    )
    assert len(tags) == 1
    assert tag.name == "Original Alert"
    assert tag.ref == "qa-alert"
    assert tag.color == "#303030"


@pytest.mark.anyio
async def test_workflow_case_trigger_tag_filters_project_case_tag_source_ids(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    tag = CaseTag(
        workspace_id=svc_role.workspace_id,
        name="Renamed Alert",
        ref="renamed-alert",
        color="#202020",
    )
    session.add(tag)
    await session.flush()
    session.add(
        WorkspaceSyncResourceMapping(
            workspace_id=svc_role.workspace_id,
            provider=VcsProvider.GITHUB.value,
            resource_type=SyncResourceType.CASE_TAG.value,
            source_id="qa-alert",
            source_path=f"{CASE_TAG_ROOT}/qa-alert.yml",
            local_id=tag.id,
        )
    )
    await session.flush()
    spec = WorkflowResourceSpec.model_validate(
        _workflow_spec(
            source_id="qa-workflow",
            title="qa-workflow",
            alias="qa-workflow",
            folder_path="QA/Workflows",
            actions=[
                {
                    "ref": "reshape",
                    "action": "core.transform.reshape",
                    "args": {"value": "${{ TRIGGER.value }}"},
                }
            ],
            case_trigger=True,
        )
    )
    assert spec.case_trigger is not None
    local_ref_spec = spec.model_copy(
        update={
            "case_trigger": spec.case_trigger.model_copy(
                update={"tag_filters": ["renamed-alert"]}
            )
        }
    )

    rewritten = await WorkspaceSyncService(
        session=session,
        role=svc_role,
    )._workflow_specs_with_case_tag_source_ids({"qa-workflow": local_ref_spec})

    rewritten_trigger = rewritten["qa-workflow"].case_trigger
    assert rewritten_trigger is not None
    assert rewritten_trigger.tag_filters == ["qa-alert"]


@pytest.mark.anyio
async def test_case_dropdown_import_reuses_source_id_mapping_after_local_rename(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    dropdown = CaseDropdownDefinition(
        workspace_id=svc_role.workspace_id,
        name="Renamed Reason",
        ref="renamed_reason",
        is_ordered=False,
        icon_name=None,
        position=7,
        required_on_closure=False,
    )
    session.add(dropdown)
    await session.flush()
    session.add_all(
        [
            CaseDropdownOption(
                definition_id=dropdown.id,
                ref="old",
                label="Old",
                position=0,
            ),
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.CASE_DROPDOWN.value,
                source_id="qa_resolution_reason",
                source_path=f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml",
                local_id=dropdown.id,
            ),
        ]
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml": _yaml(
            {
                "version": 1,
                "type": "case_dropdown",
                "id": "qa_resolution_reason",
                "name": "Resolution Reason",
                "is_ordered": True,
                "icon_name": "shield-alert",
                "position": 2,
                "required_on_closure": True,
                "options": [
                    {
                        "ref": "false_positive",
                        "label": "False positive",
                        "position": 0,
                        "color": "#303030",
                    }
                ],
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="d" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(dropdown, ["options"])
    definitions = list(
        (
            await session.scalars(
                select(CaseDropdownDefinition).where(
                    CaseDropdownDefinition.workspace_id == svc_role.workspace_id
                )
            )
        ).all()
    )
    assert len(definitions) == 1
    assert dropdown.name == "Resolution Reason"
    assert dropdown.ref == "qa_resolution_reason"
    assert dropdown.is_ordered is True
    assert dropdown.icon_name == "shield-alert"
    assert dropdown.position == 2
    assert dropdown.required_on_closure is True
    assert [(option.ref, option.label) for option in dropdown.options] == [
        ("false_positive", "False positive")
    ]


@pytest.mark.anyio
async def test_variable_import_allows_in_batch_name_swap(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    variable_a = WorkspaceVariable(
        workspace_id=svc_role.workspace_id,
        name="Alpha",
        environment="default",
        values={"value": "a"},
    )
    variable_b = WorkspaceVariable(
        workspace_id=svc_role.workspace_id,
        name="Beta",
        environment="default",
        values={"value": "b"},
    )
    session.add_all([variable_a, variable_b])
    await session.flush()
    session.add_all(
        [
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.VARIABLE.value,
                source_id="default/alpha",
                source_path=f"{VARIABLE_ROOT}/default/alpha.yml",
                local_id=variable_a.id,
            ),
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.VARIABLE.value,
                source_id="default/beta",
                source_path=f"{VARIABLE_ROOT}/default/beta.yml",
                local_id=variable_b.id,
            ),
        ]
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{VARIABLE_ROOT}/default/alpha.yml": _yaml(
            {
                "version": 1,
                "type": "variable",
                "id": "default/alpha",
                "name": "Beta",
                "environment": "default",
                "keys": ["value"],
            }
        ),
        f"{VARIABLE_ROOT}/default/beta.yml": _yaml(
            {
                "version": 1,
                "type": "variable",
                "id": "default/beta",
                "name": "Alpha",
                "environment": "default",
                "keys": ["value"],
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="w" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(variable_a)
    await session.refresh(variable_b)
    assert variable_a.name == "Beta"
    assert variable_a.values == {"value": "a"}
    assert variable_b.name == "Alpha"
    assert variable_b.values == {"value": "b"}


@pytest.mark.anyio
async def test_secret_metadata_import_allows_in_batch_name_swap(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    secret_service = SecretsService(session=session, role=svc_role)
    secret_a = Secret(
        workspace_id=svc_role.workspace_id,
        name="Alpha",
        environment="default",
        encrypted_keys=secret_service.encrypt_keys(
            [SecretKeyValue(key="TOKEN", value=SecretStr("a"))]
        ),
    )
    secret_b = Secret(
        workspace_id=svc_role.workspace_id,
        name="Beta",
        environment="default",
        encrypted_keys=secret_service.encrypt_keys(
            [SecretKeyValue(key="TOKEN", value=SecretStr("b"))]
        ),
    )
    session.add_all([secret_a, secret_b])
    await session.flush()
    session.add_all(
        [
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.SECRET_METADATA.value,
                source_id="default/alpha",
                source_path=f"{SECRET_METADATA_ROOT}/default/alpha.yml",
                local_id=secret_a.id,
            ),
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.SECRET_METADATA.value,
                source_id="default/beta",
                source_path=f"{SECRET_METADATA_ROOT}/default/beta.yml",
                local_id=secret_b.id,
            ),
        ]
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{SECRET_METADATA_ROOT}/default/alpha.yml": _yaml(
            {
                "version": 1,
                "type": "secret_metadata",
                "id": "default/alpha",
                "name": "Beta",
                "environment": "default",
                "keys": ["TOKEN"],
            }
        ),
        f"{SECRET_METADATA_ROOT}/default/beta.yml": _yaml(
            {
                "version": 1,
                "type": "secret_metadata",
                "id": "default/beta",
                "name": "Alpha",
                "environment": "default",
                "keys": ["TOKEN"],
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="s" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(secret_a)
    await session.refresh(secret_b)
    assert secret_a.name == "Beta"
    assert secret_b.name == "Alpha"
    decrypted_a = {
        key_value.key: key_value.value.get_secret_value()
        for key_value in secret_service.decrypt_keys(secret_a.encrypted_keys)
    }
    decrypted_b = {
        key_value.key: key_value.value.get_secret_value()
        for key_value in secret_service.decrypt_keys(secret_b.encrypted_keys)
    }
    assert decrypted_a == {"TOKEN": "a"}
    assert decrypted_b == {"TOKEN": "b"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("spec_name", "spec_keys", "match"),
    [
        ("vendor_api", ["OTHER"], "keys and type"),
        ("vendor-api", ["TOKEN"], "snake_case"),
    ],
)
async def test_secret_metadata_import_rejects_invalid_external_reference_spec(
    session: AsyncSession,
    svc_role: Role,
    spec_name: str,
    spec_keys: list[str],
    match: str,
) -> None:
    assert svc_role.organization_id is not None
    assert svc_role.workspace_id is not None
    secret_service = SecretsService(session=session, role=svc_role)
    store = OrganizationSecretStore(
        organization_id=svc_role.organization_id,
        name="prod",
        provider="aws_secrets_manager",
        config={
            "provider": "aws_secrets_manager",
            "role_arn": "arn:aws:iam::123456789012:role/reader",
            "region": "us-east-1",
            "external_id": "external-id",
        },
    )
    session.add(store)
    await session.flush()
    session.add(
        WorkspaceSecretStoreAuthorization(
            organization_id=svc_role.organization_id,
            workspace_id=svc_role.workspace_id,
            store_id=store.id,
        )
    )
    await session.flush()
    secret = Secret(
        workspace_id=svc_role.workspace_id,
        name="vendor_api",
        environment="default",
        source=SecretSource.AWS_SECRETS_MANAGER,
        store_id=store.id,
        encrypted_keys=secret_service.encrypt_keys([]),
        remote_reference="arn:aws:secretsmanager:us-east-1:123456789012:secret:app-AbCdEf",
        remote_key_mapping={"mode": "whole_string", "keys": ["TOKEN"]},
    )
    session.add(secret)
    await session.flush()
    session.add(
        WorkspaceSyncResourceMapping(
            workspace_id=svc_role.workspace_id,
            provider=VcsProvider.GITHUB.value,
            resource_type=SyncResourceType.SECRET_METADATA.value,
            source_id="default/vendor_api",
            source_path=f"{SECRET_METADATA_ROOT}/default/vendor_api.yml",
            local_id=secret.id,
        )
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{SECRET_METADATA_ROOT}/default/vendor_api.yml": _yaml(
            {
                "version": 1,
                "type": "secret_metadata",
                "id": "default/vendor_api",
                "name": spec_name,
                "environment": "default",
                "keys": spec_keys,
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="s" * 40)
    assert diagnostics == []

    with pytest.raises(ValueError, match=match):
        await WorkspaceResourceImportService(
            session=session,
            role=svc_role,
        ).import_non_workflow_resources(snapshot.spec)


_AWS_SECRET_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:app-AbCdEf"
_AWS_WHOLE_STRING_MAPPING = {"mode": "whole_string", "keys": ["TOKEN"], "fields": []}


async def _aws_store(
    session: AsyncSession,
    role: Role,
    *,
    all_workspaces: bool = False,
    authorize: bool = True,
    name: str = "prod",
    region: str = "us-east-1",
    enabled: bool = True,
    role_arn: str | None = "arn:aws:iam::123456789012:role/reader",
) -> OrganizationSecretStore:
    assert role.organization_id is not None
    assert role.workspace_id is not None
    store = OrganizationSecretStore(
        organization_id=role.organization_id,
        name=name,
        provider="aws_secrets_manager",
        config={
            "provider": "aws_secrets_manager",
            "role_arn": role_arn,
            "region": region,
            "external_id": "external-id",
        },
        all_workspaces=all_workspaces,
        enabled=enabled,
    )
    session.add(store)
    await session.flush()
    if authorize:
        session.add(
            WorkspaceSecretStoreAuthorization(
                organization_id=role.organization_id,
                workspace_id=role.workspace_id,
                store_id=store.id,
            )
        )
        await session.flush()
    return store


@pytest.fixture
def external_secret_stores_entitled(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    entitlement = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "tracecat.workspace_sync.adapters.secret_metadata.check_entitlement",
        entitlement,
    )
    return entitlement


def _aws_secret_spec(**overrides: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "type": "secret_metadata",
        "id": "default/vendor_api",
        "name": "vendor_api",
        "environment": "default",
        "keys": ["TOKEN"],
        "source": "aws_secrets_manager",
        "store": "prod",
        "remote_reference": _AWS_SECRET_ARN,
        "key_mapping": {"mode": "whole_string", "keys": ["TOKEN"]},
        **overrides,
    }


async def _import_secret_spec(
    session: AsyncSession, role: Role, spec: dict[str, Any]
) -> None:
    service = WorkspaceSyncService(session=session, role=role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{SECRET_METADATA_ROOT}/default/vendor_api.yml": _yaml(spec),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="s" * 40)
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=role,
    ).import_non_workflow_resources(snapshot.spec)


@pytest.mark.anyio
async def test_secret_metadata_projects_external_reference_without_values(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    store = await _aws_store(session, svc_role)
    secret_service = SecretsService(session=session, role=svc_role)
    session.add(
        Secret(
            workspace_id=svc_role.workspace_id,
            name="vendor_api",
            environment="default",
            source=SecretSource.AWS_SECRETS_MANAGER,
            store_id=store.id,
            encrypted_keys=secret_service.encrypt_keys([]),
            remote_reference=_AWS_SECRET_ARN,
            remote_key_mapping=_AWS_WHOLE_STRING_MAPPING,
        )
    )
    await session.flush()

    projection = await SECRET_METADATA_RESOURCE_ADAPTER.project(
        WorkspaceSyncService(session=session, role=svc_role)
    )

    [spec] = projection.specs.values()
    assert spec.model_dump(mode="json", exclude_none=True) == {
        "version": 1,
        "type": "secret_metadata",
        "id": "default/vendor_api",
        "name": "vendor_api",
        "environment": "default",
        "secret_type": "custom",
        "keys": ["TOKEN"],
        "tags": [],
        "source": "aws_secrets_manager",
        "store": "prod",
        "remote_reference": _AWS_SECRET_ARN,
        "key_mapping": _AWS_WHOLE_STRING_MAPPING,
    }


@pytest.mark.anyio
async def test_secret_metadata_import_recreates_external_reference(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
) -> None:
    store = await _aws_store(session, svc_role, all_workspaces=True, authorize=False)

    await _import_secret_spec(session, svc_role, _aws_secret_spec())

    secret = await session.scalar(
        select(Secret).where(
            Secret.workspace_id == svc_role.workspace_id,
            Secret.name == "vendor_api",
        )
    )
    assert secret is not None
    assert secret.source == SecretSource.AWS_SECRETS_MANAGER
    assert secret.store_id == store.id
    assert secret.remote_reference == _AWS_SECRET_ARN
    assert secret.remote_key_mapping == _AWS_WHOLE_STRING_MAPPING
    assert (
        SecretsService(session=session, role=svc_role).decrypt_keys(
            secret.encrypted_keys
        )
        == []
    )
    grant = await session.scalar(
        select(WorkspaceSecretStoreAuthorization).where(
            WorkspaceSecretStoreAuthorization.workspace_id == svc_role.workspace_id,
            WorkspaceSecretStoreAuthorization.store_id == store.id,
        )
    )
    assert grant is not None


@pytest.mark.anyio
async def test_secret_metadata_import_updates_external_reference(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
) -> None:
    store = await _aws_store(session, svc_role)
    secret_service = SecretsService(session=session, role=svc_role)
    secret = Secret(
        workspace_id=svc_role.workspace_id,
        name="vendor_api",
        environment="default",
        source=SecretSource.AWS_SECRETS_MANAGER,
        store_id=store.id,
        encrypted_keys=secret_service.encrypt_keys([]),
        remote_reference="prod/old",
        remote_key_mapping=_AWS_WHOLE_STRING_MAPPING,
    )
    session.add(secret)
    await session.flush()
    json_mapping = {"mode": "json", "fields": [{"key": "PASSWORD", "field": "pw"}]}

    await _import_secret_spec(
        session,
        svc_role,
        _aws_secret_spec(keys=["PASSWORD"], key_mapping=json_mapping),
    )

    await session.refresh(secret)
    assert secret.remote_reference == _AWS_SECRET_ARN
    assert secret.remote_key_mapping == {**json_mapping, "keys": []}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("store_kwargs", "overrides", "match"),
    [
        (
            {},
            {
                "remote_reference": (
                    "arn:aws:secretsmanager:us-west-2:123456789012:secret:app-AbCdEf"
                )
            },
            "region",
        ),
    ],
)
async def test_secret_metadata_import_rejects_unusable_external_reference(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
    store_kwargs: dict[str, Any],
    overrides: dict[str, Any],
    match: str,
) -> None:
    await _aws_store(session, svc_role, **store_kwargs)

    with pytest.raises(ValueError, match=match):
        await _import_secret_spec(session, svc_role, _aws_secret_spec(**overrides))


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("store_kwargs", "overrides"),
    [
        ({"authorize": False}, {}),
        ({}, {"store": "missing"}),
        ({}, {"store": None}),
    ],
)
async def test_secret_metadata_import_leaves_reference_unlinked_without_matching_store(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
    store_kwargs: dict[str, Any],
    overrides: dict[str, Any],
) -> None:
    await _aws_store(session, svc_role, **store_kwargs)

    await _import_secret_spec(session, svc_role, _aws_secret_spec(**overrides))

    secret = await session.scalar(
        select(Secret).where(
            Secret.workspace_id == svc_role.workspace_id,
            Secret.name == "vendor_api",
        )
    )
    assert secret is not None
    assert secret.source == SecretSource.AWS_SECRETS_MANAGER
    assert secret.store_id is None
    assert secret.remote_reference == _AWS_SECRET_ARN
    assert secret.remote_key_mapping == _AWS_WHOLE_STRING_MAPPING
    assert (
        SecretsService(session=session, role=svc_role).decrypt_keys(
            secret.encrypted_keys
        )
        == []
    )
    await session.refresh(secret, ["store"])
    with pytest.raises(TracecatCredentialsError, match="missing its store"):
        build_external_secret_reference(secret)


@pytest.mark.anyio
async def test_secret_metadata_unlinked_reference_can_be_linked_manually(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
) -> None:
    store = await _aws_store(session, svc_role)
    await _import_secret_spec(session, svc_role, _aws_secret_spec(store="missing"))
    secret = await session.scalar(
        select(Secret).where(
            Secret.workspace_id == svc_role.workspace_id,
            Secret.name == "vendor_api",
        )
    )
    assert secret is not None and secret.store_id is None

    await SecretReferencesService(
        session=session, role=svc_role
    ).update_aws_secret_reference(secret, AwsSecretReferenceUpdate(store_id=store.id))
    await session.refresh(secret, ["store"])

    assert secret.store_id == store.id
    assert build_external_secret_reference(secret).store_id == store.id

    # A later pull that still names the missing store keeps the manual link.
    await _import_secret_spec(
        session,
        svc_role,
        _aws_secret_spec(store="missing", remote_reference="prod/other"),
    )
    await session.refresh(secret)
    assert secret.store_id == store.id
    assert secret.remote_reference == _AWS_SECRET_ARN


@pytest.mark.anyio
async def test_secret_metadata_projects_unlinked_reference_without_store(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    secret_service = SecretsService(session=session, role=svc_role)
    session.add(
        Secret(
            workspace_id=svc_role.workspace_id,
            name="vendor_api",
            environment="default",
            source=SecretSource.AWS_SECRETS_MANAGER,
            encrypted_keys=secret_service.encrypt_keys([]),
            remote_reference=_AWS_SECRET_ARN,
            remote_key_mapping=_AWS_WHOLE_STRING_MAPPING,
        )
    )
    await session.flush()

    projection = await SECRET_METADATA_RESOURCE_ADAPTER.project(
        WorkspaceSyncService(session=session, role=svc_role)
    )

    [spec] = projection.specs.values()
    dumped = spec.model_dump(mode="json", exclude_none=True)
    assert "store" not in dumped
    assert dumped["source"] == "aws_secrets_manager"
    assert dumped["remote_reference"] == _AWS_SECRET_ARN


@pytest.fixture
def store_mapping_entitled(
    monkeypatch: pytest.MonkeyPatch, external_secret_stores_entitled: AsyncMock
) -> None:
    monkeypatch.setattr(
        WorkspaceSyncService, "has_entitlement", AsyncMock(return_value=True)
    )


async def _secret_snapshot(
    service: WorkspaceSyncService, *names: str, store: str = "missing"
) -> WorkspaceRemoteSnapshot:
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for name in names:
        files[f"{SECRET_METADATA_ROOT}/default/{name}.yml"] = _yaml(
            _aws_secret_spec(id=f"default/{name}", name=name, store=store)
        )
    snapshot, diagnostics = await service.parse_files(files, commit_sha="m" * 40)
    assert diagnostics == []
    return snapshot


async def _workspace_secret(session: AsyncSession, role: Role, name: str) -> Secret:
    secret = await session.scalar(
        select(Secret).where(
            Secret.workspace_id == role.workspace_id, Secret.name == name
        )
    )
    assert secret is not None
    return secret


@pytest.mark.anyio
async def test_secret_store_mapping_reports_unmatched_store_without_blocking(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    await _aws_store(session, svc_role, name="unauthorized", authorize=False)
    available = await _aws_store(session, svc_role, name="available")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(
        service, "vendor_api", "vendor_app", store="unauthorized"
    )

    prepared = await service._prepare_snapshot_for_import(snapshot)

    assert prepared.diagnostics == []
    [requirement] = prepared.secret_store_mapping_requirements
    assert requirement.source_store == "unauthorized"
    assert requirement.reason == "unresolved"
    assert [c.store_id for c in requirement.candidates] == [available.id]
    assert [a.secret_name for a in requirement.affected_secrets] == [
        "vendor_api",
        "vendor_app",
    ]

    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics
    for name in ("vendor_api", "vendor_app"):
        assert (await _workspace_secret(session, svc_role, name)).store_id is None


@pytest.mark.anyio
async def test_secret_store_mapping_links_every_secret_using_the_name(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    chosen = await _aws_store(session, svc_role, name="chosen")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api", "vendor_app")

    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_secret_store_mappings={"missing": chosen.id},
    )

    assert result.success is True, result.diagnostics
    for name in ("vendor_api", "vendor_app"):
        secret = await _workspace_secret(session, svc_role, name)
        assert secret.store_id == chosen.id
        assert secret.remote_reference == _AWS_SECRET_ARN
    # Linked secrets no longer need a choice on the next pull.
    replayed = await service._prepare_snapshot_for_import(snapshot)
    assert replayed.secret_store_mapping_requirements == []
    assert replayed.diagnostics == []
    # The preview compares against the linked store, so it shows no change.
    assert {spec.store for spec in replayed.snapshot.spec.secret_metadata.values()} == {
        "chosen"
    }


@pytest.mark.anyio
async def test_secret_store_mapping_rejects_unauthorized_choice(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    unauthorized = await _aws_store(
        session, svc_role, name="unauthorized", authorize=False
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")

    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_secret_store_mappings={"missing": unauthorized.id},
    )

    assert result.success is False
    assert [d.details["code"] for d in result.diagnostics] == [
        "secret_store_mapping_invalid"
    ]
    [requirement] = result.secret_store_mapping_requirements or []
    assert requirement.reason == "invalid_selection"
    assert (
        await session.scalar(
            select(Secret).where(Secret.workspace_id == svc_role.workspace_id)
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mappings", "code"),
    [
        ({"missing": None}, "secret_store_reference_invalid"),
        ({"other": None}, "secret_store_mapping_source_not_found"),
    ],
)
async def test_secret_store_mapping_rejects_unusable_choice(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
    mappings: dict[str, None],
    code: str,
) -> None:
    west = await _aws_store(session, svc_role, name="west", region="us-west-2")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")

    prepared = await service._prepare_snapshot_for_import(
        snapshot,
        requested_secret_store_mappings=dict.fromkeys(mappings, west.id),
    )

    assert code in [d.details["code"] for d in prepared.diagnostics]


@pytest.mark.anyio
async def test_secret_store_mapping_keeps_picker_for_incompatible_choice(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    west = await _aws_store(session, svc_role, name="west", region="us-west-2")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")

    prepared = await service._prepare_snapshot_for_import(
        snapshot, requested_secret_store_mappings={"missing": west.id}
    )

    [requirement] = prepared.secret_store_mapping_requirements
    assert requirement.source_store == "missing"
    assert requirement.reason == "invalid_selection"
    assert "'west'" in requirement.message
    assert [c.store_id for c in requirement.candidates] == [west.id]
    assert [a.secret_name for a in requirement.affected_secrets] == ["vendor_api"]


@pytest.mark.anyio
async def test_secret_store_mapping_preview_requires_external_secret_stores_entitlement(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def has_entitlement(_self: object, entitlement: Entitlement) -> bool:
        return entitlement != Entitlement.EXTERNAL_SECRET_STORES

    monkeypatch.setattr(WorkspaceSyncService, "has_entitlement", has_entitlement)
    await _aws_store(session, svc_role, name="missing")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")

    prepared = await service._prepare_snapshot_for_import(snapshot)

    assert [d.details["code"] for d in prepared.diagnostics] == ["entitlement_required"]
    assert prepared.diagnostics[0].details["entitlement"] == (
        Entitlement.EXTERNAL_SECRET_STORES.value
    )


_AWS_WEST_SECRET_ARN = "arn:aws:secretsmanager:us-west-2:123456789012:secret:app-AbCdEf"


async def _secret_specs_snapshot(
    service: WorkspaceSyncService, *specs: dict[str, Any]
) -> WorkspaceRemoteSnapshot:
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for spec in specs:
        files[f"{SECRET_METADATA_ROOT}/{spec['id']}.yml"] = _yaml(spec)
    snapshot, diagnostics = await service.parse_files(files, commit_sha="n" * 40)
    assert diagnostics == []
    return snapshot


@pytest.mark.anyio
async def test_secret_store_mapping_keeps_links_when_mapped_names_swap(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    alpha_store = await _aws_store(session, svc_role, name="alpha_store")
    beta_store = await _aws_store(session, svc_role, name="beta_store")
    service = WorkspaceSyncService(session=session, role=svc_role)
    first = await _secret_specs_snapshot(
        service,
        _aws_secret_spec(id="default/alpha", name="alpha", store="src_alpha"),
        _aws_secret_spec(id="default/beta", name="beta", store="src_beta"),
    )
    result = await service._import_snapshot(
        first,
        sync_schedules=False,
        requested_secret_store_mappings={
            "src_alpha": alpha_store.id,
            "src_beta": beta_store.id,
        },
    )
    assert result.success is True, result.diagnostics
    alpha_id = (await _workspace_secret(session, svc_role, "alpha")).id
    beta_id = (await _workspace_secret(session, svc_role, "beta")).id

    swapped = await _secret_specs_snapshot(
        service,
        _aws_secret_spec(id="default/alpha", name="beta", store="src_alpha"),
        _aws_secret_spec(id="default/beta", name="alpha", store="src_beta"),
    )
    prepared = await service._prepare_snapshot_for_import(swapped)
    assert prepared.diagnostics == []
    assert prepared.secret_store_mapping_requirements == []
    result = await service._import_snapshot(swapped, sync_schedules=False)

    assert result.success is True, result.diagnostics
    alpha_row = await session.scalar(select(Secret).where(Secret.id == alpha_id))
    beta_row = await session.scalar(select(Secret).where(Secret.id == beta_id))
    assert alpha_row is not None and beta_row is not None
    assert (alpha_row.name, alpha_row.store_id) == ("beta", alpha_store.id)
    assert (beta_row.name, beta_row.store_id) == ("alpha", beta_store.id)


@pytest.mark.anyio
async def test_secret_store_mapping_preview_matches_apply_for_manual_link(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    west = await _aws_store(session, svc_role, name="west", region="us-west-2")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics
    secret = await _workspace_secret(session, svc_role, "vendor_api")
    await SecretReferencesService(
        session=session, role=svc_role
    ).update_aws_secret_reference(
        secret,
        AwsSecretReferenceUpdate(
            store_id=west.id, remote_reference=_AWS_WEST_SECRET_ARN
        ),
    )

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert prepared.secret_store_mapping_requirements == []
    [spec] = prepared.snapshot.spec.secret_metadata.values()
    assert (spec.store, spec.remote_reference) == ("west", _AWS_WEST_SECRET_ARN)
    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True, result.diagnostics
    await session.refresh(secret)
    assert secret.store_id == west.id
    assert secret.remote_reference == _AWS_WEST_SECRET_ARN


@pytest.mark.anyio
async def test_secret_store_mapping_offers_picker_when_matching_store_cannot_read(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    east = await _aws_store(session, svc_role, name="east")
    same_name = await _aws_store(session, svc_role, name="missing", region="us-west-2")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")

    prepared = await service._prepare_snapshot_for_import(snapshot)

    assert [d.details["code"] for d in prepared.diagnostics] == [
        "secret_store_reference_invalid"
    ]
    [requirement] = prepared.secret_store_mapping_requirements
    assert requirement.source_store == "missing"
    assert requirement.reason == "invalid_selection"
    assert [c.store_id for c in requirement.candidates] == [east.id, same_name.id]
    result = await service._import_snapshot(
        snapshot,
        sync_schedules=False,
        requested_secret_store_mappings={"missing": east.id},
    )
    assert result.success is True, result.diagnostics
    assert (await _workspace_secret(session, svc_role, "vendor_api")).store_id == (
        east.id
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "store_kwargs",
    [{"enabled": False}, {"enabled": False, "role_arn": None}],
    ids=["disabled", "setup_incomplete"],
)
async def test_secret_store_mapping_skips_unusable_matching_store(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
    store_kwargs: dict[str, Any],
) -> None:
    east = await _aws_store(session, svc_role, name="east")
    await _aws_store(session, svc_role, name="missing", **store_kwargs)
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")

    prepared = await service._prepare_snapshot_for_import(snapshot)

    assert prepared.diagnostics == []
    [requirement] = prepared.secret_store_mapping_requirements
    assert requirement.reason == "unresolved"
    assert [c.store_id for c in requirement.candidates] == [east.id]
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics
    assert (await _workspace_secret(session, svc_role, "vendor_api")).store_id is None


@pytest.mark.anyio
async def test_secret_store_mapping_preview_keeps_manual_link_for_storeless_spec(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    east = await _aws_store(session, svc_role, name="east")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_specs_snapshot(
        service, _aws_secret_spec(store=None, secret_type="custom")
    )
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics
    secret = await _workspace_secret(session, svc_role, "vendor_api")
    assert secret.store_id is None
    await SecretReferencesService(
        session=session, role=svc_role
    ).update_aws_secret_reference(secret, AwsSecretReferenceUpdate(store_id=east.id))

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    assert prepared.secret_store_mapping_requirements == []
    diffs = await service._resource_diffs_for_pull(
        prepared.snapshot, sync_schedules=False
    )
    assert diffs == [], [(diff.source_path, diff.diff) for diff in diffs]
    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert result.success is True, result.diagnostics
    await session.refresh(secret)
    assert secret.store_id == east.id


@pytest.mark.anyio
async def test_secret_store_mapping_preview_rejects_local_secret_target(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    await _aws_store(session, svc_role)
    secret_service = SecretsService(session=session, role=svc_role)
    session.add(
        Secret(
            workspace_id=svc_role.workspace_id,
            name="vendor_api",
            environment="default",
            encrypted_keys=secret_service.encrypt_keys(
                [SecretKeyValue(key="TOKEN", value=SecretStr("local"))]
            ),
        )
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api", store="prod")

    prepared = await service._prepare_snapshot_for_import(snapshot)
    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert [d.details.get("code") for d in prepared.diagnostics] == [
        "secret_source_conflict"
    ]
    assert result.success is False
    assert [d.details.get("code") for d in result.diagnostics] == [
        "secret_source_conflict"
    ]
    secret = await _workspace_secret(session, svc_role, "vendor_api")
    assert secret.source != SecretSource.AWS_SECRETS_MANAGER


@pytest.mark.anyio
async def test_secret_store_mapping_preview_rejects_local_spec_for_aws_secret(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    await _aws_store(session, svc_role)
    service = WorkspaceSyncService(session=session, role=svc_role)
    result = await service._import_snapshot(
        await _secret_snapshot(service, "vendor_api", store="prod"),
        sync_schedules=False,
    )
    assert result.success is True, result.diagnostics
    snapshot = await _secret_specs_snapshot(
        service,
        {
            "version": 1,
            "type": "secret_metadata",
            "id": "default/vendor_api",
            "name": "vendor_api",
            "environment": "default",
            "keys": ["OTHER"],
        },
    )

    prepared = await service._prepare_snapshot_for_import(snapshot)
    result = await service._import_snapshot(snapshot, sync_schedules=False)

    assert [d.details.get("code") for d in prepared.diagnostics] == [
        "secret_source_conflict"
    ]
    assert result.success is False
    secret = await _workspace_secret(session, svc_role, "vendor_api")
    assert secret.source == SecretSource.AWS_SECRETS_MANAGER


@pytest.mark.anyio
@pytest.mark.parametrize("store", ["prod", "missing"])
async def test_secret_store_mapping_legacy_spec_keeps_reference_without_diff(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
    store: str,
) -> None:
    await _aws_store(session, svc_role)
    service = WorkspaceSyncService(session=session, role=svc_role)
    result = await service._import_snapshot(
        await _secret_snapshot(service, "vendor_api", store=store),
        sync_schedules=False,
    )
    assert result.success is True, result.diagnostics
    before = await _workspace_secret(session, svc_role, "vendor_api")
    linked = (before.store_id, before.remote_reference, before.remote_key_mapping)
    snapshot = await _secret_specs_snapshot(
        service,
        {
            "version": 1,
            "type": "secret_metadata",
            "id": "default/vendor_api",
            "name": "vendor_api",
            "environment": "default",
            "secret_type": "custom",
            "keys": ["TOKEN"],
            "description": "legacy export",
        },
    )

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    diffs = await service._resource_diffs_for_pull(
        prepared.snapshot, sync_schedules=False
    )
    changed = [
        line
        for diff in diffs
        for line in diff.diff.splitlines()
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]
    assert changed and all(line[1:].startswith("description") for line in changed)
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics

    secret = await _workspace_secret(session, svc_role, "vendor_api")
    assert secret.description == "legacy export"
    assert (secret.store_id, secret.remote_reference, secret.remote_key_mapping) == (
        linked
    )
    prepared = await service._prepare_snapshot_for_import(snapshot)
    diffs = await service._resource_diffs_for_pull(
        prepared.snapshot, sync_schedules=False
    )
    assert diffs == [], [(diff.source_path, diff.diff) for diff in diffs]


@pytest.mark.anyio
async def test_secret_store_mapping_unresolved_store_has_no_repeat_diff(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    await _aws_store(session, svc_role, name="available")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_specs_snapshot(
        service, _aws_secret_spec(store="missing", secret_type="custom")
    )
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert result.success is True, result.diagnostics
    assert (await _workspace_secret(session, svc_role, "vendor_api")).store_id is None

    prepared = await service._prepare_snapshot_for_import(snapshot)
    assert prepared.diagnostics == []
    [requirement] = prepared.secret_store_mapping_requirements
    assert requirement.source_store == "missing"
    diffs = await service._resource_diffs_for_pull(
        prepared.snapshot, sync_schedules=False
    )
    assert diffs == [], [(diff.source_path, diff.diff) for diff in diffs]


_AWS_OTHER_SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-1:123456789012:secret:other-XyZ123"
)


@pytest.mark.anyio
async def test_secret_store_mapping_fallback_skips_row_vacated_by_rename(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    east = await _aws_store(session, svc_role, name="east")
    service = WorkspaceSyncService(session=session, role=svc_role)
    first = await _secret_specs_snapshot(
        service, _aws_secret_spec(id="default/alpha", name="alpha", store="src")
    )
    result = await service._import_snapshot(
        first,
        sync_schedules=False,
        requested_secret_store_mappings={"src": east.id},
    )
    assert result.success is True, result.diagnostics
    old_id = (await _workspace_secret(session, svc_role, "alpha")).id

    renamed = await _secret_specs_snapshot(
        service,
        _aws_secret_spec(id="default/alpha", name="beta", store="src"),
        _aws_secret_spec(
            id="default/new_alpha",
            name="alpha",
            store="src",
            remote_reference=_AWS_OTHER_SECRET_ARN,
        ),
    )
    prepared = await service._prepare_snapshot_for_import(renamed)
    assert prepared.diagnostics == []
    [requirement] = prepared.secret_store_mapping_requirements
    assert [a.secret_name for a in requirement.affected_secrets] == ["alpha"]
    result = await service._import_snapshot(renamed, sync_schedules=False)

    assert result.success is True, result.diagnostics
    beta = await _workspace_secret(session, svc_role, "beta")
    alpha = await _workspace_secret(session, svc_role, "alpha")
    assert (beta.id, beta.store_id) == (old_id, east.id)
    assert alpha.id != old_id
    assert (alpha.store_id, alpha.remote_reference) == (None, _AWS_OTHER_SECRET_ARN)


@pytest.mark.anyio
async def test_secret_store_mapping_leave_unlinked_skips_name_match(
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    await _aws_store(session, svc_role, name="missing", region="us-west-2")
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot = await _secret_snapshot(service, "vendor_api")
    request = WorkflowSyncPullRequest.model_validate(
        {
            "commit_sha": "m" * 40,
            "secret_store_mappings": [
                {"source_store": "missing", "target_store_id": None}
            ],
        }
    )
    mappings = {
        mapping.source_store: mapping.target_store_id
        for mapping in request.secret_store_mappings
    }

    prepared = await service._prepare_snapshot_for_import(
        snapshot, requested_secret_store_mappings=mappings
    )
    assert prepared.diagnostics == []
    assert prepared.secret_store_mapping_requirements == []
    result = await service._import_snapshot(
        snapshot, sync_schedules=False, requested_secret_store_mappings=mappings
    )

    assert result.success is True, result.diagnostics
    secret = await _workspace_secret(session, svc_role, "vendor_api")
    assert (secret.store_id, secret.remote_reference) == (None, _AWS_SECRET_ARN)


@pytest.mark.anyio
async def test_secret_metadata_import_requires_external_secret_stores_entitlement(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    await _aws_store(session, svc_role)

    with pytest.raises(EntitlementRequired):
        await _import_secret_spec(session, svc_role, _aws_secret_spec())


@pytest.mark.anyio
async def test_secret_metadata_import_rejects_external_spec_for_local_secret(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
) -> None:
    await _aws_store(session, svc_role)
    secret_service = SecretsService(session=session, role=svc_role)
    session.add(
        Secret(
            workspace_id=svc_role.workspace_id,
            name="vendor_api",
            environment="default",
            encrypted_keys=secret_service.encrypt_keys(
                [SecretKeyValue(key="TOKEN", value=SecretStr("local"))]
            ),
        )
    )
    await session.flush()

    with pytest.raises(ValueError, match="stored in Tracecat"):
        await _import_secret_spec(session, svc_role, _aws_secret_spec())


@pytest.mark.anyio
async def test_secret_metadata_import_checks_entitlement_and_store_once_per_pull(
    session: AsyncSession,
    svc_role: Role,
    external_secret_stores_entitled: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _aws_store(session, svc_role)
    store_lookup = AsyncMock(wraps=SecretReferencesService.get_authorized_store_by_name)

    async def lookup(self: SecretReferencesService, name: str):
        return await store_lookup(self, name)

    monkeypatch.setattr(SecretReferencesService, "get_authorized_store_by_name", lookup)
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for name in ("vendor_api", "vendor_app"):
        files[f"{SECRET_METADATA_ROOT}/default/{name}.yml"] = _yaml(
            _aws_secret_spec(id=f"default/{name}", name=name)
        )
    snapshot, diagnostics = await service.parse_files(files, commit_sha="s" * 40)
    assert diagnostics == []

    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(snapshot.spec)

    assert external_secret_stores_entitled.await_count == 1
    assert store_lookup.await_count == 1
    secrets = (
        await session.execute(
            select(Secret).where(Secret.workspace_id == svc_role.workspace_id)
        )
    ).scalars()
    assert sorted(
        s.name for s in secrets if s.source == SecretSource.AWS_SECRETS_MANAGER
    ) == ["vendor_api", "vendor_app"]


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"remote_reference": None}, "requires remote_reference"),
        ({"keys": ["OTHER"]}, "output keys"),
        ({"source": None}, "require source"),
        ({"name": "Vendor-API"}, "snake_case"),
        ({"secret_type": "ssh-key"}, "custom type"),
    ],
)
def test_secret_metadata_spec_requires_complete_external_reference(
    overrides: dict[str, Any], match: str
) -> None:
    spec = {k: v for k, v in _aws_secret_spec(**overrides).items() if v is not None}
    with pytest.raises(ValidationError, match=match):
        SecretMetadataResourceSpec.model_validate(spec)


@pytest.mark.anyio
async def test_variable_import_temporary_name_avoids_existing_variables(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    variable = WorkspaceVariable(
        workspace_id=svc_role.workspace_id,
        name="Alpha",
        environment="default",
        values={"value": "a"},
    )
    session.add(variable)
    await session.flush()
    colliding_name = f"__tracecat_sync_tmp_{variable.id.hex}"
    unrelated = WorkspaceVariable(
        workspace_id=svc_role.workspace_id,
        name=colliding_name,
        environment="default",
        values={"value": "unrelated"},
    )
    session.add_all(
        [
            unrelated,
            WorkspaceSyncResourceMapping(
                workspace_id=svc_role.workspace_id,
                provider=VcsProvider.GITHUB.value,
                resource_type=SyncResourceType.VARIABLE.value,
                source_id="default/alpha",
                source_path=f"{VARIABLE_ROOT}/default/alpha.yml",
                local_id=variable.id,
            ),
        ]
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{VARIABLE_ROOT}/default/alpha.yml": _yaml(
            {
                "version": 1,
                "type": "variable",
                "id": "default/alpha",
                "name": "Gamma",
                "environment": "default",
                "keys": ["value"],
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="z" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(variable)
    await session.refresh(unrelated)
    assert variable.name == "Gamma"
    assert variable.values == {"value": "a"}
    assert unrelated.name == colliding_name


@pytest.mark.anyio
async def test_case_field_sync_preserves_select_options(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_FIELD_ROOT}/severity_band.yml": _yaml(
            {
                "version": 1,
                "type": "case_field",
                "id": "severity_band",
                "name": "severity_band",
                "display_name": "Severity Band",
                "field_type": "select",
                "options": ["low", "medium", "high"],
                "required_on_closure": True,
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="n" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    definition = await session.scalar(
        select(CaseFields).where(CaseFields.workspace_id == svc_role.workspace_id)
    )
    assert definition is not None
    assert definition.schema["severity_band"]["display_name"] == "Severity Band"
    assert definition.schema["severity_band"]["options"] == ["low", "medium", "high"]
    assert definition.schema["severity_band"]["required_on_closure"] is True

    projection = await service.project_workspace(create_missing_mappings=False)
    field_spec = yaml.safe_load(
        projection.files[f"{CASE_FIELD_ROOT}/severity_band.yml"]
    )
    assert field_spec["display_name"] == "Severity Band"
    assert field_spec["options"] == ["low", "medium", "high"]
    assert "required_on_closure" not in field_spec
    closure = yaml.safe_load(
        projection.files[f"{CASE_CLOSURE_REQUIREMENTS_ROOT}/settings.yml"]
    )
    assert closure["fields"] == ["severity_band"]


@pytest.mark.anyio
async def test_closure_requirements_sync_round_trip_and_selective_push(
    session: AsyncSession, svc_role: Role
) -> None:
    role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="closure-settings-target",
        repo_url="git+ssh://git@github.com/example/closure-settings.git",
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    target = WorkspaceSyncService(session=session, role=role)
    path = f"{CASE_CLOSURE_REQUIREMENTS_ROOT}/settings.yml"
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_FIELD_ROOT}/old_name.yml": _yaml(
            {
                "id": "triage_note",
                "name": "renamed_note",
                "field_type": "text",
                "required_on_closure": False,
            }
        ),
        f"{CASE_DROPDOWN_ROOT}/disposition.yml": _yaml(
            {
                "id": "disposition",
                "name": "Renamed disposition",
                "required_on_closure": False,
            }
        ),
        path: _yaml(
            {
                "properties": ["verdict"],
                "fields": ["triage_note"],
                "dropdowns": ["disposition"],
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="c" * 40)
    assert diagnostics == []
    imported = await service._import_snapshot(snapshot, sync_schedules=False)
    assert imported.success, imported.diagnostics

    selected = await service.project_workspace(
        resource_ids={SyncResourceType.CASE_CLOSURE_REQUIREMENTS: set()},
        create_missing_mappings=False,
    )
    assert set(selected.spec.case_fields) == {"triage_note"}
    assert set(selected.spec.case_dropdowns) == {"disposition"}
    assert {
        key: value
        for key, value in yaml.safe_load(selected.files[path]).items()
        if key != "id"
    } == {
        "properties": ["verdict"],
        "fields": ["triage_note"],
        "dropdowns": ["disposition"],
    }
    for definition_path in (
        selected.paths[SyncResourceType.CASE_FIELD]["triage_note"],
        selected.paths[SyncResourceType.CASE_DROPDOWN]["disposition"],
    ):
        assert "required_on_closure" not in yaml.safe_load(
            selected.files[definition_path]
        )

    definitions_only = await service.project_workspace(
        resource_ids={SyncResourceType.CASE_FIELD: set()},
        create_missing_mappings=False,
    )
    assert path not in definitions_only.files

    exported, diagnostics = await target.parse_files(
        selected.files, commit_sha="d" * 40
    )
    assert diagnostics == []
    imported = await target._import_snapshot(exported, sync_schedules=False)
    assert imported.success, imported.diagnostics
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == role.workspace_id)
    )
    assert workspace is not None
    assert workspace.settings["case_closure_required_properties"] == [
        CaseClosureProperty.VERDICT
    ]
    fields = await session.scalar(
        select(CaseFields).where(CaseFields.workspace_id == role.workspace_id)
    )
    dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == role.workspace_id
        )
    )
    assert fields is not None
    assert fields.schema["renamed_note"]["required_on_closure"] is True
    assert dropdown is not None and dropdown.required_on_closure

    renamed = workspace.settings.copy()
    clearing, diagnostics = await target.parse_files(
        {
            **selected.files,
            path: _yaml({"properties": [], "fields": [], "dropdowns": []}),
        },
        commit_sha="e" * 40,
    )
    assert diagnostics == []
    imported = await target._import_snapshot(
        clearing,
        sync_schedules=False,
        changed_resources={
            (SyncResourceType.CASE_CLOSURE_REQUIREMENTS.value, "settings")
        },
    )
    assert imported.success, imported.diagnostics
    assert workspace.settings == {**renamed, "case_closure_required_properties": []}
    assert not fields.schema["renamed_note"].get("required_on_closure")
    assert not dropdown.required_on_closure
    reexport = await target.project_workspace(create_missing_mappings=False)
    assert yaml.safe_load(reexport.files[path])["fields"] == []


@pytest.mark.anyio
async def test_closure_requirements_sync_rolls_back_missing_references(
    session: AsyncSession, svc_role: Role
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    snapshot, diagnostics = await service.parse_files(
        {
            MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
            f"{CASE_DROPDOWN_ROOT}/new.yml": _yaml({"id": "new", "name": "New"}),
            f"{CASE_CLOSURE_REQUIREMENTS_ROOT}/settings.yml": _yaml(
                {"properties": ["verdict"], "dropdowns": ["missing"]}
            ),
        },
        commit_sha="f" * 40,
    )
    assert diagnostics == []
    result = await service._import_snapshot(snapshot, sync_schedules=False)
    assert not result.success
    assert "unknown dropdown IDs: missing" in result.diagnostics[0].message
    assert (
        await session.scalar(
            select(CaseDropdownDefinition.id).where(
                CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
                CaseDropdownDefinition.ref == "new",
            )
        )
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize("with_settings", [False, True])
async def test_closure_requirements_clearing_respects_definition_ownership(
    session: AsyncSession, svc_role: Role, with_settings: bool
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    field_path = f"{CASE_FIELD_ROOT}/note.yml"
    dropdown_path = f"{CASE_DROPDOWN_ROOT}/disposition.yml"
    policy_path = f"{CASE_CLOSURE_REQUIREMENTS_ROOT}/settings.yml"
    field = {"id": "note", "name": "note", "field_type": "text"}
    dropdown = {"id": "disposition", "name": "Disposition"}
    manifest = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    original, diagnostics = await service.parse_files(
        {
            **manifest,
            field_path: _yaml({**field, "required_on_closure": True}),
            dropdown_path: _yaml({**dropdown, "required_on_closure": True}),
        },
        commit_sha="a" * 40,
    )
    assert diagnostics == []
    result = await service._import_snapshot(original, sync_schedules=False)
    assert result.success, result.diagnostics
    assert svc_role.workspace_id is not None
    fields = await session.scalar(
        select(CaseFields).where(CaseFields.workspace_id == svc_role.workspace_id)
    )
    definition = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == svc_role.workspace_id,
            CaseDropdownDefinition.ref == "disposition",
        )
    )
    assert fields is not None and fields.schema["note"]["required_on_closure"]
    assert definition is not None and definition.required_on_closure
    incoming = {**manifest, field_path: _yaml(field), dropdown_path: _yaml(dropdown)}
    if with_settings:
        for resource_type, source_id, source_path, local_id in (
            (
                SyncResourceType.CASE_FIELD,
                "note",
                field_path,
                uuid.uuid5(fields.id, "note"),
            ),
            (
                SyncResourceType.CASE_DROPDOWN,
                "disposition",
                dropdown_path,
                definition.id,
            ),
        ):
            session.add(
                ManagedResource(
                    workspace_id=svc_role.workspace_id,
                    resource_type=resource_type.value,
                    source_id=source_id,
                    source_path=source_path,
                    local_id=local_id,
                    deployed_tag="v1",
                    deployed_commit_sha="a" * 40,
                )
            )
        await session.flush()
        incoming[policy_path] = _yaml(
            {"properties": ["verdict"], "fields": [], "dropdowns": []}
        )

    snapshot, diagnostics = await service.parse_files(incoming, commit_sha="b" * 40)
    assert diagnostics == []
    prepared = await service.prepare_pull_preview(snapshot, sync_schedules=False)
    assert prepared.preview.success, prepared.preview.diagnostics
    assert prepared.preview.resource_diffs is not None
    changes = {
        (diff.resource_type, diff.source_id) for diff in prepared.preview.resource_diffs
    }
    if with_settings:
        assert changes == {
            (SyncResourceType.CASE_CLOSURE_REQUIREMENTS.value, "settings")
        }
        assert set(prepared.preview.skipped_managed) == {field_path, dropdown_path}
    else:
        assert changes == {
            (SyncResourceType.CASE_FIELD.value, "note"),
            (SyncResourceType.CASE_DROPDOWN.value, "disposition"),
        }
    result = await service._import_snapshot(
        snapshot, sync_schedules=False, changed_resources=changes
    )
    assert result.success, result.diagnostics
    assert bool(fields.schema["note"].get("required_on_closure")) is with_settings
    assert definition.required_on_closure is with_settings


@pytest.mark.anyio
async def test_project_workspace_maps_case_fields_per_field(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    session.add(
        CaseFields(
            workspace_id=svc_role.workspace_id,
            schema={
                "external_ref": {"type": "TEXT"},
                "severity_band": {
                    "type": "SELECT",
                    "options": ["low", "medium", "high"],
                },
            },
        )
    )
    await session.flush()
    service = WorkspaceSyncService(session=session, role=svc_role)

    projection = await service.project_workspace()

    assert f"{CASE_FIELD_ROOT}/external_ref.yml" in projection.files
    assert f"{CASE_FIELD_ROOT}/severity_band.yml" in projection.files
    mappings = list(
        (
            await session.scalars(
                select(WorkspaceSyncResourceMapping).where(
                    WorkspaceSyncResourceMapping.workspace_id == svc_role.workspace_id,
                    WorkspaceSyncResourceMapping.resource_type
                    == SyncResourceType.CASE_FIELD.value,
                )
            )
        ).all()
    )
    assert {mapping.source_id for mapping in mappings} == {
        "external_ref",
        "severity_band",
    }
    assert len({mapping.local_id for mapping in mappings}) == 2


@pytest.mark.anyio
async def test_case_duration_sync_preserves_anchor_fields(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Case duration anchors round-trip their timestamp and field-filter config.

    The shared full-tree fixture only sets ``event``/``selection`` on each
    anchor, so ``timestamp_path`` and ``field_filters`` are otherwise never
    exercised. This pins both anchors' non-default config through import into the
    database and back out through projection.
    """
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml": _yaml(
            {
                "version": 1,
                "type": "case_duration",
                "id": "qa_time_to_triage",
                "name": "qa_time_to_triage",
                "description": "Time from case open to triage",
                "start": {
                    "event": "case_created",
                    "selection": "last",
                    "timestamp_path": "opened_at",
                    "field_filters": {"source": "alert"},
                },
                "end": {
                    "event": "status_changed",
                    "selection": "first",
                    "timestamp_path": "resolved_at",
                    "field_filters": {"status": "triaged"},
                },
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="u" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)

    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == svc_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_to_triage",
        )
    )
    assert duration is not None
    assert duration.start_event_type == "case_created"
    assert duration.start_selection == "last"
    assert duration.start_timestamp_path == "opened_at"
    assert duration.start_field_filters == {"source": "alert"}
    assert duration.end_event_type == "status_changed"
    assert duration.end_selection == "first"
    assert duration.end_timestamp_path == "resolved_at"
    assert duration.end_field_filters == {"status": "triaged"}

    projection = await service.project_workspace(create_missing_mappings=False)
    duration_spec = yaml.safe_load(
        projection.files[f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml"]
    )
    assert duration_spec["start"] == {
        "event": "case_created",
        "selection": "last",
        "timestamp_path": "opened_at",
        "field_filters": {"source": "alert"},
    }
    assert duration_spec["end"] == {
        "event": "status_changed",
        "selection": "first",
        "timestamp_path": "resolved_at",
        "field_filters": {"status": "triaged"},
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_case_duration_sync_round_trips_change_anchors(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A version 2 spec carries change anchors through import and projection,
    and a duration with no change anchor still projects as version 1."""
    service = WorkspaceSyncService(session=session, role=svc_role)
    change_start = {
        "kind": "change",
        "field": "status",
        "from_values": ["new"],
        "to_values": ["in_progress"],
        "actor": {"types": ["user"], "via": ["direct"], "overrides_only": False},
        "ignore_creation": False,
        "selection": "first",
    }
    event_end = {
        "event": "case_viewed",
        "selection": "last",
        "timestamp_path": "created_at",
        "field_filters": {},
    }
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DURATION_ROOT}/qa_time_in_triage.yml": _yaml(
            {
                "version": 2,
                "type": "case_duration",
                "id": "qa_time_in_triage",
                "name": "qa_time_in_triage",
                "start": change_start,
                "end": event_end,
            }
        ),
    }

    snapshot, diagnostics = await service.parse_files(files, commit_sha="v" * 40)

    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=svc_role,
    ).import_non_workflow_resources(snapshot.spec)
    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == svc_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_in_triage",
        )
    )
    assert duration is not None
    # Placeholder event columns, which older versions read as an anchor
    # that never matches.
    assert duration.start_event_type == "case_created"
    assert duration.start_timestamp_path == PLACEHOLDER_TIMESTAMP_PATH
    assert duration.start_anchor == {
        "version": 2,
        **change_start,
        "placeholder": {
            "event_type": "case_created",
            "timestamp_path": PLACEHOLDER_TIMESTAMP_PATH,
            "field_filters": {},
            "selection": "first",
        },
    }
    assert duration.end_event_type == "case_viewed"
    assert duration.end_anchor is None

    projection = await service.project_workspace(create_missing_mappings=False)
    duration_spec = yaml.safe_load(
        projection.files[f"{CASE_DURATION_ROOT}/qa_time_in_triage.yml"]
    )
    assert duration_spec["version"] == 2
    assert duration_spec["start"] == change_start
    assert duration_spec["end"] == event_end


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_pulling_an_older_versions_export_keeps_built_change_anchors(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Older Tracecat versions export a change anchor built as one as its
    placeholder event anchor, in a version 1 file. Pulling that file shows
    no change and keeps the change anchor."""
    service = WorkspaceSyncService(session=session, role=svc_role)
    path = f"{CASE_DURATION_ROOT}/qa_time_in_progress.yml"
    change_start = {
        "kind": "change",
        "field": "status",
        "to_values": ["in_progress"],
    }
    event_end = {"event": "case_viewed"}

    def _file(version: int, start: dict[str, Any]) -> dict[str, str]:
        return {
            MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
            path: _yaml(
                {
                    "version": version,
                    "type": "case_duration",
                    "id": "qa_time_in_progress",
                    "name": "qa_time_in_progress",
                    "start": start,
                    "end": event_end,
                }
            ),
        }

    importer = WorkspaceResourceImportService(session=session, role=svc_role)
    built, diagnostics = await service.parse_files(
        _file(2, change_start), commit_sha="x" * 40
    )
    assert diagnostics == []
    await importer.import_non_workflow_resources(built.spec)
    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == svc_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_in_progress",
        )
    )
    assert duration is not None
    document = duration.start_anchor
    assert document is not None
    older_export, diagnostics = await service.parse_files(
        _file(
            1,
            {
                "event": "case_created",
                "selection": "first",
                "timestamp_path": PLACEHOLDER_TIMESTAMP_PATH,
                "field_filters": {},
            },
        ),
        commit_sha="y" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(older_export, sync_schedules=False)
    await importer.import_non_workflow_resources(older_export.spec)

    assert [diff for diff in diffs if diff.source_path == path] == []
    await session.refresh(duration)
    assert duration.start_anchor == document
    projection = await service.project_workspace(create_missing_mappings=False)
    assert yaml.safe_load(projection.files[path])["version"] == 2


def _duration_file(
    name: str, version: int, start: dict[str, Any], end: dict[str, Any]
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DURATION_ROOT}/{name}.yml": _yaml(
            {
                "version": version,
                "type": "case_duration",
                "id": name,
                "name": name,
                "start": start,
                "end": end,
            }
        ),
    }


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_pull_preview_of_a_placeholder_over_a_tag_change_anchor(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An older version's export of a built change anchor on a tag shows no
    change: the preview names the kept tag by ref, as the export does."""
    assert svc_role.workspace_id is not None
    tag = CaseTag(workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing")
    session.add(tag)
    await session.flush()
    name = "qa_time_to_phishing"
    session.add(
        CaseDurationDefinition(
            workspace_id=svc_role.workspace_id,
            name=name,
            **anchor_columns(
                StoredAnchor(
                    CaseDurationChangeAnchor(field=f"tag:{tag.id}", to_values=[True])
                ),
                "start",
            ),
            **anchor_columns(
                StoredAnchor(
                    CaseDurationEventAnchor(event_type=CaseEventType.CASE_VIEWED)
                ),
                "end",
            ),
        )
    )
    await session.commit()
    service = WorkspaceSyncService(session=session, role=svc_role)
    path = f"{CASE_DURATION_ROOT}/{name}.yml"
    exported = (await service.project_workspace(create_missing_mappings=False)).files[
        path
    ]
    assert yaml.safe_load(exported)["start"]["field"] == "tag:phishing"
    older_export, diagnostics = await service.parse_files(
        _duration_file(
            name,
            1,
            {
                "event": "case_created",
                "selection": "first",
                "timestamp_path": PLACEHOLDER_TIMESTAMP_PATH,
                "field_filters": {},
            },
            {"event": "case_viewed"},
        ),
        commit_sha="t" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(older_export, sync_schedules=False)

    assert [diff for diff in diffs if diff.source_path == path] == []


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_pull_preview_of_a_change_spec_over_a_converted_side(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A version 2 file naming the change anchor a stored side was converted
    to shows no change: the import keeps the side converted from its event
    anchor, which exports as version 1, as the workspace does now."""
    assert svc_role.workspace_id is not None
    name = "qa_time_to_high"
    to_high = CaseDurationEventAnchor(
        event_type=CaseEventType.PRIORITY_CHANGED,
        filters=CaseDurationEventFilters(new_values=["high"]),
    )
    converted = to_change_anchor(to_high, skip_event_types=frozenset())
    assert converted is not None
    session.add(
        CaseDurationDefinition(
            workspace_id=svc_role.workspace_id,
            name=name,
            **anchor_columns(
                StoredAnchor(
                    CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
                ),
                "start",
            ),
            **anchor_columns(StoredAnchor(converted, converted_from=to_high), "end"),
        )
    )
    await session.commit()
    service = WorkspaceSyncService(session=session, role=svc_role)
    path = f"{CASE_DURATION_ROOT}/{name}.yml"
    before = (await service.project_workspace(create_missing_mappings=False)).files[
        path
    ]
    assert yaml.safe_load(before)["version"] == 1
    change_file, diagnostics = await service.parse_files(
        _duration_file(
            name,
            2,
            {"event": "case_created"},
            converted.model_dump(mode="json", exclude_none=True),
        ),
        commit_sha="u" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(change_file, sync_schedules=False)
    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(change_file.spec)

    assert [diff for diff in diffs if diff.source_path == path] == []
    after = (await service.project_workspace(create_missing_mappings=False)).files[path]
    assert after == before


async def _mapped_duration_with_converted_end(
    session: AsyncSession, role: Role, *, name: str, source_id: str
) -> CaseDurationChangeAnchor:
    """Store a duration whose end was converted to a change anchor, mapped to
    ``source_id``, and return that change anchor."""
    assert role.workspace_id is not None
    to_high = CaseDurationEventAnchor(
        event_type=CaseEventType.PRIORITY_CHANGED,
        filters=CaseDurationEventFilters(new_values=["high"]),
    )
    converted = to_change_anchor(to_high, skip_event_types=frozenset())
    assert converted is not None
    duration = CaseDurationDefinition(
        workspace_id=role.workspace_id,
        name=name,
        **anchor_columns(
            StoredAnchor(
                CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
            ),
            "start",
        ),
        **anchor_columns(StoredAnchor(converted, converted_from=to_high), "end"),
    )
    session.add(duration)
    await session.flush()
    session.add(
        WorkspaceSyncResourceMapping(
            workspace_id=role.workspace_id,
            provider=VcsProvider.GITHUB.value,
            resource_type=SyncResourceType.CASE_DURATION.value,
            source_id=source_id,
            source_path=f"{CASE_DURATION_ROOT}/{source_id}.yml",
            local_id=duration.id,
        )
    )
    await session.commit()
    return converted


def _change_duration_yaml(
    source_id: str, name: str, end: CaseDurationChangeAnchor
) -> str:
    """A version 2 duration file that ends on ``end``."""
    return _yaml(
        {
            "version": 2,
            "type": "case_duration",
            "id": source_id,
            "name": name,
            "start": {"event": "case_created"},
            "end": end.model_dump(mode="json", exclude_none=True),
        }
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_pull_preview_of_a_renamed_mapped_duration_keeps_its_converted_side(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A mapped duration renamed in Git previews as the rename alone: the
    preview finds the definition by its sync mapping, not its old name, so
    it keeps the converted side as the import does."""
    converted = await _mapped_duration_with_converted_end(
        session, svc_role, name="qa_time_to_high", source_id="qa_duration"
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    renamed, diagnostics = await service.parse_files(
        {
            MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
            f"{CASE_DURATION_ROOT}/qa_duration.yml": _change_duration_yaml(
                "qa_duration", "qa_time_to_high_priority", converted
            ),
        },
        commit_sha="m" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(renamed, sync_schedules=False)

    [diff] = [diff for diff in diffs if diff.source_id == "qa_duration"]
    assert diff.change_type == "modified"
    changed = [
        line
        for line in diff.diff.splitlines()
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]
    assert changed == ["-name: qa_time_to_high", "+name: qa_time_to_high_priority"]


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_pull_preview_skips_a_renamed_mapped_duration_by_its_old_name(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A new duration taking the old name of a mapped duration renamed in the
    same pull previews as the import creates it: the import renames the
    mapped one first, so the new one doesn't keep its stored anchors."""
    converted = await _mapped_duration_with_converted_end(
        session, svc_role, name="qa_time_to_high", source_id="qa_s1"
    )
    service = WorkspaceSyncService(session=session, role=svc_role)
    new_path = f"{CASE_DURATION_ROOT}/qa_s2.yml"
    snapshot, diagnostics = await service.parse_files(
        {
            MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
            f"{CASE_DURATION_ROOT}/qa_s1.yml": _change_duration_yaml(
                "qa_s1", "qa_time_to_high_renamed", converted
            ),
            new_path: _change_duration_yaml("qa_s2", "qa_time_to_high", converted),
        },
        commit_sha="n" * 40,
    )
    assert diagnostics == []

    diffs = await service._resource_diffs_for_pull(snapshot, sync_schedules=False)
    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(snapshot.spec)

    # The preview shows the new duration's change anchor built as one, as
    # version 2, not shown as the renamed duration's converted event anchor.
    [diff] = [diff for diff in diffs if diff.source_id == "qa_s2"]
    assert diff.change_type == "added"
    assert "+version: 2" in diff.diff.splitlines()
    durations = (
        await session.scalars(
            select(CaseDurationDefinition).where(
                CaseDurationDefinition.workspace_id == svc_role.workspace_id
            )
        )
    ).all()
    built = {
        duration.name: read_stored_anchors(duration).end.is_built
        for duration in durations
    }
    assert built == {"qa_time_to_high_renamed": False, "qa_time_to_high": True}


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_pull_preview_compares_durations_as_imported(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A version 1 file whose anchors import as change anchors doesn't show as
    changed on the next pull, and the workspace still exports it unchanged."""
    service = WorkspaceSyncService(session=session, role=svc_role)
    duration_path = f"{CASE_DURATION_ROOT}/qa_time_to_close.yml"
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        duration_path: _yaml(
            {
                "version": 1,
                "type": "case_duration",
                "id": "qa_time_to_close",
                "name": "qa_time_to_close",
                "start": {"event": "case_created"},
                "end": {"event": "case_closed", "selection": "last"},
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="w" * 40)
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(snapshot.spec)

    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == svc_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_to_close",
        )
    )
    assert duration is not None
    assert duration.end_anchor is not None

    diffs = await service._resource_diffs_for_pull(snapshot, sync_schedules=False)

    assert [diff for diff in diffs if diff.source_path == duration_path] == []
    projection = await service.project_workspace(create_missing_mappings=False)
    assert yaml.safe_load(projection.files[duration_path]) == {
        "version": 1,
        "type": "case_duration",
        "id": "qa_time_to_close",
        "name": "qa_time_to_close",
        "start": {
            "event": "case_created",
            "selection": "first",
            "timestamp_path": "created_at",
            "field_filters": {},
        },
        "end": {
            "event": "case_closed",
            "selection": "last",
            "timestamp_path": "created_at",
            "field_filters": {},
        },
    }

    # Pulling the same file again keeps the stored conversion.
    await WorkspaceResourceImportService(
        session=session, role=svc_role
    ).import_non_workflow_resources(snapshot.spec)
    await session.refresh(duration)
    assert duration.end_anchor is not None


@pytest.mark.anyio
# Its teardown clears the marker the move records.
@pytest.mark.usefixtures("case_duration_move_done")
async def test_moved_durations_export_the_same_files(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """The first push after the move rewrites no duration file: moved sides
    export as the event anchors they were converted from, as version 1."""
    assert svc_role.workspace_id is not None
    service = WorkspaceSyncService(session=session, role=svc_role)
    session.add(
        CaseDurationDefinition(
            workspace_id=svc_role.workspace_id,
            name="qa_time_to_high",
            **anchor_columns(
                StoredAnchor(
                    CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
                ),
                "start",
            ),
            **anchor_columns(
                StoredAnchor(
                    CaseDurationEventAnchor(
                        event_type=CaseEventType.PRIORITY_CHANGED,
                        filters=CaseDurationEventFilters(new_values=["high"]),
                    )
                ),
                "end",
            ),
        )
    )
    await session.commit()
    path = f"{CASE_DURATION_ROOT}/qa_time_to_high.yml"
    before = (await service.project_workspace(create_missing_mappings=False)).files[
        path
    ]

    await move_definitions(session, skip_event_types=frozenset())

    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == svc_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_to_high",
        )
    )
    assert duration is not None
    assert duration.end_anchor is not None
    after = (await service.project_workspace(create_missing_mappings=False)).files[path]
    assert after == before
    assert yaml.safe_load(after)["version"] == 1


@pytest.mark.anyio
async def test_case_duration_import_rejects_change_anchors_until_the_move(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Change anchors import only once the move is done: until then, old
    case events may have no change lines to match."""
    service = WorkspaceSyncService(session=session, role=svc_role)
    duration_path = f"{CASE_DURATION_ROOT}/qa_time_in_triage.yml"
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        duration_path: _yaml(
            {
                "version": 2,
                "type": "case_duration",
                "id": "qa_time_in_triage",
                "name": "qa_time_in_triage",
                "start": {"event": "case_created"},
                "end": {"kind": "change", "field": "status", "to_values": ["closed"]},
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="x" * 40)
    assert diagnostics == []

    with pytest.raises(TracecatValidationError, match="about a day after"):
        await WorkspaceResourceImportService(
            session=session, role=svc_role
        ).import_non_workflow_resources(snapshot.spec)


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_case_duration_change_anchors_sync_between_workspaces(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """Change anchors on a tag or dropdown export by ref and import with the
    target workspace's own tag, dropdown and option IDs."""
    assert svc_role.workspace_id is not None
    tag = CaseTag(workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing")
    dropdown = CaseDropdownDefinition(
        workspace_id=svc_role.workspace_id, name="Tier", ref="tier"
    )
    session.add_all([tag, dropdown])
    await session.flush()
    gold = CaseDropdownOption(definition_id=dropdown.id, label="Gold", ref="gold")
    session.add(gold)
    await session.flush()
    session.add(
        CaseDurationDefinition(
            workspace_id=svc_role.workspace_id,
            name="qa_time_to_gold",
            **anchor_columns(
                StoredAnchor(
                    CaseDurationChangeAnchor(field=f"tag:{tag.id}", to_values=[True])
                ),
                "start",
            ),
            **anchor_columns(
                StoredAnchor(
                    CaseDurationChangeAnchor(
                        field=f"dropdown:{dropdown.id}",
                        to_values=[str(gold.id), None],
                    )
                ),
                "end",
            ),
        )
    )
    await session.flush()

    source = WorkspaceSyncService(session=session, role=svc_role)
    projection = await source.project_workspace(create_missing_mappings=False)
    duration_file = projection.files[f"{CASE_DURATION_ROOT}/qa_time_to_gold.yml"]
    exported = yaml.safe_load(duration_file)
    assert exported["start"]["field"] == "tag:phishing"
    assert exported["end"]["field"] == "dropdown:tier"
    assert exported["end"]["to_values"] == ["gold", None]

    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="Duration sync target",
        repo_url="git+ssh://git@github.com/TracecatHQ/duration-sync.git",
    )
    target = WorkspaceSyncService(session=session, role=target_role)
    snapshot, diagnostics = await target.parse_files(
        dict(projection.files), commit_sha="d" * 40
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session, role=target_role
    ).import_non_workflow_resources(snapshot.spec)

    target_tag = await session.scalar(
        select(CaseTag).where(
            CaseTag.workspace_id == target_role.workspace_id, CaseTag.ref == "phishing"
        )
    )
    target_dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == target_role.workspace_id,
            CaseDropdownDefinition.ref == "tier",
        )
    )
    assert target_tag is not None and target_tag.id != tag.id
    assert target_dropdown is not None and target_dropdown.id != dropdown.id
    target_gold = await session.scalar(
        select(CaseDropdownOption).where(
            CaseDropdownOption.definition_id == target_dropdown.id,
            CaseDropdownOption.ref == "gold",
        )
    )
    assert target_gold is not None
    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == target_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_to_gold",
        )
    )
    assert duration is not None
    assert duration.start_anchor is not None
    assert duration.start_anchor["field"] == f"tag:{target_tag.id}"
    assert duration.end_anchor is not None
    assert duration.end_anchor["field"] == f"dropdown:{target_dropdown.id}"
    assert duration.end_anchor["to_values"] == [str(target_gold.id), None]

    # Exporting the target writes the same file.
    target_projection = await target.project_workspace(create_missing_mappings=False)
    assert (
        yaml.safe_load(
            target_projection.files[f"{CASE_DURATION_ROOT}/qa_time_to_gold.yml"]
        )
        == exported
    )


async def _pull_files(
    session: AsyncSession, role: Role, files: dict[str, str], *, commit_sha: str
) -> None:
    """Parse ``files`` as a commit and import them into ``role``'s workspace."""
    service = WorkspaceSyncService(session=session, role=role)
    snapshot, diagnostics = await service.parse_files(files, commit_sha=commit_sha)
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session, role=role
    ).import_non_workflow_resources(snapshot.spec)


async def _duration_named(
    session: AsyncSession, workspace_id: uuid.UUID | None, name: str
) -> CaseDurationDefinition:
    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == workspace_id,
            CaseDurationDefinition.name == name,
        )
    )
    assert duration is not None
    return duration


@pytest.mark.anyio
async def test_duration_names_resolve_a_minted_tag_id(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An unmapped tag whose ref collides with another tag's mapped ID gets a
    minted ID such as ``phishing-2`` in its file; duration imports resolve
    that name to it, and the mapped ID still names the mapped tag."""
    assert svc_role.workspace_id is not None
    mapped = CaseTag(
        workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing"
    )
    session.add(mapped)
    await session.flush()
    # The first push maps the tag to source ID "phishing"; a rename then frees
    # its ref for a new, unmapped tag.
    await WorkspaceSyncService(session=session, role=svc_role).project_workspace()
    mapped.name = "Phishing email"
    mapped.ref = "phishing-email"
    unmapped = CaseTag(
        workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing"
    )
    session.add(unmapped)
    await session.flush()

    names = await _load_names(WorkspaceSyncService(session=session, role=svc_role))

    assert names.tags.source_ids[mapped.id] == "phishing"
    minted = names.tags.source_ids[unmapped.id]
    assert minted != "phishing"
    assert names.tags.local_ids[minted] == unmapped.id
    assert names.tags.local_ids["phishing"] == mapped.id


@pytest.mark.anyio
async def test_duration_names_prefer_a_ref_over_a_minted_tag_id(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A name minted for one unmapped tag can equal another tag's ref; the
    tag import resolves that name by ref, so duration imports must too."""
    assert svc_role.workspace_id is not None
    mapped = CaseTag(
        workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing"
    )
    session.add(mapped)
    await session.flush()
    await WorkspaceSyncService(session=session, role=svc_role).project_workspace()
    mapped.name = "Phishing email"
    mapped.ref = "phishing-email"
    unmapped = CaseTag(
        workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing"
    )
    second = CaseTag(
        workspace_id=svc_role.workspace_id, name="Phishing 2", ref="phishing-2"
    )
    session.add_all([unmapped, second])
    await session.flush()

    names = await _load_names(WorkspaceSyncService(session=session, role=svc_role))

    # "phishing" is mapped, so the unmapped tag is minted "phishing-2", which
    # is also the second tag's ref: the ref wins, as in the tag import.
    assert names.tags.source_ids[unmapped.id] == "phishing-2"
    assert names.tags.local_ids["phishing-2"] == second.id
    assert names.tags.local_ids["phishing"] == mapped.id


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_change_anchor_on_a_locally_renamed_tag_names_its_synced_id(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A local rename changes a synced tag's ref, but its file keeps the
    mapped source ID; a change anchor on it names that ID too, so the push
    pulls back into this workspace and into another."""
    assert svc_role.workspace_id is not None
    tag = CaseTag(workspace_id=svc_role.workspace_id, name="Phishing", ref="phishing")
    session.add(tag)
    await session.flush()
    name = "qa_time_to_phishing"
    session.add(
        CaseDurationDefinition(
            workspace_id=svc_role.workspace_id,
            name=name,
            **anchor_columns(
                StoredAnchor(
                    CaseDurationChangeAnchor(field=f"tag:{tag.id}", to_values=[True])
                ),
                "start",
            ),
            **anchor_columns(
                StoredAnchor(
                    CaseDurationEventAnchor(event_type=CaseEventType.CASE_CLOSED)
                ),
                "end",
            ),
        )
    )
    await session.flush()
    source = WorkspaceSyncService(session=session, role=svc_role)
    # The first push maps the tag to source ID "phishing".
    await source.project_workspace()
    tag.name = "Phishing email"
    tag.ref = "phishing-email"
    await session.flush()

    files = dict((await source.project_workspace(create_missing_mappings=False)).files)
    bundle = yaml.safe_load(files[f"{CASE_TAG_ROOT}/_all.yml"])
    assert [entry["id"] for entry in bundle["tags"]] == ["phishing"]
    duration_path = f"{CASE_DURATION_ROOT}/{name}.yml"
    assert yaml.safe_load(files[duration_path])["start"]["field"] == "tag:phishing"

    # A preview of the push's own files shows no duration change.
    snapshot, diagnostics = await source.parse_files(files, commit_sha="r" * 40)
    assert diagnostics == []
    diffs = await source._resource_diffs_for_pull(snapshot, sync_schedules=False)
    assert [diff for diff in diffs if diff.source_path == duration_path] == []

    # Pulling back into this workspace resets the tag's ref to its source ID.
    await _pull_files(session, svc_role, files, commit_sha="r" * 40)
    await session.refresh(tag)
    assert tag.ref == "phishing"
    duration = await _duration_named(session, svc_role.workspace_id, name)
    assert duration.start_anchor is not None
    assert duration.start_anchor["field"] == f"tag:{tag.id}"

    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="Renamed tag target",
        repo_url="git+ssh://git@github.com/TracecatHQ/renamed-tag.git",
    )
    await _pull_files(session, target_role, files, commit_sha="s" * 40)
    target_tag = await session.scalar(
        select(CaseTag).where(
            CaseTag.workspace_id == target_role.workspace_id, CaseTag.ref == "phishing"
        )
    )
    assert target_tag is not None and target_tag.id != tag.id
    target_duration = await _duration_named(session, target_role.workspace_id, name)
    assert target_duration.start_anchor is not None
    assert target_duration.start_anchor["field"] == f"tag:{target_tag.id}"


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_change_anchor_on_a_dropdown_whose_ref_is_not_a_path_segment(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A dropdown's free-text ref is written as the sanitized source ID its
    file uses; a change anchor on it names that ID and round-trips."""
    assert svc_role.workspace_id is not None
    dropdown = CaseDropdownDefinition(
        workspace_id=svc_role.workspace_id, name="Risk tier", ref="Risk Tier"
    )
    session.add(dropdown)
    await session.flush()
    high = CaseDropdownOption(definition_id=dropdown.id, label="High", ref="high")
    session.add(high)
    await session.flush()
    name = "qa_time_to_high_risk"
    session.add(
        CaseDurationDefinition(
            workspace_id=svc_role.workspace_id,
            name=name,
            **anchor_columns(
                StoredAnchor(
                    CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED)
                ),
                "start",
            ),
            **anchor_columns(
                StoredAnchor(
                    CaseDurationChangeAnchor(
                        field=f"dropdown:{dropdown.id}", to_values=[str(high.id)]
                    )
                ),
                "end",
            ),
        )
    )
    await session.flush()
    source = WorkspaceSyncService(session=session, role=svc_role)

    files = dict((await source.project_workspace()).files)
    dropdown_ids = [
        spec["id"]
        for path, text in files.items()
        if path.startswith(f"{CASE_DROPDOWN_ROOT}/")
        and (spec := yaml.safe_load(text) or {}).get("type") == "case_dropdown"
    ]
    assert dropdown_ids == ["Risk-Tier"]
    duration_path = f"{CASE_DURATION_ROOT}/{name}.yml"
    exported = yaml.safe_load(files[duration_path])
    assert exported["end"]["field"] == "dropdown:Risk-Tier"
    assert exported["end"]["to_values"] == ["high"]

    await _pull_files(session, svc_role, files, commit_sha="u" * 40)
    await session.refresh(dropdown)
    assert dropdown.ref == "Risk-Tier"
    duration = await _duration_named(session, svc_role.workspace_id, name)
    assert duration.end_anchor is not None
    assert duration.end_anchor["field"] == f"dropdown:{dropdown.id}"
    assert duration.end_anchor["to_values"] == [str(high.id)]

    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="Risk tier target",
        repo_url="git+ssh://git@github.com/TracecatHQ/risk-tier.git",
    )
    await _pull_files(session, target_role, files, commit_sha="v" * 40)
    target_dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == target_role.workspace_id,
            CaseDropdownDefinition.ref == "Risk-Tier",
        )
    )
    assert target_dropdown is not None
    target_high = await session.scalar(
        select(CaseDropdownOption).where(
            CaseDropdownOption.definition_id == target_dropdown.id,
            CaseDropdownOption.ref == "high",
        )
    )
    assert target_high is not None
    target_duration = await _duration_named(session, target_role.workspace_id, name)
    assert target_duration.end_anchor is not None
    assert target_duration.end_anchor["field"] == f"dropdown:{target_dropdown.id}"
    assert target_duration.end_anchor["to_values"] == [str(target_high.id)]
    target = WorkspaceSyncService(session=session, role=target_role)
    target_files = (await target.project_workspace(create_missing_mappings=False)).files
    assert yaml.safe_load(target_files[duration_path]) == exported


@pytest.mark.anyio
@pytest.mark.usefixtures("case_duration_move_done")
async def test_one_pull_adds_a_dropdown_option_and_a_duration_on_it(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A pull that adds an option to a synced dropdown and a duration on that
    option resolves the new option: the dropdown import loaded the old option
    list into the session, and refs must come from the database instead."""
    assert svc_role.workspace_id is not None
    dropdown = CaseDropdownDefinition(
        workspace_id=svc_role.workspace_id, name="Tier", ref="tier"
    )
    session.add(dropdown)
    await session.flush()
    session.add(CaseDropdownOption(definition_id=dropdown.id, label="Gold", ref="gold"))
    await session.flush()
    source = WorkspaceSyncService(session=session, role=svc_role)
    files = dict((await source.project_workspace(create_missing_mappings=False)).files)

    target_role = await _create_workspace_role(
        session,
        source_role=svc_role,
        workspace_name="Dropdown option target",
        repo_url="git+ssh://git@github.com/TracecatHQ/duration-options.git",
    )
    target = WorkspaceSyncService(session=session, role=target_role)
    importer = WorkspaceResourceImportService(session=session, role=target_role)
    snapshot, diagnostics = await target.parse_files(files, commit_sha="f" * 40)
    assert diagnostics == []
    await importer.import_non_workflow_resources(snapshot.spec)

    # One commit adds option "platinum" and a duration that ends on it.
    dropdown_path = next(
        path
        for path, text in files.items()
        if path.endswith(".yml")
        and (yaml.safe_load(text) or {}).get("type") == "case_dropdown"
    )
    dropdown_spec = yaml.safe_load(files[dropdown_path])
    gold_spec = next(
        option for option in dropdown_spec["options"] if option["ref"] == "gold"
    )
    dropdown_spec["options"].append(
        {**gold_spec, "ref": "platinum", "label": "Platinum"}
    )
    files[dropdown_path] = _yaml(dropdown_spec)
    files[f"{CASE_DURATION_ROOT}/qa_time_to_platinum.yml"] = _yaml(
        {
            "version": 2,
            "type": "case_duration",
            "id": "qa_time_to_platinum",
            "name": "qa_time_to_platinum",
            "start": {"event": "case_created"},
            "end": {
                "kind": "change",
                "field": "dropdown:tier",
                "to_values": ["platinum"],
            },
        }
    )
    snapshot, diagnostics = await target.parse_files(files, commit_sha="a" * 40)
    assert diagnostics == []
    await importer.import_non_workflow_resources(snapshot.spec)

    target_dropdown = await session.scalar(
        select(CaseDropdownDefinition).where(
            CaseDropdownDefinition.workspace_id == target_role.workspace_id,
            CaseDropdownDefinition.ref == "tier",
        )
    )
    assert target_dropdown is not None
    platinum = await session.scalar(
        select(CaseDropdownOption).where(
            CaseDropdownOption.definition_id == target_dropdown.id,
            CaseDropdownOption.ref == "platinum",
        )
    )
    assert platinum is not None
    duration = await session.scalar(
        select(CaseDurationDefinition).where(
            CaseDurationDefinition.workspace_id == target_role.workspace_id,
            CaseDurationDefinition.name == "qa_time_to_platinum",
        )
    )
    assert duration is not None and duration.end_anchor is not None
    assert duration.end_anchor["to_values"] == [str(platinum.id)]


@pytest.mark.anyio
async def test_duration_names_see_options_added_after_the_dropdown_loaded(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """The dropdown import loads a dropdown's options, then adds and deletes
    option rows in the same session; duration names must read the database,
    not that loaded, stale collection."""
    assert svc_role.workspace_id is not None
    dropdown = CaseDropdownDefinition(
        workspace_id=svc_role.workspace_id, name="Tier", ref="tier"
    )
    session.add(dropdown)
    await session.flush()
    old = CaseDropdownOption(definition_id=dropdown.id, label="Old", ref="old")
    session.add(old)
    await session.flush()
    loaded = await session.scalar(
        select(CaseDropdownDefinition)
        .where(CaseDropdownDefinition.id == dropdown.id)
        .options(selectinload(CaseDropdownDefinition.options))
    )
    assert loaded is not None and [option.ref for option in loaded.options] == ["old"]
    new = CaseDropdownOption(definition_id=dropdown.id, label="New", ref="new")
    session.add(new)
    await session.delete(old)
    await session.flush()

    names = await _load_names(WorkspaceSyncService(session=session, role=svc_role))

    assert names.option_ids[dropdown.id] == {"new": str(new.id)}


@pytest.mark.anyio
async def test_case_duration_import_rejects_an_unknown_tag(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DURATION_ROOT}/qa_time_to_tag.yml": _yaml(
            {
                "version": 2,
                "type": "case_duration",
                "id": "qa_time_to_tag",
                "name": "qa_time_to_tag",
                "start": {"event": "case_created"},
                "end": {"kind": "change", "field": "tag:missing", "to_values": [True]},
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="e" * 40)
    assert diagnostics == []

    with pytest.raises(TracecatValidationError, match="tag 'missing'"):
        await WorkspaceResourceImportService(
            session=session, role=svc_role
        ).import_non_workflow_resources(snapshot.spec)


def test_case_duration_spec_needs_version_2_for_change_anchors() -> None:
    with pytest.raises(ValidationError, match="need version: 2"):
        CaseDurationResourceSpec.model_validate(
            {
                "version": 1,
                "id": "qa",
                "name": "qa",
                "start": {"kind": "change", "field": "status"},
                "end": {"event": "case_closed"},
            }
        )


@pytest.mark.anyio
async def test_table_import_rejects_multiple_unique_columns(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/qa_multi_unique/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_multi_unique",
                "name": "qa_multi_unique",
                "columns": [
                    {"name": "indicator", "type": "text", "unique": True},
                    {"name": "source", "type": "text", "unique": True},
                ],
            }
        ),
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="k" * 40)

    assert diagnostics == []
    with pytest.raises(ValueError, match="at most one unique column"):
        await WorkspaceResourceImportService(
            session=session,
            role=svc_role,
        ).import_non_workflow_resources(snapshot.spec)


@pytest.mark.anyio
async def test_table_specs_reject_runtime_row_fields(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/qa_non_unique/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_non_unique",
                "name": "qa_non_unique",
                "columns": [{"name": "indicator", "type": "text"}],
                "rows_path": "rows.jsonl",
            }
        ),
        f"{TABLE_ROOT}/qa_non_unique/rows.jsonl": "\n".join(
            [
                json.dumps({"indicator": "alpha"}, sort_keys=True),
                json.dumps({"indicator": "beta"}, sort_keys=True),
            ]
        )
        + "\n",
    }
    snapshot, diagnostics = await service.parse_files(files, commit_sha="v" * 40)

    assert snapshot.spec.tables == {}
    assert len(diagnostics) == 1
    assert diagnostics[0].workflow_path == f"{TABLE_ROOT}/qa_non_unique/table.yml"
    assert diagnostics[0].error_type == "validation"
    assert "rows_path" in diagnostics[0].message


@pytest.mark.anyio
async def test_table_import_updates_existing_column_metadata(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    first_files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/qa_column_updates/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_column_updates",
                "name": "qa_column_updates",
                "columns": [
                    {"name": "indicator", "type": "text", "unique": True},
                    {"name": "status", "type": "text"},
                ],
            }
        ),
    }
    second_files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/qa_column_updates/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_column_updates",
                "name": "qa_column_updates",
                "columns": [
                    {"name": "indicator", "type": "text"},
                    {
                        "name": "status",
                        "type": "select",
                        "nullable": False,
                        "default": "medium",
                        "options": ["low", "medium", "high"],
                        "unique": True,
                    },
                ],
            }
        ),
    }

    first_snapshot, first_diagnostics = await service.parse_files(
        first_files,
        commit_sha="x" * 40,
    )
    second_snapshot, second_diagnostics = await service.parse_files(
        second_files,
        commit_sha="y" * 40,
    )

    assert first_diagnostics == []
    assert second_diagnostics == []
    importer = WorkspaceResourceImportService(session=session, role=svc_role)
    await importer.import_non_workflow_resources(first_snapshot.spec)
    await importer.import_non_workflow_resources(second_snapshot.spec)

    table_service = BaseTablesService(session=session, role=svc_role)
    table = await table_service.get_table_by_name("qa_column_updates")
    await session.refresh(table, ["columns"])
    columns = {column.name: column for column in table.columns}
    status = columns["status"]
    assert status.type == "SELECT"
    assert status.nullable is False
    assert status.default == "medium"
    assert status.options == ["low", "medium", "high"]
    assert set(await table_service.get_index(table)) == {"status"}


@pytest.mark.anyio
async def test_table_import_rejects_columns_removed_from_git_spec(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service = WorkspaceSyncService(session=session, role=svc_role)
    first_files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/qa_column_removals/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_column_removals",
                "name": "qa_column_removals",
                "columns": [
                    {"name": "indicator", "type": "text"},
                    {"name": "status", "type": "text"},
                ],
            }
        ),
    }
    second_files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/qa_column_removals/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_column_removals",
                "name": "qa_column_removals",
                "columns": [{"name": "indicator", "type": "text"}],
            }
        ),
    }

    first_snapshot, first_diagnostics = await service.parse_files(
        first_files,
        commit_sha="a" * 40,
    )
    second_snapshot, second_diagnostics = await service.parse_files(
        second_files,
        commit_sha="b" * 40,
    )

    assert first_diagnostics == []
    assert second_diagnostics == []
    importer = WorkspaceResourceImportService(session=session, role=svc_role)
    await importer.import_non_workflow_resources(first_snapshot.spec)
    with pytest.raises(ValueError, match="status"):
        await importer.import_non_workflow_resources(second_snapshot.spec)

    table = await BaseTablesService(session=session, role=svc_role).get_table_by_name(
        "qa_column_removals"
    )
    await session.refresh(table, ["columns"])
    assert {column.name for column in table.columns} == {"indicator", "status"}


async def _enable_org_catalog(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    model_provider: str,
    model_name: str,
    custom_provider_id: uuid.UUID | None = None,
) -> AgentCatalog:
    assert org_id is not None
    catalog = AgentCatalog(
        organization_id=org_id,
        custom_provider_id=custom_provider_id,
        model_provider=model_provider,
        model_name=model_name,
    )
    session.add(catalog)
    await session.flush()
    session.add(
        AgentModelAccess(
            organization_id=org_id,
            workspace_id=None,
            catalog_id=catalog.id,
        )
    )
    await session.flush()
    return catalog


async def _enable_duplicate_catalog_candidates(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    model_provider: str,
    model_name: str,
) -> list[AgentCatalog]:
    """Enable two custom-provider rows sharing one portable model identity."""
    assert org_id is not None
    catalogs: list[AgentCatalog] = []
    for index in (1, 2):
        provider = AgentCustomProvider(
            organization_id=org_id,
            display_name=f"QA catalog provider {index}",
            base_url=f"https://provider-{index}.models.example.com/v1",
        )
        session.add(provider)
        await session.flush()
        catalogs.append(
            await _enable_org_catalog(
                session,
                org_id=org_id,
                custom_provider_id=provider.id,
                model_provider=model_provider,
                model_name=model_name,
            )
        )
    return catalogs


async def _imported_workflow_action_args(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID | None,
    workflow_alias: str,
    action_type: str,
) -> dict[str, Any]:
    """Return the persisted YAML args for one imported workflow action."""
    assert workspace_id is not None
    workflow = await session.scalar(
        select(Workflow).where(
            Workflow.workspace_id == workspace_id,
            Workflow.alias == workflow_alias,
        )
    )
    assert workflow is not None
    action = await session.scalar(
        select(Action).where(
            Action.workflow_id == workflow.id,
            Action.type == action_type,
        )
    )
    assert action is not None
    args = yaml.safe_load(action.inputs)
    assert isinstance(args, dict)
    return args


async def _create_mcp_integration(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID | None,
    slug: str,
    name: str,
    server_type: str = "http",
    auth_type: MCPAuthType = MCPAuthType.OAUTH2,
) -> MCPIntegration:
    """Create one workspace-local MCP integration row."""
    assert workspace_id is not None
    integration = MCPIntegration(
        workspace_id=workspace_id,
        slug=slug,
        name=name,
        server_type=server_type,
        auth_type=auth_type,
    )
    session.add(integration)
    await session.flush()
    return integration


def _mcp_fields(
    integration_id: uuid.UUID | str,
    *,
    slug: str,
    server_type: str = "http",
    auth_type: str = "OAUTH2",
    name: str | None = None,
) -> dict[str, Any]:
    """Build canonical MCP ids plus their optional correlation hints."""
    return {
        "mcp_integrations": [str(integration_id)],
        "mcp_integration_hints": {
            str(integration_id): _mcp_hint(
                slug=slug,
                server_type=server_type,
                auth_type=auth_type,
                name=name,
            )
        },
    }


def _mcp_hint(
    *,
    slug: str,
    server_type: str = "http",
    auth_type: str = "OAUTH2",
    name: str | None = None,
) -> dict[str, Any]:
    """Build one portable MCP integration identity hint."""
    return {
        "slug": slug,
        "server_type": server_type,
        "auth_type": auth_type,
        "name": name,
    }


def _mcp_entry_ids(entries: list[str]) -> list[str]:
    """Return normalized MCP integration ids from a version spec."""
    return entries


def _patch_yaml_file(
    files: dict[str, str],
    path: str,
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    spec: dict[str, Any] = yaml.safe_load(files[path])
    spec.update(updates)
    files[path] = _yaml(spec)
    return spec


async def _set_workspace_git_repo_url(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    repo_url: str,
    provider: VcsProvider = VcsProvider.GITHUB,
) -> None:
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == workspace_id)
    )
    assert workspace is not None
    workspace.settings = {
        **(workspace.settings or {}),
        "git_provider": provider,
        "git_repo_url": repo_url,
    }
    session.add(workspace)
    await session.flush()


async def _create_workspace_role(
    session: AsyncSession,
    *,
    source_role: Role,
    workspace_name: str,
    repo_url: str,
    provider: VcsProvider = VcsProvider.GITHUB,
) -> Role:
    assert source_role.organization_id is not None
    workspace = Workspace(
        name=workspace_name,
        organization_id=source_role.organization_id,
        settings={"git_provider": provider, "git_repo_url": repo_url},
    )
    session.add(workspace)
    await session.flush()
    return source_role.model_copy(update={"workspace_id": workspace.id})


async def _legacy_upgrade_harness(
    session: AsyncSession,
    *,
    source_role: Role,
    repo_name: str,
    target_workspace_name: str,
    legacy_files: dict[str, str],
) -> LegacyUpgradeHarness:
    """Create source/target services that share a seeded legacy fake repo."""
    assert source_role.workspace_id is not None
    repo_url = f"git+ssh://git@github.com/TracecatHQ/{repo_name}.git"
    git_url = GitUrl(host="github.com", org="TracecatHQ", repo=repo_name)
    fake_vcs = FakeVcsServer()
    await _set_workspace_git_repo_url(
        session,
        workspace_id=source_role.workspace_id,
        repo_url=repo_url,
    )
    target_role = await _create_workspace_role(
        session,
        source_role=source_role,
        workspace_name=target_workspace_name,
        repo_url=repo_url,
    )
    source_service = WorkspaceSyncService(
        session=session,
        role=source_role,
        transport_factory=fake_vcs.transport_factory,
    )
    target_service = WorkspaceSyncService(
        session=session,
        role=target_role,
        transport_factory=fake_vcs.transport_factory,
    )
    seed_transport = fake_vcs.transport_factory(
        VcsProvider.GITHUB,
        session=session,
        role=source_role,
    )
    legacy_commit = await seed_transport.write_files(
        url=git_url,
        files=legacy_files,
        message="Seed legacy workflow sync repository",
        branch="main",
        create_pr=False,
    )
    assert legacy_commit.sha is not None
    return LegacyUpgradeHarness(
        git_url=git_url,
        fake_vcs=fake_vcs,
        source_service=source_service,
        target_service=target_service,
        target_role=target_role,
        legacy_commit_sha=legacy_commit.sha,
    )


async def _import_expanded_non_workflow_resources(
    session: AsyncSession,
    *,
    role: Role,
    service: WorkspaceSyncService,
) -> None:
    """Write the expanded non-workflow fixture into one workspace's DB."""
    snapshot, diagnostics = await service.parse_files(
        _expanded_full_git_tree(include_schedules=False),
        commit_sha="e" * 40,
    )
    assert diagnostics == []
    await WorkspaceResourceImportService(
        session=session,
        role=role,
    ).import_non_workflow_resources(snapshot.spec)


async def _assert_projected_workspaces_match(
    source_service: WorkspaceSyncService,
    target_service: WorkspaceSyncService,
) -> None:
    """Compare canonical sync files, not DB IDs or other local-only state.

    Each service projects under the provider it was constructed with.
    """
    source_projection = await source_service.project_workspace(
        create_missing_mappings=False
    )
    target_projection = await target_service.project_workspace(
        create_missing_mappings=False
    )
    assert target_projection.files == source_projection.files


async def _mapping_for(
    session: AsyncSession,
    *,
    role: Role,
    resource_type: SyncResourceType,
    source_id: str,
    provider: VcsProvider = VcsProvider.GITHUB,
) -> WorkspaceSyncResourceMapping | None:
    """Look up a workspace's sync mapping for one Git source identifier."""
    workspace_id = role.workspace_id
    assert workspace_id is not None
    return await session.scalar(
        select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == workspace_id,
            WorkspaceSyncResourceMapping.provider == provider.value,
            WorkspaceSyncResourceMapping.resource_type == resource_type.value,
            WorkspaceSyncResourceMapping.source_id == source_id,
        )
    )


async def _assert_mapping_targets(
    session: AsyncSession,
    *,
    role: Role,
    resource_type: SyncResourceType,
    source_id: str,
    local_id: uuid.UUID,
    provider: VcsProvider = VcsProvider.GITHUB,
) -> None:
    """Assert a sync mapping exists and points at the expected local row."""
    mapping = await _mapping_for(
        session,
        role=role,
        resource_type=resource_type,
        source_id=source_id,
        provider=provider,
    )
    assert mapping is not None
    assert mapping.local_id == local_id


async def _mutate_source_workspace_for_roundtrip_update(
    session: AsyncSession,
    *,
    role: Role,
) -> None:
    assert role.workspace_id is not None
    table = await session.scalar(
        select(Table).where(
            Table.workspace_id == role.workspace_id,
            Table.name == "qa_indicators",
        )
    )
    assert table is not None
    await BaseTablesService(session=session, role=role).update_table(
        table,
        TableUpdate(name="qa_indicators_roundtrip"),
    )

    tag = await session.scalar(
        select(CaseTag).where(
            CaseTag.workspace_id == role.workspace_id,
            CaseTag.ref == "qa-alert",
        )
    )
    assert tag is not None
    tag.name = "QA alert roundtrip"

    variable = await session.scalar(
        select(WorkspaceVariable).where(
            WorkspaceVariable.workspace_id == role.workspace_id,
            WorkspaceVariable.name == "qa_config",
            WorkspaceVariable.environment == "default",
        )
    )
    assert variable is not None
    variable.name = "qa_config_roundtrip"
    variable.description = "QA config variable updated by roundtrip"

    session.add(
        CaseTag(
            workspace_id=role.workspace_id,
            ref="roundtrip-followup",
            name="Roundtrip followup",
            color="#444CE7",
        )
    )
    await session.flush()


def _legacy_workflow_only_git_tree() -> dict[str, str]:
    """Old sync repository layout: workflow YAML files only, no manifest.

    Models a parent (``qa-root``) that invokes a child (``qa-child``) by alias so
    the seed exercises cross-workflow references, the trickiest thing to preserve
    across an upgrade.
    """
    return {
        f"{WORKFLOW_ROOT}/qa-root/definition.yml": _legacy_workflow_yaml(
            _workflow_spec(
                source_id="qa-root",
                title="qa-root-orchestrator",
                alias="qa-root",
                folder_path="QA/Root",
                actions=[
                    {
                        "ref": "execute_child",
                        "action": "core.workflow.execute",
                        "args": {"workflow_alias": "qa-child"},
                    }
                ],
            )
        ),
        f"{WORKFLOW_ROOT}/qa-child/definition.yml": _legacy_workflow_yaml(
            _workflow_spec(
                source_id="qa-child",
                title="qa-child-enrichment",
                alias="qa-child",
                folder_path="QA/Children",
                actions=[
                    {
                        "ref": "enrich",
                        "action": "core.transform.reshape",
                        "args": {"value": "${{ TRIGGER.indicator }}"},
                    }
                ],
            )
        ),
    }


def _legacy_workflow_yaml(spec: dict[str, Any]) -> str:
    """Downgrade a modern workflow spec into the legacy on-disk shape.

    Legacy files predate the expanded format, so strip the fields it added
    (``version``/``type``) and rewrite ``id`` into the old ``wf_<hex>`` form
    instead of the prefixed-ULID used today. Copy first so the caller's spec is
    left untouched.
    """
    legacy = deepcopy(spec)
    legacy.pop("version", None)
    legacy.pop("type", None)
    legacy["id"] = "wf_" + "".join(char for char in spec["id"] if char.isalnum())
    return _yaml(legacy)


def _agent_preset_git_tree(
    *,
    source_id: str,
    slug: str,
    name: str,
    instructions: str | None = None,
    version_number: int = 1,
    use_in_chat: bool | None = None,
    is_workspace_default: bool | None = None,
) -> dict[str, str]:
    del version_number
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": source_id,
                "slug": slug,
                "name": name,
                "instructions": instructions,
                **({"use_in_chat": use_in_chat} if use_in_chat is not None else {}),
                **(
                    {"is_workspace_default": is_workspace_default}
                    if is_workspace_default is not None
                    else {}
                ),
            }
        ),
    }


@contextmanager
def _serve_remote_commits(
    service: WorkspaceSyncService, *commits: tuple[str, dict[str, str]]
) -> Iterator[None]:
    """Serve each (commit SHA, files) pair as the next remote tree read by pull."""
    snapshots = [
        VcsTreeSnapshot(commit_sha=sha, tree_sha=f"tree-{index}", files=files)
        for index, (sha, files) in enumerate(commits, start=1)
    ]
    transport = AsyncMock()
    if len(snapshots) == 1:
        transport.read_files.return_value = snapshots[0]
    else:
        transport.read_files.side_effect = snapshots
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-qa")
    )
    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        yield


def _combined_git_tree(*trees: dict[str, str]) -> dict[str, str]:
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for tree in trees:
        files.update(
            {
                path: content
                for path, content in tree.items()
                if path != MANIFEST_FILENAME
            }
        )
    return files


def _case_dropdown_git_tree(
    *,
    source_id: str,
    name: str,
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DROPDOWN_ROOT}/{source_id}.yml": _yaml(
            {
                "version": 1,
                "type": "case_dropdown",
                "id": source_id,
                "name": name,
                "options": [],
            }
        ),
    }


def _table_git_tree(
    *,
    source_id: str,
    name: str,
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{TABLE_ROOT}/{source_id}/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": source_id,
                "name": name,
                "columns": [{"name": "indicator", "type": "text", "unique": True}],
            }
        ),
    }


def _case_duration_git_tree(
    *,
    source_id: str,
    name: str,
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_DURATION_ROOT}/{source_id}.yml": _yaml(
            {
                "version": 1,
                "type": "case_duration",
                "id": source_id,
                "name": name,
                "start": {"event": "case_created", "selection": "first"},
                "end": {"event": "status_changed", "selection": "first"},
            }
        ),
    }


def _case_field_git_tree(
    *,
    source_id: str,
    name: str,
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_FIELD_ROOT}/{source_id}.yml": _yaml(
            {
                "version": 1,
                "type": "case_field",
                "id": source_id,
                "name": name,
                "field_type": "text",
                "kind": "short_text",
            }
        ),
    }


def _skill_git_tree(
    *,
    source_id: str,
    slug: str,
    name: str,
) -> dict[str, str]:
    content = (
        f"---\nname: {name}\n"
        "description: Deterministic enrichment helper\n---\n"
        "# QA Enrichment Skill\n"
    )
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{SKILL_ROOT}/{source_id}/skill.yml": _yaml(
            {
                "version": 1,
                "type": "skill",
                "id": source_id,
                "slug": slug,
                "name": name,
                "description": "Deterministic enrichment helper",
                "files": [
                    {
                        "path": "SKILL.md",
                        "sha256": hashlib.sha256(content.encode()).hexdigest(),
                    }
                ],
            }
        ),
        f"{SKILL_ROOT}/{source_id}/files/SKILL.md": content,
    }


def _versioned_agent_skill_git_tree() -> dict[str, str]:
    """Build desired head state where two presets attach the same skill head."""
    skill_content = (
        "---\nname: skill-a-current\n"
        "description: Versioned skill fixture\n---\n"
        "# Skill A\n\nCurrent behavior.\n"
    )

    def preset(source_id: str, name: str) -> dict[str, str]:
        return {
            f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml": _yaml(
                {
                    "version": 2,
                    "type": "agent_preset",
                    "id": source_id,
                    "slug": source_id,
                    "name": name,
                    "instructions": "Use the current skill-a head.",
                    "skills": [{"slug": "skill-a"}],
                    "subagents": [],
                    "model_name": "gpt-5.5",
                    "model_provider": "openai",
                }
            )
        }

    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{SKILL_ROOT}/skill-a/skill.yml": _yaml(
            {
                "version": 1,
                "type": "skill",
                "id": "skill-a",
                "slug": "skill-a",
                "name": "skill-a-current",
                "description": "Versioned skill fixture",
                "files": [
                    {
                        "path": "SKILL.md",
                        "sha256": hashlib.sha256(skill_content.encode()).hexdigest(),
                    }
                ],
            }
        ),
        f"{SKILL_ROOT}/skill-a/files/SKILL.md": skill_content,
        **preset("agent-x", "Agent X"),
        **preset("agent-y", "Agent Y"),
    }
    return dict(sorted(files.items()))


def _head_subagent_git_tree() -> dict[str, str]:
    """Build desired head state where a parent attaches a child preset head."""
    return dict(
        sorted(
            {
                MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
                f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml": _yaml(
                    {
                        "version": 1,
                        "type": "agent_preset",
                        "id": "qa-triage-parent",
                        "slug": "qa-triage-parent",
                        "name": "QA triage parent",
                        "instructions": "Delegate to the evidence child.",
                        "skills": [],
                        "subagents": [{"slug": "qa-evidence-child"}],
                        "model_name": "gpt-5.5",
                        "model_provider": "openai",
                    }
                ),
                f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml": _yaml(
                    {
                        "version": 1,
                        "type": "agent_preset",
                        "id": "qa-evidence-child",
                        "slug": "qa-evidence-child",
                        "name": "QA evidence child",
                        "instructions": "Collect current evidence.",
                        "skills": [],
                        "subagents": [],
                        "model_name": "gpt-5.5",
                        "model_provider": "openai",
                    }
                ),
            }.items()
        )
    )


def _workflow_agent_head_git_tree() -> dict[str, str]:
    """Build desired head state for a workflow and its preset dependencies."""
    skill_content = (
        "---\nname: skill-a-current\n"
        "description: Desired skill head fixture\n---\n"
        "# Skill A\n\nCurrent behavior.\n"
    )

    return dict(
        sorted(
            {
                MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
                f"{WORKFLOW_ROOT}/workflow-pins-agent/definition.yml": _yaml(
                    _workflow_spec(
                        source_id="workflow-pins-agent",
                        title="workflow-pins-agent",
                        alias="workflow-pins-agent",
                        folder_path="QA/Root",
                        actions=[
                            {
                                "ref": "triage",
                                "action": "ai.preset_agent",
                                "args": {
                                    "preset_slug": "agent-x",
                                    "prompt": "Use the current preset head.",
                                },
                            }
                        ],
                    )
                ),
                f"{AGENT_PRESET_ROOT}/agent-x/preset.yml": _yaml(
                    {
                        "version": 1,
                        "type": "agent_preset",
                        "id": "agent-x",
                        "slug": "agent-x",
                        "name": "Agent X",
                        "instructions": "Use the current skill-a head.",
                        "skills": [{"slug": "skill-a"}],
                        "subagents": [],
                        "model_name": "gpt-5.5",
                        "model_provider": "openai",
                    }
                ),
                f"{SKILL_ROOT}/skill-a/skill.yml": _yaml(
                    {
                        "version": 1,
                        "type": "skill",
                        "id": "skill-a",
                        "slug": "skill-a",
                        "name": "skill-a-current",
                        "description": "Desired skill head fixture",
                        "files": [
                            {
                                "path": "SKILL.md",
                                "sha256": hashlib.sha256(
                                    skill_content.encode()
                                ).hexdigest(),
                            }
                        ],
                    }
                ),
                f"{SKILL_ROOT}/skill-a/files/SKILL.md": skill_content,
            }.items()
        )
    )


def _workflow_git_tree(
    *,
    source_id: str,
    alias: str,
    title: str,
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{WORKFLOW_ROOT}/{source_id}/definition.yml": _yaml(
            _workflow_spec(
                source_id=source_id,
                title=title,
                alias=alias,
                folder_path="QA/Workflows",
                actions=[
                    {
                        "ref": "reshape",
                        "action": "core.transform.reshape",
                        "args": {"value": "${{ TRIGGER.value }}"},
                    }
                ],
            )
        ),
    }


def _workflow_agent_git_tree(
    *,
    source_id: str,
    alias: str,
    title: str,
    action_ref: str,
    action_args: Mapping[str, Any],
    action_type: str = "ai.agent",
) -> dict[str, str]:
    """Build a Git tree containing one catalog-backed workflow action."""
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{WORKFLOW_ROOT}/{source_id}/definition.yml": _yaml(
            _workflow_spec(
                source_id=source_id,
                title=title,
                alias=alias,
                folder_path="QA/Workflows",
                actions=[
                    {
                        "ref": action_ref,
                        "action": action_type,
                        "args": dict(action_args),
                    }
                ],
            )
        ),
    }


def _simple_resource_rename_git_tree(
    *,
    tag_name: str,
    dropdown_name: str,
    duration_name: str,
    variable_name: str,
    secret_name: str,
) -> dict[str, str]:
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{CASE_TAG_ROOT}/qa-alert.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "qa-alert",
                "name": tag_name,
                "color": "#D92D20",
            }
        ),
        f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml": _yaml(
            {
                "version": 1,
                "type": "case_dropdown",
                "id": "qa_resolution_reason",
                "name": dropdown_name,
                "options": [],
            }
        ),
        f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml": _yaml(
            {
                "version": 1,
                "type": "case_duration",
                "id": "qa_time_to_triage",
                "name": duration_name,
                "start": {"event": "case_created", "selection": "first"},
                "end": {"event": "status_changed", "selection": "first"},
            }
        ),
        f"{VARIABLE_ROOT}/default/qa_config.yml": _yaml(
            {
                "version": 1,
                "type": "variable",
                "id": "default/qa_config",
                "name": variable_name,
                "environment": "default",
                "keys": ["mode"],
            }
        ),
        f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml": _yaml(
            {
                "version": 1,
                "type": "secret_metadata",
                "id": "default/qa_threatintel",
                "name": secret_name,
                "environment": "default",
                "secret_type": "custom",
                "keys": ["API_KEY"],
            }
        ),
    }


def _expanded_full_git_tree(*, include_schedules: bool) -> dict[str, str]:
    skill_files = {
        "SKILL.md": (
            "---\nname: qa-enrichment-skill\n"
            "description: Deterministic enrichment helper\n---\n"
            "# QA Enrichment Skill\n\n"
            "Use deterministic enrichment helpers for workspace sync QA.\n"
        ),
        "enrich.py": (
            "def enrich(indicator: str) -> dict[str, str]:\n"
            '    return {"indicator": indicator, "status": "seen"}\n'
        ),
    }
    files = {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{WORKFLOW_ROOT}/qa-root/definition.yml": _yaml(
            _workflow_spec(
                source_id="qa-root",
                title="qa-root-orchestrator",
                alias="qa-root",
                folder_path="QA/Root",
                actions=[
                    {
                        "ref": "execute_child",
                        "action": "core.workflow.execute",
                        "args": {
                            "workflow_alias": "qa-child",
                            "payload": {
                                "indicator": "${{ TRIGGER.indicator }}",
                                "config": "${{ VARS.qa_config }}",
                            },
                        },
                    },
                    {
                        "ref": "triage",
                        "action": "ai.preset_agent",
                        "depends_on": ["execute_child"],
                        "args": {
                            "preset_slug": "qa-triage-parent",
                            "prompt": (
                                "Review ${{ ACTIONS.execute_child.result }} "
                                "with ${{ SECRETS.qa_threatintel.BASE_URL }}."
                            ),
                        },
                    },
                    {
                        "ref": "lookup_indicator",
                        "action": "core.table.lookup",
                        "depends_on": ["execute_child"],
                        "args": {
                            "table": "qa_indicators",
                            "column": "indicator",
                            "value": "${{ TRIGGER.indicator }}",
                        },
                    },
                ],
                include_schedules=include_schedules,
                webhook=True,
                case_trigger=True,
            )
        ),
        f"{WORKFLOW_ROOT}/qa-child/definition.yml": _yaml(
            _workflow_spec(
                source_id="qa-child",
                title="qa-child-enrichment",
                alias="qa-child",
                folder_path="QA/Children",
                actions=[
                    {
                        "ref": "enrich",
                        "action": "core.transform.reshape",
                        "args": {"value": "${{ TRIGGER.indicator }}"},
                    }
                ],
            )
        ),
        f"{WORKFLOW_ROOT}/qa-orphan/definition.yml": _yaml(
            _workflow_spec(
                source_id="qa-orphan",
                title="qa-orphan",
                alias="qa-orphan",
                folder_path="QA/Orphans",
                actions=[
                    {
                        "ref": "noop",
                        "action": "core.transform.reshape",
                        "args": {"value": "orphan"},
                    }
                ],
            )
        ),
        f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "qa-triage-parent",
                "slug": "qa-triage-parent",
                "name": "QA triage parent",
                "folder_path": "QA/Agents",
                "tags": ["qa-sync"],
                "instructions": "Use the enrichment skill and escalate high severity.",
                "tool_approvals": {"tools.qa_enrichment.lookup": "always"},
                "actions": ["tools.qa_enrichment.lookup"],
                "skills": [{"slug": "qa-enrichment-skill"}],
                "subagents": [{"slug": "qa-evidence-child"}],
                "model_name": "gpt-5.5",
                "model_provider": "openai",
                "base_url": "https://models.example.test/v1",
                "output_type": {"type": "json_schema", "name": "qa_triage"},
                "namespaces": ["tools.qa_enrichment"],
                "mcp_integrations": ["qa-mcp"],
                "retries": 4,
                "enable_thinking": False,
                "enable_internet_access": True,
            }
        ),
        f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml": _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": "qa-evidence-child",
                "slug": "qa-evidence-child",
                "name": "QA evidence child",
                "folder_path": "QA/Agents",
                "tags": ["qa-sync"],
                "instructions": "Collect concise evidence.",
                "skills": [],
                "subagents": [],
            }
        ),
        f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml": _yaml(_skill_spec(skill_files)),
        f"{SKILL_ROOT}/qa-enrichment-skill/files/SKILL.md": skill_files["SKILL.md"],
        f"{SKILL_ROOT}/qa-enrichment-skill/files/enrich.py": skill_files["enrich.py"],
        f"{TABLE_ROOT}/qa_indicators/table.yml": _yaml(
            {
                "version": 1,
                "type": "table",
                "id": "qa_indicators",
                "name": "qa_indicators",
                "columns": [
                    {"name": "indicator", "type": "text", "unique": True},
                    {
                        "name": "severity",
                        "type": "select",
                        "options": ["low", "medium", "high"],
                    },
                    {"name": "seen_at", "type": "timestamptz"},
                ],
            }
        ),
        f"{CASE_TAG_ROOT}/qa-alert.yml": _yaml(
            {
                "version": 1,
                "type": "case_tag",
                "id": "qa-alert",
                "name": "qa-alert",
                "color": "#D92D20",
            }
        ),
        f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml": _yaml(
            {
                "version": 1,
                "type": "case_dropdown",
                "id": "qa_resolution_reason",
                "name": "qa_resolution_reason",
                "is_ordered": True,
                "icon_name": "ListChecks",
                "position": 4,
                "required_on_closure": True,
                "options": [
                    {"ref": "benign", "label": "Benign", "position": 0},
                    {"ref": "true_positive", "label": "True positive", "position": 1},
                    {"ref": "needs_review", "label": "Needs review", "position": 2},
                ],
            }
        ),
        f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml": _yaml(
            {
                "version": 1,
                "type": "case_duration",
                "id": "qa_time_to_triage",
                "name": "qa_time_to_triage",
                "start": {"event": "case_created", "selection": "first"},
                "end": {"event": "status_changed", "selection": "first"},
            }
        ),
        f"{CASE_FIELD_ROOT}/qa_external_ref.yml": _yaml(
            {
                "version": 1,
                "type": "case_field",
                "id": "qa_external_ref",
                "name": "qa_external_ref",
                "field_type": "text",
                "kind": "short_text",
            }
        ),
        f"{VARIABLE_ROOT}/default/qa_config.yml": _yaml(
            {
                "version": 1,
                "type": "variable",
                "id": "default/qa_config",
                "name": "qa_config",
                "environment": "default",
                "keys": ["mode", "threshold"],
                "description": "QA config variable",
                "tags": ["qa-sync"],
            }
        ),
        f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml": _yaml(
            {
                "version": 1,
                "type": "secret_metadata",
                "id": "default/qa_threatintel",
                "name": "qa_threatintel",
                "environment": "default",
                "secret_type": "custom",
                "keys": ["API_KEY", "BASE_URL"],
                "tags": ["qa-sync"],
                "description": "QA threat intel credentials",
            }
        ),
    }
    return dict(sorted(files.items()))


def _large_agent_preset_git_tree() -> dict[str, str]:
    files = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for index in range(37):
        source_id = f"generated-agent-{index:02d}"
        name = f"Generated agent {index:02d}"
        files[f"{AGENT_PRESET_ROOT}/{source_id}/preset.yml"] = _yaml(
            {
                "version": 1,
                "type": "agent_preset",
                "id": source_id,
                "slug": source_id,
                "name": name,
                "instructions": f"Handle generated test workload {index:02d}.",
                "skills": [],
                "subagents": [],
            }
        )
    return dict(sorted(files.items()))


def _expanded_selected_git_tree() -> dict[str, str]:
    files = deepcopy(_expanded_full_git_tree(include_schedules=False))
    for path in (
        f"{WORKFLOW_ROOT}/qa-orphan/definition.yml",
        f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml",
        f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml",
        f"{CASE_FIELD_ROOT}/qa_external_ref.yml",
    ):
        del files[path]
    return dict(sorted(files.items()))


def _expected_full_paths() -> set[str]:
    """Paths a push writes for the seed tree; tags move into one bundle."""
    return {
        MANIFEST_FILENAME,
        f"{WORKFLOW_ROOT}/qa-root/definition.yml",
        f"{WORKFLOW_ROOT}/qa-child/definition.yml",
        f"{WORKFLOW_ROOT}/qa-orphan/definition.yml",
        f"{AGENT_PRESET_ROOT}/qa-triage-parent/preset.yml",
        f"{AGENT_PRESET_ROOT}/qa-evidence-child/preset.yml",
        f"{SKILL_ROOT}/qa-enrichment-skill/skill.yml",
        f"{SKILL_ROOT}/qa-enrichment-skill/files/SKILL.md",
        f"{SKILL_ROOT}/qa-enrichment-skill/files/enrich.py",
        f"{TABLE_ROOT}/qa_indicators/table.yml",
        f"{CASE_TAG_ROOT}/_all.yml",
        f"{CASE_DROPDOWN_ROOT}/qa_resolution_reason.yml",
        f"{CASE_DURATION_ROOT}/qa_time_to_triage.yml",
        f"{CASE_FIELD_ROOT}/qa_external_ref.yml",
        f"{VARIABLE_ROOT}/default/qa_config.yml",
        f"{SECRET_METADATA_ROOT}/default/qa_threatintel.yml",
    }


def _workflow_spec(
    *,
    source_id: str,
    title: str,
    alias: str,
    folder_path: str,
    actions: list[dict[str, Any]],
    include_schedules: bool = False,
    webhook: bool = False,
    case_trigger: bool = False,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "version": 1,
        "type": "workflow",
        "id": source_id,
        "alias": alias,
        "folder_path": folder_path,
        "tags": [{"name": "qa-sync"}],
        "definition": {
            "title": title,
            "description": f"{title} workspace sync QA fixture",
            "entrypoint": {"ref": actions[0]["ref"], "expects": {}},
            "actions": actions,
        },
    }
    if webhook:
        spec["webhook"] = {
            "methods": ["POST"],
            "status": "online",
            "include_headers": False,
        }
    if case_trigger:
        spec["case_trigger"] = {
            "status": "online",
            "event_types": ["case_created"],
            "tag_filters": ["qa-alert"],
        }
    if include_schedules:
        spec["schedules"] = [
            {
                "status": "offline",
                "cron": "0 8 * * *",
                "timeout": 300,
            }
        ]
    return spec


def _skill_spec(skill_files: dict[str, str]) -> dict[str, Any]:
    return {
        "version": 1,
        "type": "skill",
        "id": "qa-enrichment-skill",
        "slug": "qa-enrichment-skill",
        "name": "qa-enrichment-skill",
        "description": "Deterministic enrichment helper",
        "files": [
            {
                "path": path,
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            }
            for path, content in sorted(skill_files.items())
        ],
    }


def _assert_secret_metadata_has_no_values(files: dict[str, str]) -> None:
    for path, content in files.items():
        if not path.startswith(f"{SECRET_METADATA_ROOT}/"):
            continue
        secret_spec = yaml.safe_load(content)
        assert "value" not in secret_spec
        assert "values" not in secret_spec
        assert secret_spec["keys"] == ["API_KEY", "BASE_URL"]


def _assert_variable_exports_have_no_values(files: dict[str, str]) -> None:
    for path, content in files.items():
        if not path.startswith(f"{VARIABLE_ROOT}/"):
            continue
        variable_spec = yaml.safe_load(content)
        assert "value" not in variable_spec
        assert "values" not in variable_spec
        assert variable_spec["keys"] == ["mode", "threshold"]


def _yaml(data: dict[str, Any]) -> str:
    payload = dict(data)
    if payload.get("type") in {"agent_preset", "skill"}:
        payload["version"] = 2
    return yaml.safe_dump(payload, sort_keys=False)


# ----- Workflow form block -----

_PNG_DATA_URI = (
    "data:image/png;base64,"
    + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()
)

# JSONB orders object keys by length and then bytewise (a, mm, zeta, model,
# ...), so the author's order below only survives if it is stored separately.
_FORM_EXPECTS: dict[str, Any] = {
    "zeta": {"type": "str", "default": ""},
    "model": {"type": 'enum["mba", "mbp"]'},
    "mm": {"type": "str", "default": ""},
    "justification": {"type": "str"},
    "a": {"type": "bool", "default": False},
    "for_someone_else": {"type": "bool", "default": False},
}

_FORM_BLOCK: dict[str, Any] = {
    "status": "online",
    "title": "Laptop request",
    "success_message": "IT will follow up by email.",
    "layout": [
        {"notice": "Requests are reviewed within 2 business days.", "tone": "info"},
        {
            "field": "model",
            "label": "Choose your laptop",
            "widget": "cards",
            "options": [
                {"value": "mba", "label": "MacBook Air", "image": _PNG_DATA_URI},
                {"value": "mbp", "label": "MacBook Pro 14"},
            ],
        },
        {"field": "justification", "widget": "long_text"},
        {"heading": "Delivery"},
        {"field": "for_someone_else"},
        # Not an input. A push never checks the form, so a pull must store
        # this as written: otherwise renaming an input would block every pull.
        {"field": "not_an_input"},
    ],
}


def _form_workflow_git_tree(form: dict[str, Any] | None) -> dict[str, str]:
    spec = _workflow_spec(
        source_id="laptop-request",
        title="Laptop request workflow",
        alias="laptop-request",
        folder_path="QA/Workflows",
        actions=[
            {
                "ref": "reshape",
                "action": "core.transform.reshape",
                "args": {"value": "${{ TRIGGER.model }}"},
            }
        ],
    )
    spec["definition"]["entrypoint"]["expects"] = _FORM_EXPECTS
    if form is not None:
        spec["form"] = form
    return {
        MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest()),
        f"{WORKFLOW_ROOT}/laptop-request/definition.yml": _yaml(spec),
    }


async def _pull_form_tree(
    session: AsyncSession, role: Role, form: dict[str, Any] | None
) -> tuple[WorkspaceSyncService, Any]:
    """Pull a tree whose one workflow carries this form block."""
    service = WorkspaceSyncService(session=session, role=role)
    commit = hashlib.sha1(repr(form).encode()).hexdigest()
    transport = AsyncMock()
    transport.read_files.return_value = VcsTreeSnapshot(
        commit_sha=commit,
        tree_sha=f"tree-{commit}",
        files=_form_workflow_git_tree(form),
    )
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-qa")
    )
    with (
        patch(
            "tracecat.workspace_sync.service.vcs_transport_for_provider",
            return_value=transport,
        ),
        patch(
            "tracecat.workflow.management.management.RegistryLockService.resolve_lock_with_bindings",
            AsyncMock(return_value=RegistryLock(origins={}, actions={})),
        ),
    ):
        result = await service.pull(options=PullOptions(commit_sha=commit))
    return service, result


async def _only_form(session: AsyncSession, role: Role) -> Form | None:
    return await session.scalar(
        select(Form).where(Form.workspace_id == role.workspace_id)
    )


async def _exported_workflow(service: WorkspaceSyncService) -> dict[str, Any]:
    projection = await service.project_workspace(create_missing_mappings=False)
    path = projection.paths[SyncResourceType.WORKFLOW]["laptop-request"]
    return yaml.safe_load(projection.files[path])


@pytest.mark.anyio
async def test_workflow_form_block_round_trips_as_written(
    session: AsyncSession,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block syncs as written, whether or not it still matches the inputs
    and whatever the forms entitlement; the form stays inert behind the gate."""

    async def entitled(_session: Any, _org_id: Any, entitlement: Entitlement) -> bool:
        return entitlement is not Entitlement.FORMS

    monkeypatch.setattr("tracecat.tiers.access.is_org_entitled", entitled)

    service, result = await _pull_form_tree(session, svc_role, _FORM_BLOCK)

    assert result.success is True
    assert result.diagnostics == []
    form = await _only_form(session, svc_role)
    assert form is not None
    assert form.status == FormStatus.ONLINE
    exported = await _exported_workflow(service)
    assert exported["form"] == _FORM_BLOCK
    # The author's input order survives the trip with the form.
    assert list(exported["definition"]["entrypoint"]["expects"]) == list(_FORM_EXPECTS)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "image",
    ["https://example.com/laptop.png", "data:image/png;base64," + "A" * 400_000],
    ids=["not-a-data-uri", "oversized"],
)
async def test_workflow_form_block_with_a_bad_image_fails_the_pull_unechoed(
    session: AsyncSession,
    svc_role: Role,
    image: str,
) -> None:
    form = deepcopy(_FORM_BLOCK)
    form["layout"][1]["options"][0]["image"] = image

    _, result = await _pull_form_tree(session, svc_role, form)

    assert result.success is False
    [diagnostic] = result.diagnostics
    assert diagnostic.error_type == "validation"
    [error] = diagnostic.details["validation_errors"]
    assert error["loc"][0] == "form"
    # A form can hold large inline images: the diagnostic never echoes them.
    assert "input" not in error
    assert len(repr(diagnostic)) < 5_000
    assert await _only_form(session, svc_role) is None


@pytest.mark.anyio
async def test_pull_without_form_block_clears_the_form_and_keeps_its_submissions(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    service, first = await _pull_form_tree(session, svc_role, _FORM_BLOCK)
    assert first.success is True
    form = await _only_form(session, svc_role)
    assert form is not None
    form_id = form.id
    session.add(
        FormSubmission(
            workspace_id=svc_role.workspace_id,
            form_id=form_id,
            answers={"model": "mba"},
            definition_version=1,
            wf_exec_id="wf-00000000000000000000000000000000/exec-1",
        )
    )
    await session.commit()

    _, second = await _pull_form_tree(session, svc_role, None)

    assert second.success is True
    session.expire_all()
    form = await _only_form(session, svc_role)
    assert form is not None
    assert form.id == form_id
    assert form.status == FormStatus.OFFLINE
    assert stored_form_config(form) == FormConfig()
    submissions = await session.scalars(
        select(FormSubmission).where(FormSubmission.form_id == form_id)
    )
    assert len(submissions.all()) == 1
    # Deleting the block in git removes it: the next push does not write it
    # back, so the workflow no longer shows as modified.
    assert "form" not in await _exported_workflow(service)


@pytest.mark.anyio
async def test_pull_needs_form_scopes_to_create_replace_or_clear_a_form(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A role without form write scopes cannot change a form through a pull."""
    workflow_only = svc_role.model_copy(
        update={"scopes": ADMIN_SCOPES - {"form:create", "form:update"}}
    )

    async def refused(form: dict[str, Any] | None) -> list[str]:
        with pytest.raises(ScopeDeniedError) as exc_info:
            await _pull_form_tree(session, workflow_only, form)
        return exc_info.value.missing_scopes

    # Creating a form is refused, but the workflow alone still pulls.
    assert await refused(_FORM_BLOCK) == ["form:create", "form:update"]
    _, plain = await _pull_form_tree(session, workflow_only, None)
    assert plain.success is True
    assert await _only_form(session, svc_role) is None

    _, created = await _pull_form_tree(session, svc_role, _FORM_BLOCK)
    assert created.success is True
    assert await refused({**_FORM_BLOCK, "title": "Replaced"}) == [
        "form:create",
        "form:update",
    ]
    # A file without the block would take the online form offline. The import
    # decides on the row it would clear, so the whole pull rolls back.
    _, offline = await _pull_form_tree(session, workflow_only, None)
    assert offline.success is False
    [diagnostic] = offline.diagnostics
    assert diagnostic.error_type == "transaction"
    assert "needs form:update" in diagnostic.message
    session.expire_all()
    form = await _only_form(session, svc_role)
    assert form is not None
    assert (form.status, form.title) == (FormStatus.ONLINE, "Laptop request")

    # Once cleared, the form has nothing left for a pull without the block
    # to change, so the workflow pulls again.
    _, cleared = await _pull_form_tree(session, svc_role, None)
    assert cleared.success is True
    _, again = await _pull_form_tree(session, workflow_only, None)
    assert again.success is True


# ----- Pull errors -----

_REMOVED_ACTION = "tools.example.removed"
_PULL_ERROR_COMMIT = "e" * 40


def _workflow_with_action(*, source_id: str, title: str, action: str) -> dict[str, Any]:
    return _workflow_spec(
        source_id=source_id,
        title=title,
        alias=source_id,
        folder_path="Examples",
        actions=[{"ref": "step", "action": action, "args": {}}],
    )


def _missing_action_git_tree() -> dict[str, str]:
    """Two new workflows; the second, in import order, uses a removed action."""
    workflows = [
        _workflow_with_action(
            source_id="example-a-intake",
            title="Example intake",
            action="core.transform.reshape",
        ),
        _workflow_with_action(
            source_id="example-b-enrich",
            title="Example enrich",
            action=_REMOVED_ACTION,
        ),
    ]
    tree = {MANIFEST_FILENAME: canonical_json_text(WorkspaceManifest())}
    for workflow in workflows:
        tree[f"{WORKFLOW_ROOT}/{workflow['id']}/definition.yml"] = _yaml(workflow)
    return tree


async def _pull_missing_action_tree(
    session: AsyncSession, role: Role, *, dry_run: bool
) -> PullResult:
    service = WorkspaceSyncService(session=session, role=role)
    transport = AsyncMock()
    transport.read_files.return_value = VcsTreeSnapshot(
        commit_sha=_PULL_ERROR_COMMIT,
        tree_sha="tree-pull-errors",
        files=_missing_action_git_tree(),
    )
    service._workspace_git_url = AsyncMock(
        return_value=GitUrl(host="github.com", org="TracecatHQ", repo="git-sync-qa")
    )
    with patch(
        "tracecat.workspace_sync.service.vcs_transport_for_provider",
        return_value=transport,
    ):
        return await service.pull(
            options=PullOptions(commit_sha=_PULL_ERROR_COMMIT, dry_run=dry_run)
        )


@pytest.mark.anyio
@pytest.mark.usefixtures("registry_version_with_manifest")
async def test_pull_dry_run_names_workflow_and_action_missing_from_registry(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A dry run fails on a new workflow whose action is in no registry, naming both."""
    result = await _pull_missing_action_tree(session, svc_role, dry_run=True)

    assert result.success is False
    [diagnostic] = result.diagnostics
    assert diagnostic.error_type == "dependency"
    assert diagnostic.workflow_title == "Example enrich"
    assert diagnostic.message == (
        "Workflow 'Example enrich' uses action 'tools.example.removed', "
        "which is in no registry"
    )


@pytest.mark.anyio
@pytest.mark.usefixtures("registry_version_with_manifest")
async def test_pull_dry_run_resolves_registry_once_for_all_workflows(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A multi-workflow preview resolves one registry lock over the union of its actions."""
    resolve = RegistryLockService.resolve_lock_with_bindings
    resolved_action_sets: list[set[str]] = []

    async def counting_resolve(
        self: RegistryLockService, action_names: set[str]
    ) -> RegistryLock:
        resolved_action_sets.append(set(action_names))
        return await resolve(self, action_names)

    with patch.object(
        RegistryLockService, "resolve_lock_with_bindings", counting_resolve
    ):
        result = await _pull_missing_action_tree(session, svc_role, dry_run=True)

    assert result.success is False
    assert resolved_action_sets == [{"core.transform.reshape", _REMOVED_ACTION}]


@pytest.mark.anyio
async def test_pull_dry_run_reports_batch_registry_error_once(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """A registry error that isn't about one action is reported once, not per workflow."""
    pending = BuiltinRegistryHasNoSelectionError(
        "Builtin registry sync is still in progress. Please retry shortly."
    )
    with patch.object(
        RegistryLockService,
        "resolve_lock_with_bindings",
        AsyncMock(side_effect=pending),
    ):
        result = await _pull_missing_action_tree(session, svc_role, dry_run=True)

    assert result.success is False
    [diagnostic] = result.diagnostics
    assert diagnostic.error_type == "dependency"
    assert diagnostic.workflow_title is None
    assert diagnostic.message == str(pending)


@pytest.mark.anyio
@pytest.mark.usefixtures("registry_version_with_manifest")
async def test_pull_apply_failure_past_validation_is_logged_and_names_workflow(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An import that fails past validation logs the error and names the workflow and action."""
    records: list[Record] = []
    sink_id = logger.add(lambda message: records.append(message.record), level="ERROR")
    try:
        with patch.object(
            WorkflowImportService,
            "validate_workflows",
            AsyncMock(return_value=[]),
        ):
            result = await _pull_missing_action_tree(session, svc_role, dry_run=False)
    finally:
        logger.remove(sink_id)

    assert result.success is False
    assert result.message == "Workspace import failed on workflow 'Example enrich'"
    [diagnostic] = result.diagnostics
    assert diagnostic.error_type == "transaction"
    assert (
        diagnostic.workflow_path == f"{WORKFLOW_ROOT}/example-b-enrich/definition.yml"
    )
    assert diagnostic.workflow_title == "Example enrich"
    assert diagnostic.message.startswith(
        "Failed to import workflow 'Example enrich': "
        "Action 'tools.example.removed' not found in any registry."
    )
    [record] = [
        record
        for record in records
        if record["message"] == "Workspace import transaction failed"
    ]
    assert record["exception"] is not None
    assert record["extra"]["workspace_id"] == str(svc_role.workspace_id)
    assert record["extra"]["commit_sha"] == _PULL_ERROR_COMMIT
    assert record["extra"]["workflow_path"] == diagnostic.workflow_path
    # The first workflow imported before the failure; the rollback undid it.
    workflow_count = await session.scalar(
        select(func.count())
        .select_from(Workflow)
        .where(Workflow.workspace_id == svc_role.workspace_id)
    )
    assert workflow_count == 0


@pytest.mark.anyio
@pytest.mark.usefixtures("registry_version_with_manifest")
async def test_pull_validation_resolves_registry_for_existing_workflow_updates(
    session: AsyncSession,
    svc_role: Role,
) -> None:
    """An update gets an unlocked definition too, so validation rejects its missing action."""
    session.add(
        Workflow(
            workspace_id=svc_role.workspace_id,
            title="Example enrich",
            description="Existing workflow synced before the action was removed",
            alias="example-b-enrich",
        )
    )
    await session.flush()
    snapshot = WorkspaceRemoteSnapshot(
        commit_sha=_PULL_ERROR_COMMIT,
        files={},
        spec=WorkspaceSpec(
            workflows={
                "example-b-enrich": WorkflowResourceSpec.model_validate(
                    _workflow_with_action(
                        source_id="example-b-enrich",
                        title="Example enrich",
                        action=_REMOVED_ACTION,
                    )
                )
            }
        ),
    )

    diagnostics = await WorkspaceSyncService(
        session=session,
        role=svc_role,
    )._validate_workflow_import(snapshot)

    [diagnostic] = diagnostics
    assert diagnostic.error_type == "dependency"
    assert diagnostic.message == (
        "Workflow 'Example enrich' uses action 'tools.example.removed', "
        "which is in no registry"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "store_change",
    [
        None,
        "rename",
        "replace",
        "disable",
        "reconfigure",
        "revoke",
        "unrelated",
        "legacy",
    ],
)
@pytest.mark.parametrize("explicit_selection", [True, False])
async def test_durable_pull_preserves_secret_store_mapping(
    explicit_selection: bool,
    store_change: str | None,
    session: AsyncSession,
    svc_role: Role,
    store_mapping_entitled: None,
) -> None:
    store_name = "chosen" if explicit_selection else "missing"
    chosen = await _aws_store(session, svc_role, name=store_name)
    server = FakeVcsServer()
    url = GitUrl(host="github.com", org="example", repo="sync-test")
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == svc_role.workspace_id)
    )
    assert workspace is not None
    workspace.settings = {
        "git_repo_url": url.to_url(),
        "git_provider": VcsProvider.GITHUB,
    }
    await session.flush()
    service = DurableSyncService(
        session, svc_role, transport_factory=server.transport_factory
    )
    snapshot = await _secret_snapshot(service, "vendor_api", "vendor_app")
    commit = await service._transport_for_provider().write_files(
        url=url,
        files=snapshot.files,
        message="Synthetic secret metadata",
        branch="main",
        create_pr=False,
    )
    assert commit.sha is not None
    inputs = SyncOperationCreate(
        id=uuid.uuid4(),
        direction="pull",
        pull=WorkflowSyncPullRequest(commit_sha=commit.sha, dry_run=True),
    )
    if explicit_selection:
        unresolved = await service.prepare(inputs)
        assert isinstance(unresolved.preview, PullResult)
        assert unresolved.preview.secret_store_mapping_requirements
        assert (
            unresolved.preview.secret_store_mapping_requirements[0].source_store
            == "missing"
        )
        assert inputs.pull is not None
        inputs.pull.secret_store_mappings = [
            SecretStoreMappingSelection(
                source_store="missing", target_store_id=chosen.id
            )
        ]
    prepared = await service.prepare(inputs)
    prepared = PreparedSync.model_validate_json(prepared.model_dump_json())
    assert isinstance(prepared.preview, PullResult)
    assert prepared.preview.success is True
    assert prepared.snapshot is not None
    assert {spec.store for spec in prepared.snapshot.spec.secret_metadata.values()} == {
        store_name
    }
    if store_change == "unrelated":
        await _aws_store(session, svc_role, name="unrelated")
    elif store_change:
        if store_change in {"rename", "replace"}:
            chosen.name = "renamed"
        elif store_change == "disable":
            chosen.enabled = False
        elif store_change == "reconfigure":
            chosen.config = {
                **chosen.config,
                "role_arn": "arn:aws:iam::123456789012:role/replacement",
            }
        elif store_change == "legacy":
            prepared.secret_store_fingerprint = None
        elif store_change == "revoke":
            await session.execute(
                delete(WorkspaceSecretStoreAuthorization).where(
                    WorkspaceSecretStoreAuthorization.store_id == chosen.id
                )
            )
        await session.flush()
        if store_change == "replace":
            await _aws_store(session, svc_role, name=store_name)
        with pytest.raises(StaleSyncPreviewError):
            await service.apply(inputs, prepared, inputs.id)
        assert (
            await session.scalar(
                select(Secret.id).where(Secret.workspace_id == svc_role.workspace_id)
            )
            is None
        )
        return

    # Confirmation imports the reviewed, correlated snapshot without asking again.
    result = await service.apply(inputs, prepared, inputs.id)
    assert isinstance(result, PullResult)
    assert result.success is True, result.diagnostics
    for name in ("vendor_api", "vendor_app"):
        assert (await _workspace_secret(session, svc_role, name)).store_id == chosen.id
