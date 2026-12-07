"""Database-backed tests for managed content-pack delivery, upgrades, and isolation.

Covers every required scenario for FTUX v1 Item 1:
- SemVer upgrade really updates published skill & preset rows and preserves
  customer-added skill bindings, without downgrading during rolling deploys.
- Managed rollout apply AND unassign leave content-pack ManagedResource and
  ManagedPresetSkillBinding rows completely untouched.
- Spec 13a mutual exclusion enforced in both directions (content-pack install
  refuses ManagedTarget / managed_rollout workspaces; assign_target refuses
  workspaces with content_pack rows; multi-tenant disables GET/runtime reconcile).
- Decision 10a fresh vs existing workspace eligibility & blocked-version markers.
- Atomic collision blocking with zero DB writes and clean retry after rename.
- Runtime gate (resolve_agent_preset_config) reconciles stale pack versions.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.admin.managed_resources.schemas import (
    ManagedRolloutApplyRequest,
    ManagedRolloutPreviewRequest,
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
from tracecat.agent.preset.service import (
    AgentPresetService,
    PresetDefaultModelUnavailableError,
)
from tracecat.agent.skill.dependencies import SkillToolDependencyService
from tracecat.agent.skill.schemas import SkillCreate
from tracecat.agent.skill.service import SkillService
from tracecat.auth.types import PlatformRole, Role
from tracecat.content_pack import manifest as pack_manifest_module
from tracecat.content_pack import service as pack_service_module
from tracecat.content_pack.manifest import load_manifest, read_skill_markdown
from tracecat.content_pack.service import ContentPackDisabledError, ContentPackService
from tracecat.content_pack.types import ContentPackManifest, ContentPackSkill
from tracecat.db.engine import get_async_engine
from tracecat.db.locks import derive_lock_key_from_parts, hold_pg_advisory_xact_lock
from tracecat.db.models import (
    AgentPreset,
    AgentPresetSkill,
    ManagedPresetSkillBinding,
    ManagedResource,
    ManagedTarget,
    Organization,
    PlatformSetting,
    Skill,
    SkillBlob,
    SkillVersion,
    SkillVersionFile,
    Table,
    User,
    Workspace,
    WorkspaceSyncResourceMapping,
)
from tracecat.exceptions import TracecatConflictError
from tracecat.managed_resources.enums import (
    ManagedResourcePackage,
    ManagedRolloutStatus,
)
from tracecat.managed_resources.guard import (
    ManagedResourceLockedError,
    managed_write_bypass,
)
from tracecat.managed_resources.rollout import ManagedRolloutEngine
from tracecat.managed_resources.source_setting import (
    MANAGED_RESOURCES_SOURCE_KEY,
    ManagedSourceSetting,
)
from tracecat.tables.enums import SqlType
from tracecat.tables.schemas import TableColumnCreate, TableCreate, TableUpdate
from tracecat.tables.service import TablesService
from tracecat.workspace_sync.adapters.base import CONTENT_PACK_MAPPING_NAMESPACE
from tracecat.workspace_sync.enums import SyncResourceType, VcsProvider
from tracecat.workspace_sync.schemas import WorkspaceSyncExportRequest

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("db", "blob_store")]


@pytest.fixture(scope="session", autouse=True)
def workflow_bucket() -> Iterator[None]:
    """Disable MinIO-dependent workflow bucket setup for these tests."""
    yield


@pytest.fixture(autouse=True)
def single_tenant_mode(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run delivery tests in single-tenant OSS mode without requiring registry index sync."""
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)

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
                "schedule:update",
                "secret:create",
                "secret:update",
                "variable:create",
                "variable:update",
            }
        ),
    )


async def _new_workspace(
    session: AsyncSession,
    org: Organization,
    *,
    name: str,
    eligible: bool = True,
) -> Workspace:
    ws = Workspace(
        name=name,
        organization_id=org.id,
        content_pack_auto_install_eligible=eligible,
    )
    session.add(ws)
    await session.commit()
    return ws


