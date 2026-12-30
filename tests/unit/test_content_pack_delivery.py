"""Database-backed tests for content-pack delivery, upgrades, and isolation."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.admin.managed_resources.schemas import (
    ManagedTargetCreate,
)
from tracecat_ee.admin.managed_resources.service import AdminManagedResourcesService

from tests.support.fake_vcs import FakeVcsServer
from tests.support.managed_resources import (
    GIT_URL,
    REPO_URL,
    no_registry_lock,
    seed_workspace,
)
from tracecat import config
from tracecat.agent.preset.schemas import AgentPresetSkillBindingBase, AgentPresetUpdate
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.skill.dependencies import SkillToolDependencyService
from tracecat.agent.skill.schemas import SkillCreate
from tracecat.agent.skill.service import SkillService
from tracecat.auth.types import PlatformRole, Role
from tracecat.content_pack import manifest as pack_manifest_module
from tracecat.content_pack import service as pack_service_module
from tracecat.content_pack.manifest import (
    load_hypothesis_card_spec,
    load_manifest,
    read_skill_markdown,
)
from tracecat.content_pack.service import ContentPackDisabledError, ContentPackService
from tracecat.content_pack.types import (
    CONTENT_PACK_SOURCE_ID_PREFIX,
    ContentPackManifest,
    ContentPackSkill,
)
from tracecat.db.models import (
    AgentPreset,
    AgentPresetSkill,
    HypothesisCard,
    ManagedResource,
    Organization,
    PlatformSetting,
    ResponseAction,
    Skill,
    SkillBlob,
    SkillVersion,
    SkillVersionFile,
    Table,
    User,
    Workflow,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.exceptions import TracecatConflictError
from tracecat.feature_flags import FeatureFlag
from tracecat.managed_resources.guard import (
    ManagedResourceLockedError,
    managed_write_bypass,
)
from tracecat.managed_resources.source_setting import (
    MANAGED_RESOURCES_SOURCE_KEY,
    ManagedSourceSetting,
)
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate, TableUpdate
from tracecat.tables.service import TablesService
from tracecat.triage.cards.service import HypothesisCardService
from tracecat.triage.enums import EvidenceLevel, HypothesisCardSource
from tracecat.triage.schemas import HypothesisCardUpdate
from tracecat.workflow.management import management as workflow_management_module
from tracecat.workflow.management.management import WorkflowsManagementService
from tracecat.workspace_sync.adapters.base import CONTENT_PACK_MAPPING_NAMESPACE
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider
from tracecat.workspace_sync.schemas import WorkspaceSyncExportRequest

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.usefixtures("db", "blob_store", "fixture_content_pack_dir"),
]

_IS_PACK_ROW = ManagedResource.source_id.startswith(CONTENT_PACK_SOURCE_ID_PREFIX)


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these tests."""
    yield


@pytest.fixture(autouse=True)
def single_tenant_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run delivery tests in single-tenant OSS mode without requiring registry index sync."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    monkeypatch.setattr(
        config, "TRACECAT__FEATURE_FLAGS", {FeatureFlag.BUILTIN_CONTENT_PACK}
    )

    async def _no_missing_tools(self: Any, _tool_ids: Any) -> list[str]:
        return []

    monkeypatch.setattr(
        SkillToolDependencyService, "missing_registry_tools", _no_missing_tools
    )
    with no_registry_lock():
        yield


def _oss_role(workspace: Workspace, scopes: set[str] | None = None) -> Role:
    return Role(
        type="user",
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        organization_id=workspace.organization_id,
        workspace_id=workspace.id,
        scopes=frozenset(
            scopes
            if scopes is not None
            else {
                "agent:read",
                "agent:create",
                "agent:update",
                "table:read",
                "table:create",
                "table:update",
                "workflow:read",
                "workflow:create",
                "workflow:update",
                "schedule:read",
                "schedule:create",
                "schedule:update",
                "secret:create",
                "secret:update",
                "variable:create",
                "variable:update",
            }
        ),
    )


async def _new_workspace(
    session: AsyncSession, org: Organization, *, name: str
) -> Workspace:
    ws = Workspace(name=name, organization_id=org.id)
    session.add(ws)
    await session.commit()
    return ws


