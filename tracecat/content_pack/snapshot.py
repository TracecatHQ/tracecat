"""Build an in-memory workspace-sync snapshot and writer role for the content pack."""

from __future__ import annotations

import hashlib
import json

from tracecat.auth.types import Role
from tracecat.content_pack.manifest import (
    SKILL_FILENAME,
    load_workflow_spec,
    read_skill_markdown,
    read_workflow_yaml,
    skill_frontmatter,
)
from tracecat.content_pack.types import (
    CONTENT_PACK_SOURCE_ID_PREFIX,
    ContentPackManifest,
    SemVer,
    content_pack_identity_from_source_id,
    content_pack_source_id,
    is_newer_version,
    parse_pack_version,
)
from tracecat.db.models import Workspace
from tracecat.workspace_sync.enums import SyncResourceType
from tracecat.workspace_sync.schemas import (
    AgentPresetResourceSpec,
    AgentPresetSkillBinding,
    SkillFileSpec,
    SkillResourceSpec,
    TableColumnSpec,
    TableResourceSpec,
    WorkflowResourceSpec,
    WorkspaceRemoteSnapshot,
    WorkspaceSpec,
)
from tracecat.workspace_sync.service import _pull_scopes_for_spec
from tracecat.workspace_sync.types import ResourcePathMap

__all__ = [
    "CONTENT_PACK_SOURCE_ID_PREFIX",
    "SemVer",
    "build_content_pack_snapshot",
    "compute_content_pack_sha",
    "content_pack_identity_from_source_id",
    "content_pack_source_id",
    "content_pack_writer_role",
    "content_pack_writer_scopes",
    "is_newer_version",
    "parse_pack_version",
]


def compute_content_pack_sha(manifest: ContentPackManifest) -> str:
    """Return a deterministic SHA-256 digest of the manifest and packaged files."""
    hasher = hashlib.sha256()
    canonical_manifest = json.dumps(
        manifest.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    hasher.update(b"manifest\0")
    hasher.update(canonical_manifest)
    for skill in sorted(manifest.skills, key=lambda item: item.slug):
        markdown = read_skill_markdown(skill).encode("utf-8")
        hasher.update(b"\0skill\0")
        hasher.update(skill.slug.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(markdown)
    for workflow in sorted(manifest.workflows, key=lambda item: item.alias):
        raw_yaml = read_workflow_yaml(workflow).encode("utf-8")
        hasher.update(b"\0workflow\0")
        hasher.update(workflow.alias.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(raw_yaml)
    return hasher.hexdigest()


def build_content_pack_snapshot(
    manifest: ContentPackManifest,
) -> tuple[WorkspaceRemoteSnapshot, str]:
    """Build an in-memory ``WorkspaceRemoteSnapshot`` and canonical ``content_sha``.

    Snapshot keys use the prefixed ``content_pack:<identity>`` ``source_id`` so
    sync mappings and ``managed_resource.source_id`` match identically, and
    every item carries a deterministic non-null ``source_path``.
    """
    content_sha = compute_content_pack_sha(manifest)
    skills: dict[str, SkillResourceSpec] = {}
    agent_presets: dict[str, AgentPresetResourceSpec] = {}
    workflows: dict[str, WorkflowResourceSpec] = {}
    tables: dict[str, TableResourceSpec] = {}
    paths: ResourcePathMap = {
        SyncResourceType.SKILL: {},
        SyncResourceType.AGENT_PRESET: {},
        SyncResourceType.WORKFLOW: {},
        SyncResourceType.TABLE: {},
    }

    for skill in manifest.skills:
        markdown = read_skill_markdown(skill)
        frontmatter = skill_frontmatter(skill)
        file_sha = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
        source_id = content_pack_source_id(skill.slug)
        skills[source_id] = SkillResourceSpec(
            id=source_id,
            slug=skill.slug,
            name=frontmatter.name,
            description=frontmatter.description,
            files=[SkillFileSpec(path=SKILL_FILENAME, sha256=file_sha)],
            file_contents={SKILL_FILENAME: markdown},
        )
        paths[SyncResourceType.SKILL][source_id] = f"skills/{skill.slug}/skill.yml"

    for agent in manifest.agents:
        source_id = content_pack_source_id(agent.slug)
        slot_categories = {slot.category for slot in agent.slots}
        bindings = [
            AgentPresetSkillBinding(slug=skill.slug)
            for skill in manifest.skills
            if skill.category in slot_categories
        ]
        agent_presets[source_id] = AgentPresetResourceSpec(
            id=source_id,
            slug=agent.slug,
            name=agent.name,
            instructions=agent.instructions,
            skills=bindings,
            inherit_default_model=True,
            is_workspace_default=None,
            use_in_chat=None,
        )
        paths[SyncResourceType.AGENT_PRESET][source_id] = f"agents/{agent.slug}.yml"

    for workflow in manifest.workflows:
        source_id = content_pack_source_id(workflow.alias)
        spec_wf = load_workflow_spec(workflow).model_copy(
            update={"id": source_id, "alias": workflow.alias}
        )
        workflows[source_id] = spec_wf
        paths[SyncResourceType.WORKFLOW][source_id] = f"workflows/{workflow.alias}.yml"

    for table in manifest.tables:
        source_id = content_pack_source_id(table.name)
        tables[source_id] = TableResourceSpec(
            id=source_id,
            name=table.name,
            columns=[
                TableColumnSpec(
                    name=column.name,
                    type=column.type.value.lower(),
                    unique=True if column.unique else None,
                )
                for column in table.columns
            ],
        )
        paths[SyncResourceType.TABLE][source_id] = f"tables/{table.name}/table.yml"

    spec = WorkspaceSpec(
        skills=skills,
        agent_presets=agent_presets,
        workflows=workflows,
        tables=tables,
    )
    snapshot = WorkspaceRemoteSnapshot(
        commit_sha=content_sha,
        files={},
        spec=spec,
        paths=paths,
    )
    return snapshot, content_sha


def content_pack_writer_scopes(spec: WorkspaceSpec) -> frozenset[str]:
    """Derive the exact workspace-sync read/create/update scopes needed by ``spec``.

    Derived directly from :func:`_pull_scopes_for_spec` for both preview
    (``dry_run=True``) and apply (``dry_run=False``), plus schedule creation
    when packaged workflows ship default offline schedules, so the system writer
    never carries wildcard, secret, variable, or workspace-update scopes.
    """
    scopes = _pull_scopes_for_spec(spec, dry_run=True) | _pull_scopes_for_spec(
        spec, dry_run=False
    )
    if any(workflow.schedules for workflow in spec.workflows.values()):
        scopes |= {"schedule:read", "schedule:create"}
    return frozenset(scopes)


def content_pack_writer_role(workspace: Workspace, spec: WorkspaceSpec) -> Role:
    """Return the narrow workspace-scoped service role used to apply the content pack."""
    return Role(
        type="service",
        service_id="tracecat-service",
        organization_id=workspace.organization_id,
        workspace_id=workspace.id,
        scopes=content_pack_writer_scopes(spec),
    )
