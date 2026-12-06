"""Compute the content pack's status and install it."""

from __future__ import annotations

import base64
import contextlib
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError

from tracecat import config
from tracecat.agent.access.service import AgentModelAccessService
from tracecat.agent.default_model import resolve_org_default_model
from tracecat.agent.preset.schemas import (
    AgentPresetCreate,
    AgentPresetSkillBindingBase,
)
from tracecat.agent.preset.service import AgentPresetService
from tracecat.agent.service import AgentManagementService
from tracecat.agent.skill.schemas import SkillUpload, SkillUploadFile
from tracecat.agent.skill.service import SkillService
from tracecat.authz.controls import has_scope
from tracecat.content_pack.evaluate import evaluate_content_pack
from tracecat.content_pack.facts import ContentPackFactsService
from tracecat.content_pack.manifest import load_manifest, read_skill_markdown
from tracecat.content_pack.schemas import (
    ContentPackRead,
    InstallStatusRead,
    ModelStatusRead,
)
from tracecat.content_pack.types import ContentPackManifest, ModelUnavailableReason
from tracecat.db.engine import get_async_engine
from tracecat.db.locks import derive_lock_key_from_parts, hold_pg_advisory_xact_lock
from tracecat.db.models import (
    AgentPreset,
    AgentPresetSkill,
    Skill,
    SkillVersion,
    Table,
)
from tracecat.db.soft_delete import with_deleted
from tracecat.exceptions import (
    TracecatAuthorizationError,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.registry.actions.service import RegistryActionsService
from tracecat.service import BaseWorkspaceService
from tracecat.tables.schemas import TableColumnCreate, TableCreate
from tracecat.tables.service import TablesService


class ContentPackDisabledError(TracecatAuthorizationError):
    """Installing the content pack is disabled on multi-tenant deployments."""


class ContentPackService(BaseWorkspaceService):
    """Compute and install the content pack for one workspace."""

    service_name = "content_pack"

    @property
    def manifest(self) -> ContentPackManifest:
        return load_manifest()

    # === Status ===

    async def get_status(self) -> ContentPackRead:
        """Compute every status in the content pack for this workspace."""
        facts = await ContentPackFactsService(
            self.session, role=self.role
        ).connection_facts()
        install = await self.install_status()
        agent_bound_skills = await self._existing_agent_skill_names(install.agent_ids)
        pack = evaluate_content_pack(
            self.manifest,
            facts,
            model=await self.model_status(),
            install=install,
            agent_bound_skills=agent_bound_skills,
        )
        counts = await self._action_counts([c.namespace for c in pack.connections])
        for connection in pack.connections:
            connection.action_count = counts.get(connection.namespace)
        return pack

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

    async def _existing_skill_rows(
        self, slugs: Sequence[str]
    ) -> dict[str, tuple[uuid.UUID, uuid.UUID | None]]:
        rows = (
            await self.session.execute(
                select(Skill.slug, Skill.id, Skill.current_version_id).where(
                    Skill.workspace_id == self.workspace_id,
                    Skill.slug.in_(slugs),
                    Skill.deleted_at.is_(None),
                )
            )
        ).tuples()
        return {
            slug: (skill_id, current_version_id)
            for slug, skill_id, current_version_id in rows
            if slug is not None
        }

    async def _existing_skill_ids(self, slugs: Sequence[str]) -> dict[str, uuid.UUID]:
        rows = await self._existing_skill_rows(slugs)
        return {
            slug: skill_id
            for slug, (skill_id, current_version_id) in rows.items()
            if current_version_id is not None
        }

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

    async def _existing_agent_skill_names(
        self, agent_ids: Mapping[str, uuid.UUID]
    ) -> dict[str, frozenset[str]]:
        if not agent_ids:
            return {}
        slug_by_id = {preset_id: slug for slug, preset_id in agent_ids.items()}
        rows = (
            await self.session.execute(
                select(AgentPresetSkill.preset_id, SkillVersion.name)
                .join(Skill, Skill.id == AgentPresetSkill.skill_id)
                .join(SkillVersion, SkillVersion.id == Skill.current_version_id)
                .where(
                    AgentPresetSkill.workspace_id == self.workspace_id,
                    AgentPresetSkill.preset_id.in_(list(slug_by_id)),
                    Skill.deleted_at.is_(None),
                )
            )
        ).tuples()
        bound: dict[str, set[str]] = {slug: set() for slug in agent_ids}
        for preset_id, skill_name in rows:
            if (agent_slug := slug_by_id.get(preset_id)) is not None:
                bound[agent_slug].add(skill_name)
        return {slug: frozenset(names) for slug, names in bound.items()}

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

    def _can_auto_install(self) -> bool:
        scopes = self.role.scopes
        if scopes is None:
            return False
        return (
            has_scope(scopes, "agent:create")
            and has_scope(scopes, "agent:update")
            and has_scope(scopes, "table:create")
        )

    @contextlib.asynccontextmanager
    async def _install_lock(self, *, wait: bool) -> AsyncIterator[bool]:
        """Serialize content-pack installs per workspace across concurrent requests."""
        if self.session is None:
            yield True
            return
        key = derive_lock_key_from_parts("content_pack_install", str(self.workspace_id))
        async with hold_pg_advisory_xact_lock(
            get_async_engine(), key, wait=wait
        ) as holder:
            yield holder is not None

    async def _has_installed_pack_resources(
        self, manifest: ContentPackManifest
    ) -> bool:
        """Return True if this workspace has ever completed or deleted pack resources.

        Uses ``with_deleted`` so soft-deleted tombstones are visible despite the
        global soft-delete ORM filter. Deliberately ignores live skills when no
        soft-deleted skill, agent, or table exists yet so a partial initial
        install that failed mid-skill-upload recovers on the next GET.
        """
        skill_slugs = [skill.slug for skill in manifest.skills]
        if skill_slugs:
            deleted_skill = (
                await self.session.execute(
                    with_deleted(
                        select(Skill.id)
                        .where(
                            Skill.workspace_id == self.workspace_id,
                            Skill.slug.in_(skill_slugs),
                            Skill.deleted_at.is_not(None),
                        )
                        .limit(1)
                    )
                )
            ).scalar_one_or_none()
            if deleted_skill is not None:
                return True
        agent_slugs = [agent.slug for agent in manifest.agents]
        if agent_slugs:
            any_agent = (
                await self.session.execute(
                    with_deleted(
                        select(AgentPreset.id)
                        .where(
                            AgentPreset.workspace_id == self.workspace_id,
                            AgentPreset.slug.in_(agent_slugs),
                        )
                        .limit(1)
                    )
                )
            ).scalar_one_or_none()
            if any_agent is not None:
                return True
        table_names = [table.name for table in manifest.tables]
        if table_names:
            any_table = (
                await self.session.execute(
                    select(Table.id)
                    .where(
                        Table.workspace_id == self.workspace_id,
                        Table.name.in_(table_names),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if any_table is not None:
                return True
        return False

    async def ensure_auto_installed(self) -> bool:
        """Auto-install the content pack once for an untouched OSS workspace.

        No-op when running in multi-tenant mode, when the caller cannot create
        and publish skills/agents and create tables, when another request is
        already installing, or when any builtin agent (live or soft-deleted),
        soft-deleted builtin skill, or builtin table exists in the workspace.
        """
        if config.TRACECAT__EE_MULTI_TENANT:
            return False
        if not self._can_auto_install():
            return False
        manifest = self.manifest
        if await self._has_installed_pack_resources(manifest):
            return False
        async with self._install_lock(wait=False) as acquired:
            if not acquired:
                return False
            if await self._has_installed_pack_resources(manifest):
                return False
            try:
                await self._install_all(manifest)
            except (
                TracecatValidationError,
                TracecatNotFoundError,
                TracecatConflictError,
            ) as exc:
                await self.session.rollback()
                self.logger.warning(
                    "Skipped automatic content pack install",
                    error=str(exc),
                )
                return False
        return True

    async def install(self) -> ContentPackRead:
        """Install the builtin workspace skills, agents and tables that don't exist yet.

        Only enabled on single-tenant (OSS) deployments. Builtin skills are
        created and published as ordinary workspace skills from the packaged
        content pack. Builtin agents install with ``inherit_default_model=True``
        and bind those workspace skills, so install succeeds even before an
        organization default model is chosen. Idempotent: skips existing
        resources and never publishes or binds pre-existing unpublished drafts.
        """
        if config.TRACECAT__EE_MULTI_TENANT:
            raise ContentPackDisabledError(
                "Built-in content pack installation is only available on "
                "single-tenant (OSS) deployments.",
                detail={"code": "content_pack_disabled"},
            )
        async with self._install_lock(wait=True):
            await self._install_all(self.manifest)
        return await self.get_status()

    async def _install_all(self, manifest: ContentPackManifest) -> None:
        skill_ids = await self._install_skills(manifest)
        await self._install_agents(manifest, skill_ids)
        await self._install_tables(manifest)

    async def _install_skills(
        self, manifest: ContentPackManifest
    ) -> dict[str, uuid.UUID]:
        existing_rows = await self._existing_skill_rows(
            [s.slug for s in manifest.skills]
        )
        skill_ids: dict[str, uuid.UUID] = {}
        skills = SkillService(self.session, role=self.role)
        for skill in manifest.skills:
            if existing := existing_rows.get(skill.slug):
                existing_id, current_version_id = existing
                # Never publish or bind a pre-existing unpublished draft:
                # another principal may have uploaded it without publish rights.
                if current_version_id is not None:
                    skill_ids[skill.slug] = existing_id
                continue
            content = base64.b64encode(read_skill_markdown(skill).encode()).decode()
            try:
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
            except (TracecatValidationError, TracecatConflictError):
                raced = await self._existing_skill_ids([skill.slug])
                if skill.slug in raced:
                    skill_ids[skill.slug] = raced[skill.slug]
                    continue
                raise
        return skill_ids

    async def _install_agents(
        self,
        manifest: ContentPackManifest,
        skill_ids: dict[str, uuid.UUID],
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
            try:
                await presets.create_preset(
                    AgentPresetCreate(
                        name=agent.name,
                        slug=agent.slug,
                        description=agent.description,
                        instructions=agent.instructions,
                        inherit_default_model=True,
                        skills=bindings,
                    )
                )
            except TracecatValidationError:
                if agent.slug in await self._existing_preset_ids([agent.slug]):
                    continue
                raise

    async def _install_tables(self, manifest: ContentPackManifest) -> None:
        existing = await self._existing_table_ids([t.name for t in manifest.tables])
        tables = TablesService(self.session, role=self.role)
        for table in manifest.tables:
            if table.name in existing:
                continue
            try:
                await tables.create_table(
                    TableCreate(
                        name=table.name,
                        columns=[
                            TableColumnCreate(name=column.name, type=column.type)
                            for column in table.columns
                        ],
                    )
                )
            except (TracecatConflictError, IntegrityError, ProgrammingError):
                await self.session.rollback()
                if table.name in await self._existing_table_ids([table.name]):
                    continue
                raise