async def test_startup_apply_installs_only_untouched_workspaces(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup apply skips workspaces with customer resources and is idempotent."""
    audited: list[dict[str, Any]] = []

    async def _capture_audit(_session: AsyncSession, **kwargs: Any) -> None:
        audited.append(kwargs)

    monkeypatch.setattr(pack_service_module, "audit_managed_event", _capture_audit)

    # A workspace with a customer resource is never auto-installed.
    dirty_ws = await _new_workspace(session, svc_organization, name="has-custom-table")
    dirty_role = _oss_role(dirty_ws)
    await TablesService(session, role=dirty_role).create_table(
        TableCreate(
            name="custom_alerts",
            columns=[TableColumnCreate(name="title", type=SqlType.TEXT)],
        )
    )
    dirty_svc = ContentPackService(session, role=dirty_role)
    assert await dirty_svc.auto_apply() is False
    assert (await dirty_svc.get_status()).install.installed is False

    # An untouched workspace installs once; the second apply is a no-op.
    fresh_ws = await _new_workspace(session, svc_organization, name="fresh-untouched")
    fresh_svc = ContentPackService(session, role=_oss_role(fresh_ws))
    assert await fresh_svc.auto_apply() is True
    assert await fresh_svc.auto_apply() is False

    manifest = load_manifest()
    status = await fresh_svc.get_status()
    assert status.install.installed is True
    assert status.install.installed_version == manifest.version
    rows = (
        await session.scalars(
            select(ManagedResource).where(ManagedResource.workspace_id == fresh_ws.id)
        )
    ).all()
    assert len(rows) == (
        len(manifest.skills)
        + len(manifest.agents)
        + len(manifest.workflows)
        + len(manifest.tables)
    )
    assert all(row.source_id.startswith(CONTENT_PACK_SOURCE_ID_PREFIX) for row in rows)
    assert all(row.deployed_tag == manifest.version for row in rows)

    # Installed pack rows are locked against normal customer edits.
    preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == fresh_ws.id,
            AgentPreset.slug == "tc-identity-agent",
        )
    )
    assert preset is not None
    with pytest.raises(ManagedResourceLockedError):
        await AgentPresetService(session, role=_oss_role(fresh_ws)).update_preset(
            preset, AgentPresetUpdate(name="Mutated by user")
        )

    assert len(audited) == 1
    assert audited[0]["actor"] is None
    assert audited[0]["action"] == "apply"
    assert audited[0]["target_workspace_id"] == fresh_ws.id

    # Multi-tenant deployments never apply the pack.
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
    with pytest.raises(ContentPackDisabledError):
        await fresh_svc.install()


async def test_install_restores_deleted_managed_workflow(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = await _new_workspace(
        session, svc_organization, name="deleted-pack-workflow"
    )
    role = _oss_role(workspace)
    role = role.model_copy(
        update={
            "scopes": frozenset(role.scopes or ()) | {"workflow:delete"},
        }
    )
    service = ContentPackService(session, role=role)
    await service.install()

    workflow_alias = load_manifest().workflows[0].alias
    workflow = await session.scalar(
        select(Workflow).where(
            Workflow.workspace_id == workspace.id,
            Workflow.alias == workflow_alias,
        )
    )
    assert workflow is not None
    managed = await session.scalar(
        select(ManagedResource).where(
            ManagedResource.workspace_id == workspace.id,
            ManagedResource.resource_type == SyncResourceType.WORKFLOW.value,
            ManagedResource.local_id == workflow.id,
        )
    )
    assert managed is not None

    monkeypatch.setattr(
        workflow_management_module.bridge, "delete_schedule", AsyncMock()
    )
    with managed_write_bypass():
        await WorkflowsManagementService(session, role=role).delete_workflow(
            workflow.id
        )

    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == workspace.id,
                Workflow.alias == workflow_alias,
            )
        )
        is None
    )
    assert (
        await session.scalar(
            select(ManagedResource).where(
                ManagedResource.workspace_id == workspace.id,
                ManagedResource.resource_type == SyncResourceType.WORKFLOW.value,
                ManagedResource.local_id == workflow.id,
            )
        )
        is not None
    )

    assert await service.auto_apply() is False
    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == workspace.id,
                Workflow.alias == workflow_alias,
            )
        )
        is None
    )

    await service.install()

    restored = await session.scalar(
        select(Workflow).where(
            Workflow.workspace_id == workspace.id,
            Workflow.alias == workflow_alias,
        )
    )
    assert restored is not None
    updated_managed = await session.scalar(
        select(ManagedResource).where(
            ManagedResource.workspace_id == workspace.id,
            ManagedResource.resource_type == SyncResourceType.WORKFLOW.value,
            ManagedResource.source_id == managed.source_id,
        )
    )
    assert updated_managed is not None
    assert updated_managed.local_id == restored.id

    updated_managed.deployed_tag = "0.2.0"
    await session.flush()
    with managed_write_bypass():
        await WorkflowsManagementService(session, role=role).delete_workflow(
            restored.id
        )

    await service.install()

    assert (
        await session.scalar(
            select(Workflow).where(
                Workflow.workspace_id == workspace.id,
                Workflow.alias == workflow_alias,
            )
        )
        is None
    )
    newest_managed = await session.scalar(
        select(ManagedResource).where(
            ManagedResource.workspace_id == workspace.id,
            ManagedResource.resource_type == SyncResourceType.WORKFLOW.value,
            ManagedResource.source_id == managed.source_id,
        )
    )
    assert newest_managed is not None
    assert newest_managed.deployed_tag == "0.2.0"


async def test_upgrade_updates_skill_row_preserves_customer_bindings_and_never_downgrades(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrading SemVer updates SKILL.md on the published row (not a no-op!) and preserves customer skills."""
    ws = await _new_workspace(session, svc_organization, name="upgrade-target")
    role = _oss_role(ws)
    svc = ContentPackService(session, role=role)
    await svc.install()

    # Record v0.1.0 skill version for tc-identity-okta.
    okta_skill = await session.scalar(
        select(Skill).where(
            Skill.workspace_id == ws.id, Skill.slug == "tc-identity-okta"
        )
    )
    assert okta_skill is not None
    v1_version_id = okta_skill.current_version_id
    assert v1_version_id is not None

    # Bind a customer-created custom skill onto the managed built-in preset.
    skill_svc = SkillService(session, role=role)
    custom_skill = await skill_svc.create_skill(
        SkillCreate(name="team-custom-runbook", description="Custom SOC helper")
    )
    await skill_svc.publish_skill(custom_skill.id)
    identity_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == ws.id,
            AgentPreset.slug == "tc-identity-agent",
        )
    )
    assert identity_preset is not None
    existing_skill_ids = list(
        await session.scalars(
            select(AgentPresetSkill.skill_id).where(
                AgentPresetSkill.workspace_id == ws.id,
                AgentPresetSkill.preset_id == identity_preset.id,
            )
        )
    )
    await AgentPresetService(session, role=role).update_preset(
        identity_preset,
        AgentPresetUpdate(
            skills=[
                *(
                    AgentPresetSkillBindingBase(skill_id=sid)
                    for sid in existing_skill_ids
                ),
                AgentPresetSkillBindingBase(skill_id=custom_skill.id),
            ]
        ),
    )

    # Simulate an image upgrade to 0.2.0 with updated SKILL.md for tc-identity-okta.
    base_manifest = load_manifest()
    v2_manifest: ContentPackManifest = base_manifest.model_copy(
        update={"version": "0.2.0"}
    )
    original_md = read_skill_markdown(
        next(s for s in base_manifest.skills if s.slug == "tc-identity-okta")
    )
    updated_md = original_md + "\n\n## v0.2.0 Guidance\nCheck MFA fatigue patterns.\n"

    def _patched_read_skill_markdown(skill: ContentPackSkill) -> str:
        if skill.slug == "tc-identity-okta":
            return updated_md
        return read_skill_markdown(skill)

    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: v2_manifest)
    )
    monkeypatch.setattr(
        pack_manifest_module, "read_skill_markdown", _patched_read_skill_markdown
    )
    import tracecat.content_pack.snapshot as snapshot_module

    monkeypatch.setattr(
        snapshot_module, "read_skill_markdown", _patched_read_skill_markdown
    )

    upgraded = await svc.auto_apply()
    assert upgraded is True

    # Verify the published skill row actually moved to a new SkillVersion AND
    # that the new SKILL.md content is stored on the published version blob.
    await session.refresh(okta_skill)
    assert okta_skill.current_version_id != v1_version_id
    new_version = await session.scalar(
        select(SkillVersion).where(SkillVersion.id == okta_skill.current_version_id)
    )
    assert new_version is not None
    skill_md_blob = await session.scalar(
        select(SkillBlob)
        .join(SkillVersionFile, SkillVersionFile.blob_id == SkillBlob.id)
        .where(
            SkillVersionFile.skill_version_id == new_version.id,
            SkillVersionFile.path == "SKILL.md",
        )
    )
    assert skill_md_blob is not None
    from tracecat.storage import blob as blob_module

    stored_md = (
        await blob_module.download_file(
            key=skill_md_blob.key, bucket=skill_md_blob.bucket
        )
    ).decode("utf-8")
    assert "Check MFA fatigue patterns." in stored_md

    # Verify ManagedResource stamps advanced to 0.2.0.
    tags = set(
        await session.scalars(
            select(ManagedResource.deployed_tag).where(
                ManagedResource.workspace_id == ws.id,
                _IS_PACK_ROW,
            )
        )
    )
    assert tags == {"0.2.0"}

    # Verify customer-added custom skill binding survived the upgrade.
    post_upgrade_skill_ids = set(
        await session.scalars(
            select(AgentPresetSkill.skill_id).where(
                AgentPresetSkill.workspace_id == ws.id,
                AgentPresetSkill.preset_id == identity_preset.id,
            )
        )
    )
    assert custom_skill.id in post_upgrade_skill_ids

    # Rolling deploy safety: an older pod running 0.1.0 must NOT downgrade or reconcile.
    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: base_manifest)
    )
    monkeypatch.setattr(
        pack_manifest_module, "read_skill_markdown", read_skill_markdown
    )
    monkeypatch.setattr(snapshot_module, "read_skill_markdown", read_skill_markdown)

    assert await svc.auto_apply() is False
    tags_after_old_pod = set(
        await session.scalars(
            select(ManagedResource.deployed_tag).where(
                ManagedResource.workspace_id == ws.id,
                _IS_PACK_ROW,
            )
        )
    )
    assert tags_after_old_pod == {"0.2.0"}