async def test_fresh_vs_existing_workspace_auto_install_rules(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decision 10a: only untouched fresh workspaces auto-install once."""
    audited: list[dict[str, Any]] = []

    async def _capture_audit(_session: AsyncSession, **kwargs: Any) -> None:
        audited.append(kwargs)

    monkeypatch.setattr(pack_service_module, "audit_managed_event", _capture_audit)
    # 1. Pre-existing workspace (eligible=False, even when completely empty) never auto-installs.
    existing_ws = await _new_workspace(
        session, svc_organization, name="preexisting-empty", eligible=False
    )
    existing_svc = ContentPackService(session, role=_oss_role(existing_ws))
    assert await existing_svc.ensure_auto_installed_or_reconciled() is False
    status = await existing_svc.get_status()
    assert status.install.installed is False
    assert status.install.can_auto_install is False

    # 2. Fresh workspace with a custom resource never auto-installs and flips eligible=False.
    dirty_ws = await _new_workspace(
        session, svc_organization, name="fresh-with-custom-table", eligible=True
    )
    dirty_role = _oss_role(dirty_ws)
    await TablesService(session, role=dirty_role).create_table(
        TableCreate(
            name="custom_alerts",
            columns=[TableColumnCreate(name="title", type=SqlType.TEXT)],
        )
    )
    dirty_svc = ContentPackService(session, role=dirty_role)
    assert await dirty_svc.ensure_auto_installed_or_reconciled() is False
    await session.refresh(dirty_ws)
    assert dirty_ws.content_pack_auto_install_eligible is False
    assert (await dirty_svc.get_status()).install.installed is False

    # 3. Untouched fresh workspace auto-installs once as managed content_pack rows.
    fresh_ws = await _new_workspace(
        session, svc_organization, name="fresh-untouched", eligible=True
    )
    fresh_svc = ContentPackService(session, role=_oss_role(fresh_ws))
    assert await fresh_svc.ensure_auto_installed_or_reconciled() is True
    await session.refresh(fresh_ws)
    assert fresh_ws.content_pack_auto_install_eligible is False
    assert fresh_ws.content_pack_blocked_version is None

    # Second GET is a no-op.
    assert await fresh_svc.ensure_auto_installed_or_reconciled() is False

    status = await fresh_svc.get_status()
    manifest = load_manifest()
    assert status.install.installed is True
    assert status.install.installed_version == manifest.version
    assert status.install.available_version == manifest.version
    assert status.install.collisions == []

    rows = (
        await session.scalars(
            select(ManagedResource).where(ManagedResource.workspace_id == fresh_ws.id)
        )
    ).all()
    expected_count = (
        len(manifest.skills)
        + len(manifest.agents)
        + len(manifest.workflows)
        + len(manifest.tables)
    )
    assert len(rows) == expected_count
    assert all(row.package == ManagedResourcePackage.CONTENT_PACK.value for row in rows)
    assert all(row.source_id.startswith("content_pack:") for row in rows)
    assert all(bool(row.source_path) for row in rows)
    assert all(row.deployed_tag == manifest.version for row in rows)

    # Managed write guard locks installed pack rows for normal customer edits.
    okta_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == fresh_ws.id,
            AgentPreset.slug == "tc-identity-agent",
        )
    )
    assert okta_preset is not None
    with pytest.raises(ManagedResourceLockedError):
        await AgentPresetService(session, role=_oss_role(fresh_ws)).update_preset(
            okta_preset,
            AgentPresetUpdate(name="Mutated by user"),
        )

    # System-actor audit event delivered to organization sink.
    assert len(audited) == 1
    assert audited[0]["actor"] is None
    assert audited[0]["resource_type"] == "content_pack"
    assert audited[0]["action"] == "apply"
    assert audited[0]["target_workspace_id"] == fresh_ws.id
    assert audited[0]["target_organization_id"] == fresh_ws.organization_id


async def test_upgrade_updates_skill_row_preserves_customer_bindings_and_never_downgrades(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrading SemVer updates SKILL.md on the published row (not a no-op!) and preserves customer skills."""
    ws = await _new_workspace(
        session, svc_organization, name="upgrade-target", eligible=True
    )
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

    upgraded = await svc.ensure_auto_installed_or_reconciled()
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
                ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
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

    assert await svc.ensure_auto_installed_or_reconciled() is False
    await svc.install()
    tags_after_old_pod = set(
        await session.scalars(
            select(ManagedResource.deployed_tag).where(
                ManagedResource.workspace_id == ws.id,
                ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
            )
        )
    )
    assert tags_after_old_pod == {"0.2.0"}


async def test_collision_blocks_atomically_with_zero_writes_and_retries_after_rename(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """A name collision writes zero pack rows, persists blocked_version, and succeeds after rename."""
    ws = await _new_workspace(
        session, svc_organization, name="collision-ws", eligible=True
    )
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

    await session.refresh(ws)
    assert ws.content_pack_blocked_version == load_manifest().version
    assert ws.content_pack_auto_install_eligible is False

    status = await svc.get_status()
    assert status.install.installed is False
    assert [c.identity for c in status.install.collisions] == ["tc_devices"]

    # Rename the colliding table away from tc_ and retry install -> succeeds cleanly.
    await TablesService(session, role=role).update_table(
        colliding_table, TableUpdate(name="legacy_devices")
    )
    installed_status = await svc.install()
    assert installed_status.install.installed is True
    assert installed_status.install.collisions == []
    await session.refresh(ws)
    assert ws.content_pack_blocked_version is None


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
        session, svc_organization, name="cloud-managed-ws", eligible=True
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
    pack_ws = await _new_workspace(
        session, svc_organization, name="oss-pack-ws", eligible=True
    )
    await ContentPackService(session, role=_oss_role(pack_ws)).install()
    with pytest.raises(TracecatConflictError, match="built-in content pack"):
        await admin.assign_target(
            ManagedTargetCreate(workspace_id=pack_ws.id, pinned_tag="v1.0.0")
        )


async def test_rollout_apply_and_unassign_leave_content_pack_rows_untouched(
    session: AsyncSession,
    svc_organization: Organization,
    svc_role: Role,
) -> None:
    """Defense in depth: ManagedRolloutEngine apply + unassign ignore content_pack rows."""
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
    # Bind a published rollout skill to qa-triage-parent so the rollout exercises
    # _record_package_skills and _clear_target's ManagedPresetSkillBinding delete.
    source_skill_svc = SkillService(session, role=svc_role)
    rollout_skill = await source_skill_svc.create_skill(
        SkillCreate(name="rollout-helper-skill", description="Rollout test skill")
    )
    await source_skill_svc.publish_skill(rollout_skill.id)
    source_preset = await session.scalar(
        select(AgentPreset).where(
            AgentPreset.workspace_id == svc_role.workspace_id,
            AgentPreset.slug == "qa-triage-parent",
        )
    )
    assert source_preset is not None
    await AgentPresetService(session, role=svc_role).update_preset(
        source_preset,
        AgentPresetUpdate(
            skills=[AgentPresetSkillBindingBase(skill_id=rollout_skill.id)]
        ),
    )

    await source.export_workspace(
        WorkspaceSyncExportRequest(
            message="Package v1.0.0",
            branch="main",
            package_include=[
                "skills/rollout-helper-skill/**",
                "agent_presets/qa-triage-parent/**",
                "tables/qa_indicators/**",
            ],
        )
    )
    fake_vcs.create_tag(GIT_URL, tag="v1.0.0", ref="main")

    # Install content pack into a workspace, then bypass assign_target guard by
    # inserting ManagedTarget directly to verify rollout engine isolation itself.
    ws = await _new_workspace(
        session, svc_organization, name="dual-isolation-ws", eligible=True
    )
    await ContentPackService(session, role=_oss_role(ws)).install()

    pack_rows_before = set(
        await session.scalars(
            select(ManagedResource.id).where(
                ManagedResource.workspace_id == ws.id,
                ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
            )
        )
    )
    pack_bindings_before = set(
        (
            await session.execute(
                select(
                    ManagedPresetSkillBinding.preset_id,
                    ManagedPresetSkillBinding.skill_id,
                ).where(ManagedPresetSkillBinding.workspace_id == ws.id)
            )
        )
        .tuples()
        .all()
    )
    assert pack_rows_before
    assert pack_bindings_before

    target = ManagedTarget(workspace_id=ws.id, pinned_tag="v1.0.0")
    session.add(target)
    await session.commit()

    admin_user = User(
        id=uuid.uuid4(),
        email=f"rollout-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test",
    )
    session.add(admin_user)
    await session.commit()
    engine = ManagedRolloutEngine(session, transport_factory=fake_vcs.transport_factory)

    class _InlineRunner:
        async def start(self, rollout_id: uuid.UUID, phase: Any) -> None:
            if phase == "preview":
                await engine.preview(rollout_id)
            else:
                await engine.apply(rollout_id)

    admin = AdminManagedResourcesService(
        session,
        PlatformRole(type="user", user_id=admin_user.id, service_id="tracecat-api"),
        transport_factory=fake_vcs.transport_factory,
        runner=_InlineRunner(),
    )

    # 1. Apply rollout v1.0.0.
    with no_registry_lock():
        previews = await admin.preview_rollouts(
            ManagedRolloutPreviewRequest(target_ids=[target.id], tag="v1.0.0")
        )
        applied = await admin.apply_rollouts(
            ManagedRolloutApplyRequest(rollout_ids=[p.id for p in previews])
        )
    assert [r.status for r in applied] == [ManagedRolloutStatus.APPLIED]

    pack_rows_after_apply = set(
        await session.scalars(
            select(ManagedResource.id).where(
                ManagedResource.workspace_id == ws.id,
                ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
            )
        )
    )
    assert pack_rows_after_apply == pack_rows_before

    # Verify rollout recorded its own preset skill binding alongside content-pack's.
    all_bindings_after_apply = set(
        (
            await session.execute(
                select(
                    ManagedPresetSkillBinding.preset_id,
                    ManagedPresetSkillBinding.skill_id,
                ).where(ManagedPresetSkillBinding.workspace_id == ws.id)
            )
        )
        .tuples()
        .all()
    )
    assert pack_bindings_before.issubset(all_bindings_after_apply)
    assert len(all_bindings_after_apply) > len(pack_bindings_before)

    # 2. Unassign rollout target (preview + apply).
    with no_registry_lock():
        unassign_preview = await admin.unassign_target(target.id)
        unassign_applied = await admin.apply_rollouts(
            ManagedRolloutApplyRequest(rollout_ids=[unassign_preview.id])
        )
    assert [r.status for r in unassign_applied] == [ManagedRolloutStatus.APPLIED]

    # All managed_rollout rows are gone, while ALL content_pack rows & bindings survive!
    rollout_rows_remaining = (
        await session.scalars(
            select(ManagedResource.id).where(
                ManagedResource.workspace_id == ws.id,
                ManagedResource.package == ManagedResourcePackage.MANAGED_ROLLOUT.value,
            )
        )
    ).all()
    assert rollout_rows_remaining == []

    pack_rows_after_unassign = set(
        await session.scalars(
            select(ManagedResource.id).where(
                ManagedResource.workspace_id == ws.id,
                ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
            )
        )
    )
    pack_bindings_after_unassign = set(
        (
            await session.execute(
                select(
                    ManagedPresetSkillBinding.preset_id,
                    ManagedPresetSkillBinding.skill_id,
                ).where(ManagedPresetSkillBinding.workspace_id == ws.id)
            )
        )
        .tuples()
        .all()
    )
    assert pack_rows_after_unassign == pack_rows_before
    assert pack_bindings_after_unassign == pack_bindings_before


async def test_retired_pack_item_converges_in_one_reconcile_without_deleting_resource(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dropping a skill in v0.2.0 converges in one reconcile and unlocks (never deletes) it."""
    ws = await _new_workspace(
        session, svc_organization, name="retire-item-ws", eligible=True
    )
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

    assert await svc.ensure_auto_installed_or_reconciled() is True
    # Must converge in ONE reconcile — second call is a no-op (no infinite loop!).
    assert await svc.ensure_auto_installed_or_reconciled() is False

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
            ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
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


async def test_concurrent_reconcile_skips_when_advisory_lock_held(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under wait=False, a second reconciler skips immediately while the PG lock is held."""
    ws = await _new_workspace(
        session, svc_organization, name="concurrent-lock-ws", eligible=True
    )
    role = _oss_role(ws)
    svc = ContentPackService(session, role=role)
    await svc.install()

    v2_manifest = load_manifest().model_copy(update={"version": "0.2.0"})
    monkeypatch.setattr(
        ContentPackService, "manifest", property(lambda _self: v2_manifest)
    )

    lock_key = derive_lock_key_from_parts("content_pack_install", str(ws.id))
    async with hold_pg_advisory_xact_lock(get_async_engine(), lock_key, wait=True):
        assert await svc.ensure_auto_installed_or_reconciled() is False

    # Still on 0.1.0 because the second caller skipped cleanly.
    assert (await svc.get_status()).install.installed_version == load_manifest().version


async def test_runtime_gate_reconciles_in_isolated_session_preserving_caller_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime reconcile uses its own session so caller row locks and tx state stay intact."""
    engine = get_async_engine()
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    base_manifest = load_manifest()

    # Seed committed org + workspace + v0.1.0 pack on a real connection so a second
    # isolated session sees them, and clean up thoroughly in finally.
    async with AsyncSession(engine, expire_on_commit=False) as setup_session:
        org = Organization(
            id=org_id,
            name="Runtime Reconcile Org",
            slug=f"rt-reconcile-{org_id.hex[:8]}",
            is_active=True,
        )
        ws = Workspace(
            id=ws_id,
            organization_id=org_id,
            name="runtime-reconcile-ws",
            content_pack_auto_install_eligible=True,
        )
        setup_session.add_all([org, ws])
        await setup_session.commit()
        role = _oss_role(ws)
        await ContentPackService(setup_session, role=role).install()

    try:
        updated_agents = [
            agent.model_copy(
                update={"instructions": agent.instructions + "\nRuntime v0.2.0 rule."}
            )
            if agent.slug == "tc-identity-agent"
            else agent
            for agent in base_manifest.agents
        ]
        v2_manifest = base_manifest.model_copy(
            update={"version": "0.2.0", "agents": updated_agents}
        )
        monkeypatch.setattr(
            ContentPackService, "manifest", property(lambda _self: v2_manifest)
        )

        # Simulate run_turn: caller holds SELECT ... FOR UPDATE on a row AND has
        # uncommitted state in its transaction when resolve_agent_preset_config runs.
        async with AsyncSession(engine, expire_on_commit=False) as caller_session:
            locked_org = await caller_session.scalar(
                select(Organization).where(Organization.id == org_id).with_for_update()
            )
            assert locked_org is not None
            locked_org.name = "Uncommitted Caller Name"
            await caller_session.flush()

            with pytest.raises(PresetDefaultModelUnavailableError):
                await AgentPresetService(
                    caller_session, role=role
                ).resolve_agent_preset_config(slug="tc-identity-agent")

            # 1. Caller's FOR UPDATE row lock MUST still be held (another connection
            #    trying FOR UPDATE NOWAIT must fail with LockNotAvailable).
            async with AsyncSession(engine, expire_on_commit=False) as probe_session:
                with pytest.raises(DBAPIError):
                    await probe_session.execute(
                        text(
                            "SELECT id FROM organization WHERE id = :org_id FOR UPDATE NOWAIT"
                        ),
                        {"org_id": org_id},
                    )
                await probe_session.rollback()

            # 2. Caller's uncommitted write is still pending on caller_session.
            assert locked_org.name == "Uncommitted Caller Name"

            # 3. Meanwhile, the isolated reconcile upgraded the pack to v0.2.0.
            async with AsyncSession(engine, expire_on_commit=False) as check_session:
                preset = await check_session.scalar(
                    select(AgentPreset).where(
                        AgentPreset.workspace_id == ws_id,
                        AgentPreset.slug == "tc-identity-agent",
                    )
                )
                assert preset is not None
                assert "Runtime v0.2.0 rule." in (preset.instructions or "")

            # 4. A failing runtime reconcile (non-Tracecat RuntimeError) must NOT
            #    roll back caller_session and MUST persist content_pack_blocked_version.
            v3_manifest = v2_manifest.model_copy(update={"version": "0.3.0"})
            monkeypatch.setattr(
                ContentPackService, "manifest", property(lambda _self: v3_manifest)
            )

            async def _boom(*_args: Any, **_kwargs: Any) -> bool:
                raise RuntimeError("Unexpected runtime reconcile crash")

            monkeypatch.setattr(ContentPackService, "_apply_under_lock", _boom)
            assert (
                await ContentPackService(caller_session, role=role).ensure_reconciled()
                is False
            )
            # Caller's row lock and uncommitted change are still untouched!
            assert locked_org.name == "Uncommitted Caller Name"
            async with AsyncSession(engine, expire_on_commit=False) as probe_session:
                with pytest.raises(DBAPIError):
                    await probe_session.execute(
                        text(
                            "SELECT id FROM organization WHERE id = :org_id FOR UPDATE NOWAIT"
                        ),
                        {"org_id": org_id},
                    )
                await probe_session.rollback()
                refreshed_ws = await probe_session.scalar(
                    select(Workspace).where(Workspace.id == ws_id)
                )
                assert refreshed_ws is not None
                assert refreshed_ws.content_pack_blocked_version == "0.3.0"

            await caller_session.rollback()

        # 5. Multi-tenant skips runtime reconcile and refuses explicit install.
        monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", True)
        async with AsyncSession(engine, expire_on_commit=False) as mt_session:
            assert (
                await ContentPackService(mt_session, role=role).ensure_reconciled()
                is False
            )
            with pytest.raises(ContentPackDisabledError):
                await ContentPackService(mt_session, role=role).install()
    finally:
        monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)
        async with AsyncSession(engine, expire_on_commit=False) as cleanup_session:
            await cleanup_session.execute(
                delete(Workspace).where(Workspace.id == ws_id)
            )
            await cleanup_session.execute(
                delete(Organization).where(Organization.id == org_id)
            )
            await cleanup_session.commit()


async def test_builtin_workflows_install_offline_schedules_survive_upgrade_and_gate_runtime(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Built-in workflows install as locked managed resources with offline schedules,
    preserve user-enabled schedules across upgrades, block on alias collisions,
    and enforce runtime connection availability per run environment.
    """
    from pydantic import SecretStr
    from temporalio.exceptions import ApplicationError

    from tracecat.content_pack.workflow_gate import (
        check_content_pack_workflow_availability,
        list_content_pack_workflow_aliases,
    )
    from tracecat.db.models import Schedule, Workflow
    from tracecat.identifiers.workflow import WorkflowUUID
    from tracecat.runtime.errors import RuntimeErrorKind
    from tracecat.secrets.enums import SecretType
    from tracecat.secrets.schemas import SecretCreate, SecretKeyValue
    from tracecat.secrets.service import SecretsService
    from tracecat.temporal.errors import extract_error_classification
    from tracecat.workflow.management.management import WorkflowsManagementService
    from tracecat.workflow.management.schemas import WorkflowUpdate
    from tracecat.workflow.schedules import service as schedules_service_module
    from tracecat.workflow.schedules.schemas import ScheduleUpdate
    from tracecat.workflow.schedules.service import WorkflowSchedulesService

    workspace = await _new_workspace(
        session, svc_organization, name="workflow-delivery-ws", eligible=True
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
    aliases = await list_content_pack_workflow_aliases(session, workspace.id)
    assert aliases[cs_wf_id] == "tc_inventory_crowdstrike"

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
    assert await svc.ensure_auto_installed_or_reconciled() is True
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

    # Restore original manifest for runtime gate checks.
    monkeypatch.undo()
    monkeypatch.setattr(config, "TRACECAT__EE_MULTI_TENANT", False)

    # 3. Runtime availability gate blocks when CrowdStrike is disconnected.
    with pytest.raises(ApplicationError) as exc_info:
        await check_content_pack_workflow_availability(
            session,
            role=role,
            workflow_id=cs_wf_id,
            workflow_alias="tc_inventory_crowdstrike",
            environment="default",
        )
    assert exc_info.value.non_retryable is True
    classification = extract_error_classification(exc_info.value)
    assert classification is not None
    assert classification.kind == RuntimeErrorKind.WORKFLOW_CONTENT_PACK_UNAVAILABLE
    assert "CrowdStrike Falcon" in str(exc_info.value)

    # 4. Connecting CrowdStrike in `default` makes `default` pass, while `staging` still blocks.
    secrets_svc = SecretsService(session, role=role)
    await secrets_svc.create_secret(
        SecretCreate(
            name="crowdstrike",
            type=SecretType.CUSTOM,
            environment="default",
            keys=[
                SecretKeyValue(key="CROWDSTRIKE_CLIENT_ID", value=SecretStr("cid")),
                SecretKeyValue(
                    key="CROWDSTRIKE_CLIENT_SECRET", value=SecretStr("csec")
                ),
            ],
        )
    )
    await check_content_pack_workflow_availability(
        session,
        role=role,
        workflow_id=cs_wf_id,
        workflow_alias="tc_inventory_crowdstrike",
        environment="default",
    )
    with pytest.raises(ApplicationError, match="staging"):
        await check_content_pack_workflow_availability(
            session,
            role=role,
            workflow_id=cs_wf_id,
            workflow_alias="tc_inventory_crowdstrike",
            environment="staging",
        )

    # 5. Once detached/unmanaged (no content_pack row), the gate lets it through.
    await session.execute(
        delete(ManagedResource).where(
            ManagedResource.workspace_id == workspace.id,
            ManagedResource.local_id == cs_wf_id,
        )
    )
    await session.flush()
    await check_content_pack_workflow_availability(
        session,
        role=role,
        workflow_id=cs_wf_id,
        workflow_alias="tc_inventory_crowdstrike",
        environment="staging",
    )

    # 6. Workflow alias collision blocks install atomically with zero writes.
    colliding_ws = await _new_workspace(
        session, svc_organization, name="workflow-collision-ws", eligible=False
    )
    colliding_role = _oss_role(colliding_ws)
    session.add(
        Workflow(
            workspace_id=colliding_ws.id,
            title="Existing custom workflow",
            alias="tc_inventory_crowdstrike",
            description="Colliding alias",
        )
    )
    await session.flush()
    colliding_svc = ContentPackService(session, role=colliding_role)
    with pytest.raises(TracecatConflictError) as conflict_exc:
        await colliding_svc.install()
    detail = conflict_exc.value.detail
    assert isinstance(detail, dict)
    assert detail["code"] == "content_pack_name_collision"
    assert any(
        c["resource_type"] == "workflow" and c["identity"] == "tc_inventory_crowdstrike"
        for c in detail["collisions"]
    )
    # Zero content-pack managed rows written.
    count = await session.scalar(
        select(func.count(ManagedResource.id)).where(
            ManagedResource.workspace_id == colliding_ws.id,
            ManagedResource.package == ManagedResourcePackage.CONTENT_PACK.value,
        )
    )
    assert count == 0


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
    from tracecat.secrets.schemas import SecretCreate, SecretKeyValue
    from tracecat.secrets.service import SecretsService

    workspace = await _new_workspace(
        session, svc_organization, name="connection-test-ws", eligible=False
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


async def test_resolve_content_pack_alias_savepoint_keeps_caller_session_alive_on_db_error(
    session: AsyncSession,
    svc_organization: Organization,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DB error during caller-session alias lookup rolls back only its SAVEPOINT,
    leaving the caller's Postgres transaction usable for the rest of dispatch.
    """
    from unittest.mock import MagicMock

    from sqlalchemy import text

    from tracecat.content_pack import workflow_gate as wf_gate_module
    from tracecat.workflow.executions.service import WorkflowExecutionsService

    workspace = await _new_workspace(
        session, svc_organization, name="alias-savepoint-ws", eligible=False
    )
    role = _oss_role(workspace)

    async def _failing_sql_lookup(
        caller_session: AsyncSession, _workspace_id: uuid.UUID, _workflow_id: uuid.UUID
    ) -> str | None:
        # Execute a real Postgres error (DivisionByZero) that would abort the
        # surrounding transaction if not isolated inside begin_nested().
        await caller_session.execute(text("SELECT 1 / 0"))
        return None

    monkeypatch.setattr(
        wf_gate_module, "lookup_content_pack_workflow_alias", _failing_sql_lookup
    )
    exec_svc = WorkflowExecutionsService(client=MagicMock(), role=role, session=session)
    alias = await exec_svc._resolve_content_pack_alias(
        uuid.uuid4(), use_caller_session=True
    )
    assert alias is None

    # The caller's transaction must still be alive (no InFailedSqlTransaction).
    ws_name = await session.scalar(
        select(Workspace.name).where(Workspace.id == workspace.id)
    )
    assert ws_name == "alias-savepoint-ws"


async def test_save_last_test_reloads_workspace_settings_with_populate_existing(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """_save_last_test must refresh a Workspace already in the session identity map
    so concurrent/out-of-session settings updates are not overwritten."""
    from datetime import UTC, datetime

    from sqlalchemy import update

    from tracecat.content_pack.schemas import ConnectionTestOutcome, ConnectionTestRead

    ws = await _new_workspace(
        session, svc_organization, name="populate-existing-ws", eligible=False
    )
    role = _oss_role(ws)
    # Keep `ws` cached in `session`'s identity map with empty settings.
    assert ws.settings is None or "content_pack_last_tests" not in ws.settings

    # Simulate an out-of-session update to workspace.settings without synchronizing
    # the identity map, leaving `ws.settings` stale in `session`.
    okta_result = ConnectionTestRead(
        connection_id="okta",
        outcome=ConnectionTestOutcome.OK,
        http_status=200,
        message="ok",
        tested_at=datetime.now(UTC),
    )
    await session.execute(
        update(Workspace)
        .where(Workspace.id == ws.id)
        .values(
            settings={
                "content_pack_last_tests": {"okta": okta_result.model_dump(mode="json")}
            }
        )
        .execution_options(synchronize_session=False)
    )
    assert ws.settings is None or "content_pack_last_tests" not in ws.settings

    # Now save a CrowdStrike result using the same session whose cached Workspace
    # still holds stale settings; populate_existing=True must preserve Okta too.
    cs_result = ConnectionTestRead(
        connection_id="crowdstrike",
        outcome=ConnectionTestOutcome.OK,
        http_status=201,
        message="ok",
        tested_at=datetime.now(UTC),
    )
    svc = ContentPackService(session, role=role)
    await svc._save_last_test("crowdstrike", cs_result)

    refreshed = await session.scalar(
        select(Workspace)
        .where(Workspace.id == ws.id)
        .execution_options(populate_existing=True)
    )
    assert refreshed is not None
    saved = (refreshed.settings or {}).get("content_pack_last_tests", {})
    assert set(saved.keys()) == {"okta", "crowdstrike"}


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
    ws = await _new_workspace(
        session, svc_organization, name="wf-tc-prefix-ws", eligible=False
    )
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

    ws = await _new_workspace(
        session, svc_organization, name="rls-savepoint-ws", eligible=False
    )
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


async def test_skill_collision_error_instructs_removal_not_rename(
    session: AsyncSession,
    svc_organization: Organization,
) -> None:
    """Skill slugs are immutable on rename, so a skill collision 409 instructs removal."""
    from tracecat.agent.skill.service import SkillService

    ws = await _new_workspace(
        session, svc_organization, name="skill-collision-msg-ws", eligible=True
    )
    role = _oss_role(ws)
    skill_svc = SkillService(session, role=role)
    with managed_write_bypass():
        await skill_svc.create_skill(
            SkillCreate(
                name="tc-identity-okta",
                description="Pre-existing custom skill",
            )
        )

    svc = ContentPackService(session, role=role)
    with pytest.raises(TracecatConflictError) as exc_info:
        await svc.install()
    msg = str(exc_info.value)
    assert exc_info.value.detail is not None
    assert exc_info.value.detail["code"] == "content_pack_name_collision"
    assert "Remove the conflicting skill(s)" in msg
    assert "does not change its slug" in msg
    assert "Rename or remove" not in msg
