"""Compute the builtin bundle's status and install it."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Sequence

from sqlalchemy import select

from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.preset.schemas import (
    AgentPresetCreate,
    AgentPresetSkillBindingBase,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.schemas import DefaultModelSelection
from tracecat.agent.service import AgentManagementService
from tracecat.agent.skill.schemas import SkillUpload, SkillUploadFile
from tracecat.agent.skill.service import SkillService
from tracecat.builtin_bundle.evaluate import evaluate_bundle
from tracecat.builtin_bundle.facts import BuiltinBundleFactsService
from tracecat.builtin_bundle.manifest import load_manifest, read_skill_markdown
from tracecat.builtin_bundle.schemas import (
    BuiltinBundleRead,
    InstallStatusRead,
    ModelStatusRead,
)
from tracecat.builtin_bundle.types import BundleManifest, ModelUnavailableReason
from tracecat.db.models import AgentPreset, Skill, Table
from tracecat.exceptions import TracecatValidationError
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.service import BaseWorkspaceService
from tracecat.tables.schemas import TableColumnCreate, TableCreate
from tracecat.tables.service import TablesService


class BuiltinBundleModelRequiredError(TracecatValidationError):
    """The bundle can't install until the organization has a default model."""


class BuiltinBundleService(BaseWorkspaceService):
    """Compute and install the builtin bundle for one workspace."""

    service_name = "builtin_bundle"

    @property
    def manifest(self) -> BundleManifest:
        return load_manifest()

    # === Status ===

    async def get_status(self) -> BuiltinBundleRead:
        """Compute every status in the bundle for this workspace."""
        facts = await BuiltinBundleFactsService(
            self.session, role=self.role
        ).connection_facts()
        bundle = evaluate_bundle(
            self.manifest,
            facts,
            model=await self.model_status(),
            install=await self.install_status(),
        )
        counts = await self._action_counts([c.namespace for c in bundle.connections])
        for connection in bundle.connections:
            connection.action_count = counts.get(connection.namespace)
        return bundle

    async def _action_counts(self, namespaces: Sequence[str]) -> dict[str, int]:
        """Count the registry actions in each vendor namespace."""
        entries = await RegistryActionsService(
            self.session, role=self.role
        ).list_actions_from_index()
        counts = dict.fromkeys(namespaces, 0)
        for entry, _origin in entries:
            if entry.namespace in counts:
                counts[entry.namespace] += 1
        return counts

    async def model_status(self) -> ModelStatusRead:
        """Check that builtin agents can use the organization's default model.

        Three checks: the organization has a default, it is enabled for this
        workspace, and its provider has credentials.
        """
        org_default = await resolve_org_default_model(
            self.session, self.organization_id
        )
        if org_default is None:
            return ModelStatusRead(
                ready=False, reason=ModelUnavailableReason.NO_DEFAULT
            )
        models = await AgentModelAccessService(
            self.session, role=self.role
        ).list_workspace_models(self.workspace_id)
        reason: ModelUnavailableReason | None = None
        if models.default_catalog_id is None:
            reason = ModelUnavailableReason.NOT_ENABLED
        elif not await AgentManagementService(
            self.session, role=self.role
        ).get_catalog_credentials(models.default_catalog_id):
            reason = ModelUnavailableReason.NO_CREDENTIALS
        return ModelStatusRead(
            ready=reason is None,
            reason=reason,
            model_name=org_default.model_name,
            model_provider=org_default.model_provider,
        )

    async def install_status(self) -> InstallStatusRead:
        manifest = self.manifest
        skill_ids = await self._existing_skill_ids([s.slug for s in manifest.skills])
        agent_ids = await self._existing_preset_ids([a.slug for a in manifest.agents])
        table_ids = await self._existing_table_ids([t.name for t in manifest.tables])
        installed = (
            len(skill_ids) == len(manifest.skills)
            and len(agent_ids) == len(manifest.agents)
            and len(table_ids) == len(manifest.tables)
        )
        return InstallStatusRead(
            installed=installed,
            agent_ids=agent_ids,
            skill_ids=skill_ids,
            table_ids=table_ids,
        )

    async def _existing_skill_ids(self, slugs: Sequence[str]) -> dict[str, uuid.UUID]:
        rows = (
            await self.session.execute(
                select(Skill.slug, Skill.id).where(
                    Skill.workspace_id == self.workspace_id,
                    Skill.slug.in_(slugs),
                    Skill.deleted_at.is_(None),
                )
            )
        ).tuples()
        return {slug: skill_id for slug, skill_id in rows if slug is not None}

    async def _existing_preset_ids(self, slugs: Sequence[str]) -> dict[str, uuid.UUID]:
        rows = (
            await self.session.execute(
                select(AgentPreset.slug, AgentPreset.id).where(
                    AgentPreset.workspace_id == self.workspace_id,
                    AgentPreset.slug.in_(slugs),
                    AgentPreset.deleted_at.is_(None),
                )
            )
        ).tuples()
        return dict(rows.all())

    async def _existing_table_ids(self, names: Sequence[str]) -> dict[str, uuid.UUID]:
        rows = (
            await self.session.execute(
                select(Table.name, Table.id).where(
                    Table.workspace_id == self.workspace_id,
                    Table.name.in_(names),
                )
            )
        ).tuples()
        return dict(rows.all())

    # === Install ===

    async def install(self) -> BuiltinBundleRead:
        """Create the builtin skills, agents and tables that don't exist yet.

        v0 creates ordinary resources through their services and skips any
        resource whose reserved name already exists. It is idempotent, but not
        atomic, and the resources aren't locked yet.

        Raises:
            BuiltinBundleModelRequiredError: When no default model is set.
        """
        selection = await AgentManagementService(
            self.session, role=self.role
        ).get_default_model_selection()
        if selection is None:
            raise BuiltinBundleModelRequiredError(
                "Choose a default model before installing the builtin bundle",
                detail={"code": "default_model_required"},
            )
        manifest = self.manifest
        skill_ids = await self._install_skills(manifest)
        await self._install_agents(manifest, skill_ids, selection=selection)
        await self._install_tables(manifest)
        return await self.get_status()

    async def _install_skills(self, manifest: BundleManifest) -> dict[str, uuid.UUID]:
        skill_ids = await self._existing_skill_ids([s.slug for s in manifest.skills])
        skills = SkillService(self.session, role=self.role)
        for skill in manifest.skills:
            if skill.slug in skill_ids:
                continue
            content = base64.b64encode(read_skill_markdown(skill).encode()).decode()
            created = await skills.upload_skill(
                SkillUpload(
                    name=skill.slug,
                    files=[
                        SkillUploadFile(
                            path="SKILL.md",
                            content_base64=content,
                            content_type="text/markdown",
                        )
                    ],
                )
            )
            await skills.publish_skill(created.id)
            skill_ids[skill.slug] = created.id
        return skill_ids

    async def _install_agents(
        self,
        manifest: BundleManifest,
        skill_ids: dict[str, uuid.UUID],
        *,
        selection: DefaultModelSelection,
    ) -> None:
        existing = await self._existing_preset_ids([a.slug for a in manifest.agents])
        presets = AgentPresetService(self.session, role=self.role)
        for agent in manifest.agents:
            if agent.slug in existing:
                continue
            categories = {slot.category for slot in agent.slots}
            bindings = [
                AgentPresetSkillBindingBase(skill_id=skill_ids[skill.slug])
                for skill in manifest.skills
                if skill.category in categories and skill.slug in skill_ids
            ]
            await presets.create_preset(
                AgentPresetCreate(
                    name=agent.name,
                    slug=agent.slug,
                    description=agent.description,
                    instructions=agent.instructions,
                    model_name=selection.model_name,
                    model_provider=selection.model_provider,
                    catalog_id=selection.catalog_id,
                    skills=bindings,
                )
            )

    async def _install_tables(self, manifest: BundleManifest) -> None:
        existing = await self._existing_table_ids([t.name for t in manifest.tables])
        tables = TablesService(self.session, role=self.role)
        for table in manifest.tables:
            if table.name in existing:
                continue
            await tables.create_table(
                TableCreate(
                    name=table.name,
                    columns=[
                        TableColumnCreate(name=column.name, type=column.type)
                        for column in table.columns
                    ],
                )
            )