async def test_collision_blocks_atomically_with_zero_writes_and_retries_after_rename(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """A name collision writes zero pack rows and install succeeds after rename."""
    ws = await _new_workspace(session, svc_organization, name="collision-ws")
    role = _oss_role(ws)
    # Seed a legacy unmanaged tc_devices table (under bypass to simulate pre-v1 state).
    with managed_write_bypass():
        colliding_table = await TablesService(session, role=role).create_table(
            TableCreate(
                name="tc_devices",
                columns=[TableColumnCreate(name="hostname", type=SqlType.TEXT)],
            )
        )

    svc = ContentPackService(session, role=role)
    # Explicit install must fail with 409 conflict and write ZERO pack rows.
    with pytest.raises(TracecatConflictError) as exc_info:
        await svc.install()
    assert exc_info.value.detail is not None
    assert exc_info.value.detail["code"] == "content_pack_name_collision"

    assert (
        await session.scalar(
            select(func.count(ManagedResource.id)).where(
                ManagedResource.workspace_id == ws.id
            )
        )
        == 0
    )
    assert (
        await session.scalar(
            select(func.count(Skill.id)).where(Skill.workspace_id == ws.id)
        )
        == 0
    )
    assert (
        await session.scalar(
            select(func.count(AgentPreset.id)).where(AgentPreset.workspace_id == ws.id)
        )
        == 0
    )
    assert (
        await session.scalar(
            select(func.count(Table.id)).where(Table.workspace_id == ws.id)
        )
        == 1
    )
    assert "tc_devices" in str(exc_info.value)
    assert (await svc.get_status()).install.installed is False

    # Rename the colliding table away from tc_ and retry install -> succeeds cleanly.
    await TablesService(session, role=role).update_table(
        colliding_table, TableUpdate(name="legacy_devices")
    )
    assert (await svc.install()).install.installed is True


async def test_response_action_ref_collision_install_and_retirement(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_dir = Path(config.TRACECAT__CONTENT_PACK_DIR)
    pack_dir = tmp_path / "pack"
    shutil.copytree(source_dir, pack_dir)
    manifest = load_manifest()
    workflow_alias = manifest.workflows[0].alias
    action_ref = "tc_test_response_action"
    manifest_data = manifest.model_dump(mode="json")
    manifest_data["response_actions"] = [{"ref": action_ref}]
    (pack_dir / "manifest.yml").write_text(
        yaml.safe_dump(manifest_data, sort_keys=False), encoding="utf-8"
    )
    response_actions_dir = pack_dir / "response_actions"
    response_actions_dir.mkdir(exist_ok=True)
    (response_actions_dir / f"{action_ref}.yml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "type": "response_action",
                "ref": action_ref,
                "title": "Test response action",
                "workflow_alias": workflow_alias,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "TRACECAT__CONTENT_PACK_DIR", str(pack_dir))
    load_manifest.cache_clear()

    workspace = await _new_workspace(
        session, svc_organization, name="response-action-collision-ws"
    )
    role = _oss_role(workspace)
    legacy_workflow = Workflow(
        title="Legacy response action target",
        description="",
        status="offline",
        workspace_id=workspace.id,
        alias="legacy_response_action_target",
    )
    session.add(legacy_workflow)
    await session.flush()
    with managed_write_bypass():
        legacy_action = ResponseAction(
            workspace_id=workspace.id,
            kind="workflow",
            workflow_id=legacy_workflow.id,
            ref=action_ref,
        )
        session.add(legacy_action)
        await session.flush()

    service = ContentPackService(session, role=role)
    with pytest.raises(TracecatConflictError) as exc_info:
        await service.install()
    assert exc_info.value.detail is not None
    assert exc_info.value.detail["code"] == "content_pack_name_collision"
    assert (
        await session.scalar(
            select(func.count(ManagedResource.id)).where(
                ManagedResource.workspace_id == workspace.id
            )
        )
        == 0
    )

    with managed_write_bypass():
        legacy_action.ref = "legacy_response_action"
        await session.flush()
    installed = await service.install()
    assert installed.install.response_action_ids.keys() == {action_ref}
    assert installed.install.installed is True
    installed_action = await session.scalar(
        select(ResponseAction).where(
            ResponseAction.workspace_id == workspace.id,
            ResponseAction.ref == action_ref,
        )
    )
    assert installed_action is not None

    retired_manifest = load_manifest().model_dump(mode="json")
    retired_manifest["version"] = "99.99.99"
    retired_manifest["response_actions"] = []
    (pack_dir / "manifest.yml").write_text(
        yaml.safe_dump(retired_manifest, sort_keys=False), encoding="utf-8"
    )
    load_manifest.cache_clear()
    retired = await ContentPackService(session, role=role).install()
    assert retired.install.response_action_ids == {}
    assert (
        await session.scalar(
            select(ResponseAction.id).where(
                ResponseAction.workspace_id == workspace.id,
                ResponseAction.id == installed_action.id,
            )
        )
        == installed_action.id
    )
    assert (
        await session.scalar(
            select(ManagedResource.id).where(
                ManagedResource.workspace_id == workspace.id,
                ManagedResource.resource_type == SyncResourceType.RESPONSE_ACTION.value,
                ManagedResource.source_id
                == f"{CONTENT_PACK_SOURCE_ID_PREFIX}{action_ref}",
            )
        )
        is None
    )
    assert (
        await session.scalar(
            select(WorkspaceSyncResourceMapping.id).where(
                WorkspaceSyncResourceMapping.workspace_id == workspace.id,
                WorkspaceSyncResourceMapping.provider == CONTENT_PACK_MAPPING_NAMESPACE,
                WorkspaceSyncResourceMapping.resource_type
                == SyncResourceType.RESPONSE_ACTION.value,
                WorkspaceSyncResourceMapping.source_id
                == f"{CONTENT_PACK_SOURCE_ID_PREFIX}{action_ref}",
            )
        )
        is None
    )


async def test_spec_13a_mutual_exclusion_in_both_directions(
    session: AsyncSession,
    svc_organization: Organization,
    svc_role: Role,
) -> None:
    """Spec 13a: Cloud managed rollouts and content pack never share a workspace."""
    fake_vcs = FakeVcsServer()
    source = await seed_workspace(session, svc_role, fake_vcs=fake_vcs)
    assert svc_role.workspace_id is not None
    session.add(
        PlatformSetting(
            key=MANAGED_RESOURCES_SOURCE_KEY,
            value=ManagedSourceSetting(
                workspace_id=svc_role.workspace_id,
                git_provider=VcsProvider.GITHUB,
                git_repo_url=REPO_URL,
            )
            .model_dump_json()
            .encode(),
            value_type="json",
            is_encrypted=False,
        )
    )
    await session.commit()
    await source.export_workspace(
        WorkspaceSyncExportRequest(
            message="Package v1.0.0",
            branch="main",
            package_include=["tables/qa_indicators/**"],
        )
    )
    fake_vcs.create_tag(GIT_URL, tag="v1.0.0", ref="main")

    admin_user = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test",
    )
    session.add(admin_user)
    await session.commit()
    admin = AdminManagedResourcesService(
        session,
        PlatformRole(type="user", user_id=admin_user.id, service_id="tracecat-api"),
        transport_factory=fake_vcs.transport_factory,
    )

    # Direction 1: workspace with ManagedTarget refuses content-pack install.
    rollout_ws = await _new_workspace(
        session, svc_organization, name="cloud-managed-ws"
    )
    await admin.assign_target(
        ManagedTargetCreate(workspace_id=rollout_ws.id, pinned_tag="v1.0.0")
    )
    pack_svc_on_rollout = ContentPackService(session, role=_oss_role(rollout_ws))
    with pytest.raises(TracecatConflictError) as exc_info:
        await pack_svc_on_rollout.install()
    assert exc_info.value.detail is not None
    assert exc_info.value.detail["code"] == "content_pack_managed_workspace_conflict"
    assert (await pack_svc_on_rollout.get_status()).install.has_managed_target is True

    # Direction 2: workspace with content_pack rows refuses assign_target.
    pack_ws = await _new_workspace(session, svc_organization, name="oss-pack-ws")
    await ContentPackService(session, role=_oss_role(pack_ws)).install()
    with pytest.raises(TracecatConflictError, match="built-in content pack"):
        await admin.assign_target(
            ManagedTargetCreate(workspace_id=pack_ws.id, pinned_tag="v1.0.0")
        )


async def test_retired_pack_item_converges_in_one_reconcile_without_deleting_resource(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dropping a skill in v0.2.0 converges in one reconcile and unlocks (never deletes) it."""
    ws = await _new_workspace(session, svc_organization, name="retire-item-ws")
    role = _oss_role(ws)
    svc = ContentPackService(session, role=role)
    await svc.install()

    base_manifest = load_manifest()
    retired_slug = "tc-edr-sentinel-one"
    v2_manifest = base_manifest.model_copy(
        update={
            "version": "0.2.0",
            "skills": [s for s in base_manifest.skills if s.slug != retired_slug],
        }
    )
    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: v2_manifest)
    )

    assert await svc.auto_apply() is True
    # Must converge in ONE reconcile — second call is a no-op (no infinite loop!).
    assert await svc.auto_apply() is False

    status = await svc.get_status()
    assert status.install.installed is True
    assert status.install.installed_version == "0.2.0"

    # Retired skill row still exists in workspace, but its managed ownership & mapping are gone.
    retired_skill = await session.scalar(
        select(Skill).where(Skill.workspace_id == ws.id, Skill.slug == retired_slug)
    )
    assert retired_skill is not None
    retired_managed = await session.scalar(
        select(ManagedResource).where(
            ManagedResource.workspace_id == ws.id,
            _IS_PACK_ROW,
            ManagedResource.resource_type == SyncResourceType.SKILL.value,
            ManagedResource.local_id == retired_skill.id,
        )
    )
    assert retired_managed is None
    retired_mapping = await session.scalar(
        select(WorkspaceSyncResourceMapping).where(
            WorkspaceSyncResourceMapping.workspace_id == ws.id,
            WorkspaceSyncResourceMapping.provider == CONTENT_PACK_MAPPING_NAMESPACE,
            WorkspaceSyncResourceMapping.resource_type == SyncResourceType.SKILL.value,
            WorkspaceSyncResourceMapping.local_id == retired_skill.id,
        )
    )
    assert retired_mapping is None


async def test_builtin_workflows_install_offline_and_keep_schedules_on_upgrade(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Built-in workflows install as locked managed resources with offline schedules,
    and upgrades keep user-enabled schedules online while refreshing their role.
    """
    from tracecat.db.models import Schedule
    from tracecat.identifiers.workflow import WorkflowUUID
    from tracecat.workflow.management.management import WorkflowsManagementService
    from tracecat.workflow.management.schemas import WorkflowUpdate
    from tracecat.workflow.schedules import service as schedules_service_module
    from tracecat.workflow.schedules.schemas import ScheduleUpdate
    from tracecat.workflow.schedules.service import WorkflowSchedulesService

    workspace = await _new_workspace(
        session, svc_organization, name="workflow-delivery-ws"
    )
    role = _oss_role(workspace)

    # Capture roles used to create Temporal schedules so we prove seeded
    # schedules carry tracecat-schedule-runner operational scopes (not writer_role).
    seeded_schedule_roles: list[Role] = []
    orig_create_schedule = WorkflowSchedulesService.create_schedule

    async def _spy_create_schedule(self_svc: WorkflowSchedulesService, *args, **kwargs):
        seeded_schedule_roles.append(self_svc.role)
        return await orig_create_schedule(self_svc, *args, **kwargs)

    monkeypatch.setattr(
        schedules_service_module.WorkflowSchedulesService,
        "create_schedule",
        _spy_create_schedule,
    )

    # 1. Install pack: both inventory workflows land as content_pack managed rows
    #    with default offline schedules.
    svc = ContentPackService(session, role=role)
    pack = await svc.install()
    assert len(seeded_schedule_roles) == 2
    for sch_role in seeded_schedule_roles:
        assert sch_role.service_id == "tracecat-schedule-runner"
        assert sch_role.scopes is not None
        assert {
            "schedule:create",
            "workflow:read",
            "workflow:execute",
            "secret:read",
            "variable:read",
            "integration:read",
            "table:create",
            "action:core.*:execute",
        }.issubset(sch_role.scopes)
        # Only grant the scopes the executor checks for these workflows.
        assert "table:read" not in sch_role.scopes
        assert "table:update" not in sch_role.scopes
        assert "org:secret:read" not in sch_role.scopes
        assert "workspace:delete" not in sch_role.scopes
        assert "secret:delete" not in sch_role.scopes
        assert "action:*:execute" not in sch_role.scopes
    all_seeded_scopes = set().union(*(r.scopes or set() for r in seeded_schedule_roles))
    assert "action:tools.crowdstrike.list_hosts:execute" in all_seeded_scopes
    assert "action:tools.sentinel_one.list_inventory:execute" in all_seeded_scopes
    assert pack.install.installed is True
    assert set(pack.install.workflow_ids) == {
        "tc_inventory_crowdstrike",
        "tc_inventory_sentinelone",
    }
    cs_wf_id = pack.install.workflow_ids["tc_inventory_crowdstrike"]

    wf_by_alias = {w.alias: w for w in pack.workflows}
    assert wf_by_alias["tc_inventory_crowdstrike"].installed is True
    assert wf_by_alias["tc_inventory_crowdstrike"].ready is False
    assert wf_by_alias["tc_inventory_crowdstrike"].online is False
    assert len(wf_by_alias["tc_inventory_crowdstrike"].schedules) == 1
    cs_schedule_id = wf_by_alias["tc_inventory_crowdstrike"].schedules[0].id
    assert wf_by_alias["tc_inventory_crowdstrike"].schedules[0].status == "offline"

    # Managed guard locks built-in workflow edits.
    with pytest.raises(ManagedResourceLockedError):
        await WorkflowsManagementService(session, role=role).update_workflow(
            WorkflowUUID.new(cs_wf_id), WorkflowUpdate(title="Tampered title")
        )

    # 2. User enables the schedule; a subsequent SemVer upgrade must NOT turn it back off.
    sched_svc = WorkflowSchedulesService(session, role=role)
    await sched_svc.update_schedule(cs_schedule_id, ScheduleUpdate(status="online"))
    pack_online = await svc.get_status()
    assert (
        next(
            w for w in pack_online.workflows if w.alias == "tc_inventory_crowdstrike"
        ).online
        is True
    )

    # 2b. Upgrade to 0.2.0 where tc_inventory_crowdstrike gains a new tools.* action:
    #     the schedule must stay online AND its embedded schedule-runner role must be
    #     refreshed to include the new action's execute scope.
    from tracecat.content_pack import service as cp_service_module
    from tracecat.content_pack.snapshot import (
        build_content_pack_snapshot as real_build_snapshot,
    )
    from tracecat.dsl.common import ActionStatement
    from tracecat.workflow.schedules import bridge as schedules_bridge

    refreshed_schedule_roles: dict[uuid.UUID, Role] = {}

    async def _spy_update_schedule_role(schedule_id: Any, role_arg: Role) -> None:
        refreshed_schedule_roles[uuid.UUID(str(schedule_id))] = role_arg

    monkeypatch.setattr(
        schedules_bridge, "update_schedule_role", _spy_update_schedule_role
    )

    def _v2_snapshot_with_added_action(manifest_arg: Any):
        snap, sha = real_build_snapshot(manifest_arg)
        cs_key = "content_pack:tc_inventory_crowdstrike"
        cs_spec = snap.spec.workflows[cs_key]
        extra_action = ActionStatement(
            ref="list_alerts",
            action="tools.crowdstrike.list_alerts",
            description="Added in 0.2.0 upgrade",
            depends_on=["list_hosts"],
            args={"limit": 10},
        )
        updated_defn = cs_spec.definition.model_copy(
            update={"actions": [*cs_spec.definition.actions, extra_action]}
        )
        updated_workflows = dict(snap.spec.workflows)
        updated_workflows[cs_key] = cs_spec.model_copy(
            update={"definition": updated_defn}
        )
        updated_snap = snap.model_copy(
            update={
                "spec": snap.spec.model_copy(update={"workflows": updated_workflows})
            }
        )
        return updated_snap, f"{sha[:61]}-v2"

    monkeypatch.setattr(
        cp_service_module,
        "build_content_pack_snapshot",
        _v2_snapshot_with_added_action,
    )

    v2_manifest = load_manifest().model_copy(update={"version": "0.2.0"})
    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: v2_manifest)
    )
    assert await svc.auto_apply() is True
    refreshed_schedule = await session.scalar(
        select(Schedule).where(Schedule.id == cs_schedule_id)
    )
    assert refreshed_schedule is not None
    assert refreshed_schedule.status == "online"
    assert cs_schedule_id in refreshed_schedule_roles
    upgraded_role = refreshed_schedule_roles[cs_schedule_id]
    assert upgraded_role.service_id == "tracecat-schedule-runner"
    assert upgraded_role.scopes is not None
    assert "action:tools.crowdstrike.list_alerts:execute" in upgraded_role.scopes
    assert "table:create" in upgraded_role.scopes


async def test_advisory_connection_test_persists_last_test_without_changing_configured_status(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """Decision 2: advisory connection test persists last_test separately from
    Configured/Connected status; a failed 401 test never flips Configured off.
    """
    import httpx
    from pydantic import SecretStr

    from tracecat.content_pack.schemas import (
        ConnectionTestOutcome,
        ConnectionTestRequest,
    )
    from tracecat.content_pack.types import ConnectionStatus
    from tracecat.secrets.enums import SecretType
    from tracecat.secrets.schemas import SecretCreate, SecretKeyValue, SecretUpdate
    from tracecat.secrets.service import SecretsService
    from tracecat.variables.schemas import VariableCreate, VariableUpdate
    from tracecat.variables.service import VariablesService

    workspace = await _new_workspace(
        session, svc_organization, name="connection-test-ws"
    )
    role = _oss_role(workspace)
    await SecretsService(session, role=role).create_secret(
        SecretCreate(
            name="crowdstrike",
            type=SecretType.CUSTOM,
            environment="default",
            keys=[
                SecretKeyValue(key="CROWDSTRIKE_CLIENT_ID", value=SecretStr("cid")),
                SecretKeyValue(
                    key="CROWDSTRIKE_CLIENT_SECRET", value=SecretStr("bad-secret")
                ),
            ],
        )
    )

    svc = ContentPackService(session, role=role)
    # 1. Pre-save probe with persist=False does NOT overwrite stored last_test.
    pre_res = await svc.test_connection(
        "crowdstrike",
        ConnectionTestRequest(persist=False),
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(401))
        ),
    )
    assert pre_res.outcome == ConnectionTestOutcome.AUTH_FAILED
    assert pre_res.definitive_auth_failure is True
    status_before = await svc.get_status()
    cs_before = next(c for c in status_before.connections if c.id == "crowdstrike")
    assert cs_before.status == ConnectionStatus.CONNECTED
    assert cs_before.last_test is None

    # 2. Persisted 401 test records last_test=auth_failed while keeping status=CONNECTED.
    fail_res = await svc.test_connection(
        "crowdstrike",
        ConnectionTestRequest(persist=True),
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(401))
        ),
    )
    assert fail_res.outcome == ConnectionTestOutcome.AUTH_FAILED
    status_after_fail = await svc.get_status()
    cs_after_fail = next(
        c for c in status_after_fail.connections if c.id == "crowdstrike"
    )
    assert cs_after_fail.status == ConnectionStatus.CONNECTED
    assert cs_after_fail.last_test is not None
    assert cs_after_fail.last_test.outcome == ConnectionTestOutcome.AUTH_FAILED
    assert cs_after_fail.last_test.definitive_auth_failure is True

    # 3. Subsequent passing test updates last_test to ok (HTTP 201).
    ok_res = await svc.test_connection(
        "crowdstrike",
        ConnectionTestRequest(persist=True),
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(201))
        ),
    )
    assert ok_res.outcome == ConnectionTestOutcome.OK
    status_after_ok = await svc.get_status()
    cs_after_ok = next(c for c in status_after_ok.connections if c.id == "crowdstrike")
    assert cs_after_ok.last_test is not None
    assert cs_after_ok.last_test.outcome == ConnectionTestOutcome.OK
    assert cs_after_ok.last_test.http_status == 201

    # 4. Changing the secret through SecretsService hides the stored test.
    secrets_svc = SecretsService(session, role=role)
    secret = await secrets_svc.get_secret_by_name("crowdstrike", environment="default")
    await secrets_svc.update_secret(
        secret,
        SecretUpdate(
            keys=[
                SecretKeyValue(key="CROWDSTRIKE_CLIENT_ID", value=SecretStr("cid")),
                SecretKeyValue(
                    key="CROWDSTRIKE_CLIENT_SECRET", value=SecretStr("new-secret")
                ),
            ]
        ),
    )
    cs_after_edit = next(
        c for c in (await svc.get_status()).connections if c.id == "crowdstrike"
    )
    assert cs_after_edit.status == ConnectionStatus.CONNECTED
    assert cs_after_edit.last_test is None

    # 5. So does creating or changing the connection's base URL variable.
    await svc.test_connection(
        "crowdstrike",
        ConnectionTestRequest(persist=True),
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200))
        ),
    )
    cs_retested = next(
        c for c in (await svc.get_status()).connections if c.id == "crowdstrike"
    )
    assert cs_retested.last_test is not None
    variables_svc = VariablesService(session, role=role)
    variable = await variables_svc.create_variable(
        VariableCreate(
            name="crowdstrike",
            values={"base_url": "https://api.eu-1.crowdstrike.com"},
        )
    )
    cs_after_var = next(
        c for c in (await svc.get_status()).connections if c.id == "crowdstrike"
    )
    assert cs_after_var.last_test is None

    await svc.test_connection(
        "crowdstrike",
        ConnectionTestRequest(persist=True),
        client_factory=lambda _origin: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200))
        ),
    )
    await variables_svc.update_variable(
        variable,
        VariableUpdate(values={"base_url": "https://api.us-2.crowdstrike.com"}),
    )
    cs_after_var_edit = next(
        c for c in (await svc.get_status()).connections if c.id == "crowdstrike"
    )
    assert cs_after_var_edit.last_test is None


async def test_reserved_tc_prefix_rejected_on_workflow_create_dsl_import_and_allowed_under_bypass(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Customer workflow creation/DSL/import paths must reject tc_ aliases unless
    managed_write_bypass is active (or EE multi-tenant is enabled)."""
    from tracecat import config
    from tracecat.dsl.common import ActionStatement, DSLEntrypoint, DSLInput
    from tracecat.exceptions import TracecatValidationError
    from tracecat.workflow.management.management import WorkflowsManagementService
    from tracecat.workflow.store.import_service import WorkflowImportService
    from tracecat.workflow.store.schemas import RemoteWorkflowDefinition

    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
    ws = await _new_workspace(session, svc_organization, name="wf-tc-prefix-ws")
    role = _oss_role(ws)
    wf_mgmt = WorkflowsManagementService(session, role=role)
    sample_dsl = DSLInput(
        title="Sample workflow",
        description="Sample workflow for tc_ prefix guard test",
        entrypoint=DSLEntrypoint(ref="step_1"),
        actions=[
            ActionStatement(
                ref="step_1",
                action="core.transform.apply",
                args={"value": [1], "python_lambda": "lambda x: x"},
            )
        ],
    )

    # 1. create_db_workflow_from_dsl rejects tc_ alias without bypass.
    with pytest.raises(TracecatValidationError) as exc1:
        await wf_mgmt.create_db_workflow_from_dsl(
            sample_dsl, workflow_alias="tc_spoof_db"
        )
    assert exc1.value.detail == {"code": "reserved_builtin_prefix", "prefix": "tc_"}

    # 2. create_workflow_from_dsl rejects tc_ alias without bypass.
    with pytest.raises(TracecatValidationError) as exc2:
        await wf_mgmt.create_workflow_from_dsl(
            {"alias": "tc_spoof_dsl", **sample_dsl.model_dump(mode="json")}
        )
    assert exc2.value.detail == {"code": "reserved_builtin_prefix", "prefix": "tc_"}

    # 3. create_workflow_from_external_definition rejects tc_ alias without bypass.
    with pytest.raises(TracecatValidationError) as exc3:
        await wf_mgmt.create_workflow_from_external_definition(
            {"alias": "tc_spoof_ext", "definition": sample_dsl.model_dump(mode="json")}
        )
    assert exc3.value.detail == {"code": "reserved_builtin_prefix", "prefix": "tc_"}

    # 4. WorkflowImportService validation & import reject tc_ alias without bypass.
    from tracecat.identifiers.workflow import WorkflowUUID

    import_svc = WorkflowImportService(session, role=role)
    remote_wf = RemoteWorkflowDefinition(
        id=WorkflowUUID.make_short(uuid.uuid4()),
        alias="tc_spoof_import",
        definition=sample_dsl,
    )
    diagnostics = await import_svc.validate_workflows([remote_wf])
    assert any(d.details.get("code") == "reserved_builtin_prefix" for d in diagnostics)
    with pytest.raises(TracecatValidationError) as exc4:
        await import_svc.import_workflows([remote_wf], sync_schedules=False)
    assert exc4.value.detail == {"code": "reserved_builtin_prefix", "prefix": "tc_"}

    # 5. MCP _apply_workflow_yaml_update also rejects tc_ alias without bypass.
    # Importing the server builds OIDC auth, which fetches discovery over HTTP.
    import tracecat.mcp.auth as mcp_auth

    monkeypatch.setattr(mcp_auth, "create_mcp_auth", lambda: None)
    from tracecat.mcp.server import _apply_workflow_yaml_update
    from tracecat.workflow.management.schemas import WorkflowUpdate

    custom_wf = await wf_mgmt.create_db_workflow_from_dsl(
        sample_dsl, workflow_alias="custom_before_mcp"
    )
    with pytest.raises(TracecatValidationError) as exc5:
        await _apply_workflow_yaml_update(
            service=wf_mgmt,
            role=role,
            workflow=custom_wf,
            workflow_id=WorkflowUUID.new(custom_wf.id),
            definition_yaml=None,
            yaml_payload=None,
            update_params=WorkflowUpdate(alias="tc_spoof_mcp"),
            update_mode="replace",
        )
    assert exc5.value.detail == {"code": "reserved_builtin_prefix", "prefix": "tc_"}

    # 6. Allowed when managed_write_bypass is active (used by content-pack install).
    with managed_write_bypass():
        created = await wf_mgmt.create_db_workflow_from_dsl(
            sample_dsl, workflow_alias="tc_allowed_under_bypass"
        )
    assert created.alias == "tc_allowed_under_bypass"


async def test_managed_table_rls_bypass_savepoint_reverts_guc_on_python_error(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """A non-SQL Python exception inside _managed_table_rls_bypass must revert
    app.rls_bypass via Postgres SAVEPOINT so bypass never leaks into the outer tx."""
    from sqlalchemy import text

    from tracecat.db.tenant_rls import RLS_BYPASS_VAR

    ws = await _new_workspace(session, svc_organization, name="rls-savepoint-ws")
    role = _oss_role(ws)
    svc = ContentPackService(session, role=role)

    before = await session.scalar(
        text("SELECT current_setting(:name, true)"), {"name": RLS_BYPASS_VAR}
    )
    with pytest.raises(RuntimeError, match="python boom"):
        async with svc._managed_table_rls_bypass():
            inside = await session.scalar(
                text("SELECT current_setting(:name, true)"), {"name": RLS_BYPASS_VAR}
            )
            assert inside == "on"
            raise RuntimeError("python boom")
    after = await session.scalar(
        text("SELECT current_setting(:name, true)"), {"name": RLS_BYPASS_VAR}
    )
    assert (after or "off") == (before or "off")
    assert after != "on"


async def _cards(session: AsyncSession, ws: Workspace) -> dict[str, HypothesisCard]:
    rows = await session.scalars(
        select(HypothesisCard)
        .where(HypothesisCard.workspace_id == ws.id)
        .execution_options(populate_existing=True)
    )
    return {card.slug: card for card in rows.all()}


async def test_hypothesis_cards_install_upgrade_and_retire(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = await _new_workspace(session, svc_organization, name="hypothesis-cards-ws")
    svc = ContentPackService(session, role=_oss_role(ws))
    await svc.install()

    cards = await _cards(session, ws)
    assert set(cards) == {
        "tc_t1059_encoded_powershell",
        "tc_benign_scheduled_admin_maintenance",
    }
    powershell = cards["tc_t1059_encoded_powershell"]
    assert powershell.source == HypothesisCardSource.BUILTIN.value
    assert powershell.kind == "malicious"
    assert powershell.mitre_tactic == "execution"
    assert powershell.mitre_technique == "T1059"
    assert powershell.level == "high"
    assert powershell.false_positives == ["Administrative scripts"]
    assert powershell.enabled is True
    benign = cards["tc_benign_scheduled_admin_maintenance"]
    assert benign.kind == "benign"
    assert benign.mitre_technique is None
    status = await svc.get_status()
    assert status.install.installed is True
    assert status.install.hypothesis_card_ids == {
        slug: card.id for slug, card in cards.items()
    }

    # Re-applying the same version writes nothing, and the user's choice stays.
    cards_service = HypothesisCardService(session, role=_oss_role(ws))
    await cards_service.update_card(powershell.id, HypothesisCardUpdate(enabled=False))
    assert await svc.auto_apply() is False
    await svc.install()
    cards = await _cards(session, ws)
    assert len(cards) == 2
    assert cards["tc_t1059_encoded_powershell"].id == powershell.id
    assert cards["tc_t1059_encoded_powershell"].enabled is False

    # An upgrade rewrites the content, keeps `enabled`, and releases a dropped card.
    base_manifest = load_manifest()
    v2_manifest = base_manifest.model_copy(
        update={
            "version": "0.2.0",
            "hypothesis_cards": [
                card
                for card in base_manifest.hypothesis_cards
                if card.slug == "tc_t1059_encoded_powershell"
            ],
        }
    )
    v2_spec = load_hypothesis_card_spec(v2_manifest.hypothesis_cards[0]).model_copy(
        update={
            "title": "Encoded PowerShell command line v2",
            "level": EvidenceLevel.CRITICAL,
        }
    )
    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: v2_manifest)
    )
    monkeypatch.setattr(
        pack_service_module, "load_hypothesis_card_spec", lambda _card: v2_spec
    )
    assert await svc.auto_apply() is True
    assert await svc.auto_apply() is False

    cards = await _cards(session, ws)
    upgraded = cards["tc_t1059_encoded_powershell"]
    assert upgraded.id == powershell.id
    assert upgraded.title == "Encoded PowerShell command line v2"
    assert upgraded.level == "critical"
    assert upgraded.enabled is False
    assert upgraded.source == HypothesisCardSource.BUILTIN.value

    # A level a person set to decisive survives the next upgrade.
    await cards_service.update_card(
        upgraded.id, HypothesisCardUpdate(level=EvidenceLevel.DECISIVE)
    )
    v3_spec = v2_spec.model_copy(update={"title": "Encoded PowerShell v3"})
    monkeypatch.setattr(
        pack_service_module, "load_hypothesis_card_spec", lambda _card: v3_spec
    )
    v3_manifest = v2_manifest.model_copy(update={"version": "0.3.0"})
    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: v3_manifest)
    )
    assert await svc.auto_apply() is True
    kept = (await _cards(session, ws))["tc_t1059_encoded_powershell"]
    assert kept.title == "Encoded PowerShell v3"
    assert kept.level == EvidenceLevel.DECISIVE.value
    retired = cards["tc_benign_scheduled_admin_maintenance"]
    assert retired.id == benign.id
    assert retired.source == HypothesisCardSource.CUSTOM.value
    await cards_service.delete_card(retired.id)


async def test_hypothesis_card_slug_collision_blocks_install(
    session: AsyncSession, svc_organization: Organization
) -> None:
    ws = await _new_workspace(session, svc_organization, name="card-collision-ws")
    session.add(
        HypothesisCard(
            workspace_id=ws.id,
            slug="tc_t1059_encoded_powershell",
            title="Mine",
            kind="malicious",
            level="medium",
            source=HypothesisCardSource.CUSTOM.value,
        )
    )
    await session.commit()
    svc = ContentPackService(session, role=_oss_role(ws))

    with pytest.raises(TracecatConflictError, match="tc_t1059_encoded_powershell"):
        await svc.install()
    cards = await _cards(session, ws)
    assert [card.title for card in cards.values()] == ["Mine"]


async def test_hypothesis_cards_not_applied_when_gate_is_off(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = await _new_workspace(session, svc_organization, name="card-gate-ws")
    monkeypatch.setattr(config, "TRACECAT__FEATURE_FLAGS", set())
    svc = ContentPackService(session, role=_oss_role(ws))

    with pytest.raises(ContentPackDisabledError):
        await svc.install()
    assert await _cards(session, ws) == {}
