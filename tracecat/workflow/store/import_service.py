"""Workflow import service for atomic Git sync operations."""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence

from pydantic import ValidationError
from sqlalchemy import select

from tracecat.content_pack.types import BUILTIN_NAME_PREFIX
from tracecat.db.locks import lock_trigger_config
from tracecat.db.models import Action, Workflow, WorkflowTag, WorkflowTagLink
from tracecat.dsl.common import DSLInput, UpstreamEdgeDataValidator
from tracecat.dsl.enums import PlatformAction
from tracecat.dsl.schemas import ActionStatement
from tracecat.exceptions import (
    EntitlementRequired,
    RegistryError,
    RegistryLockActionNotFoundError,
    TracecatAuthorizationError,
    TracecatValidationError,
)
from tracecat.forms.enums import FormStatus
from tracecat.forms.service import FormsService
from tracecat.identifiers.workflow import WorkflowUUID
from tracecat.logger import logger
from tracecat.registry.lock.service import RegistryLockService
from tracecat.service import BaseWorkspaceService
from tracecat.sync import PullDiagnostic, PullResult
from tracecat.triggers.enums import TriggerStatus
from tracecat.validation.schemas import ValidationDetailListTA
from tracecat.webhooks.service import (
    add_webhook_trigger,
    authorize_webhook_reach,
    default_trigger_name,
    lock_webhook,
)
from tracecat.workflow.actions.schemas import validate_control_flows
from tracecat.workflow.case_triggers.schemas import (
    CaseTriggerConfig,
    is_case_trigger_configured,
)
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.events.schemas import WorkflowPublishedEvent
from tracecat.workflow.management.definitions import WorkflowDefinitionsService
from tracecat.workflow.management.folders.service import WorkflowFolderService
from tracecat.workflow.management.layout import (
    WorkflowActionLayoutInput,
    auto_generate_layout,
    graph_requires_relayout,
)
from tracecat.workflow.management.management import (
    WorkflowsManagementService,
    assert_workflow_alias_allowed,
    is_reserved_workflow_alias,
)
from tracecat.workflow.schedules.schemas import ScheduleCreate
from tracecat.workflow.schedules.service import WorkflowSchedulesService
from tracecat.workflow.store.schemas import (
    RemoteCaseTrigger,
    RemoteForm,
    RemoteWebhook,
    RemoteWorkflowDefinition,
    RemoteWorkflowSchedule,
    RemoteWorkflowTag,
)


class WorkflowImportError(Exception):
    """A single workflow failed to import.

    Carries which workflow failed so a caller that rolls back the whole batch
    can name it. The message is the underlying error's.
    """

    def __init__(
        self,
        cause: Exception,
        *,
        workflow_id: WorkflowUUID,
        workflow_title: str,
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.workflow_id = workflow_id
        self.workflow_title = workflow_title


class WorkflowImportService(BaseWorkspaceService):
    """Service for importing workflows from remote definitions with atomic guarantees."""

    service_name = "workflow_import"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.wf_mgmt = WorkflowsManagementService(session=self.session, role=self.role)
        self.folder_service = WorkflowFolderService(
            session=self.session, role=self.role
        )

    async def import_workflows_atomic(
        self,
        remote_workflows: list[RemoteWorkflowDefinition],
        commit_sha: str,
        sync_schedules: bool = False,
    ) -> PullResult:
        """Import workflows atomically - either all succeed or all fail.

        Existing workflows will be overwritten with new definitions.

        Args:
            remote_workflows: List of remote workflow definitions to import
            commit_sha: The commit SHA these workflows came from
            sync_schedules: Whether to apply remote schedules. Defaults off to
                preserve destination schedule configuration.

        Returns:
            PullResult with success status and diagnostics
        """
        if not remote_workflows:
            return PullResult(
                success=True,
                commit_sha=commit_sha,
                workflows_found=0,
                workflows_imported=0,
                diagnostics=[],
                message="No workflows found to import",
            )

        # Phase 1: Validation - check everything before touching database
        diagnostics = await self.validate_workflows(remote_workflows)

        if diagnostics:
            return PullResult(
                success=False,
                commit_sha=commit_sha,
                workflows_found=len(remote_workflows),
                workflows_imported=0,
                diagnostics=diagnostics,
                message=f"Import failed: {len(diagnostics)} validation errors found",
            )

        # Phase 2: Atomic import - all operations in single transaction
        try:
            async with self.session.begin_nested():
                await self.import_workflows(
                    remote_workflows,
                    sync_schedules=sync_schedules,
                )
                # XXX: We need to commit here to ensure that the transaction is committed
                await self.session.commit()

            return PullResult(
                success=True,
                commit_sha=commit_sha,
                workflows_found=len(remote_workflows),
                workflows_imported=len(remote_workflows),
                diagnostics=[],
                message=f"Successfully imported {len(remote_workflows)} workflows",
            )

        except Exception:
            logger.exception("Failed to import workflows")
            return PullResult(
                success=False,
                commit_sha=commit_sha,
                workflows_found=len(remote_workflows),
                workflows_imported=0,
                diagnostics=[
                    PullDiagnostic(
                        workflow_path="",
                        workflow_title=None,
                        error_type="transaction",
                        message="Import transaction failed",
                        details={},
                    )
                ],
                message="Import transaction failed",
            )

    async def validate_workflows(
        self,
        remote_workflows: list[RemoteWorkflowDefinition],
        *,
        normalize_existing: bool = True,
    ) -> list[PullDiagnostic]:
        """Validate all workflows before import. Returns list of diagnostics."""
        diagnostics: list[PullDiagnostic] = []

        for remote_workflow in remote_workflows:
            workflow_diagnostics = await self._validate_single_workflow(
                remote_workflow,
                normalize_existing=normalize_existing,
            )
            diagnostics.extend(workflow_diagnostics)

        diagnostics.extend(await self._validate_registry_actions(remote_workflows))

        # Cross-workflow integrity: validate alias references in child workflow actions
        cross_diagnostics = await self._validate_cross_workflow_integrity(
            remote_workflows
        )
        diagnostics.extend(cross_diagnostics)

        return diagnostics

    async def import_workflows(
        self,
        remote_workflows: list[RemoteWorkflowDefinition],
        *,
        sync_schedules: bool,
    ) -> None:
        """Import workflows without committing the active transaction."""
        for remote_workflow in remote_workflows:
            if not is_reserved_workflow_alias(remote_workflow.alias):
                continue
            existing_alias = await self.session.scalar(
                select(Workflow.alias).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id == WorkflowUUID.new(remote_workflow.id),
                )
            )
            assert_workflow_alias_allowed(
                remote_workflow.alias, current_alias=existing_alias
            )
        if sync_schedules:
            # Before any workflow row lock. Replacing schedules locks their
            # trigger rows across several workflows in file order; binding
            # writes take this lock first too, so the two serialize instead of
            # locking a schedule's trigger and a bound workflow in opposite
            # orders.
            await lock_trigger_config(self.session, self.workspace_id)
        await self._release_changing_workflow_aliases(remote_workflows)
        for remote_workflow in remote_workflows:
            try:
                await self._import_single_workflow(
                    remote_workflow,
                    sync_schedules=sync_schedules,
                )
            except Exception as e:
                raise WorkflowImportError(
                    e,
                    workflow_id=WorkflowUUID.new(remote_workflow.id),
                    workflow_title=remote_workflow.definition.title,
                ) from e

    async def _validate_single_workflow(
        self,
        remote_workflow: RemoteWorkflowDefinition,
        *,
        normalize_existing: bool = True,
    ) -> list[PullDiagnostic]:
        """Validate a single workflow. Returns list of diagnostics."""
        diagnostics: list[PullDiagnostic] = []
        workflow_path = f"workflows/{remote_workflow.id}/definition.yml"

        try:
            # Validate DSL structure
            dsl_input = remote_workflow.definition
            if not isinstance(dsl_input, DSLInput):
                diagnostics.append(
                    PullDiagnostic(
                        workflow_path=workflow_path,
                        workflow_title=remote_workflow.definition.title,
                        error_type="validation",
                        message="Invalid DSL structure",
                        details={"error": "DSL validation failed"},
                    )
                )
                return diagnostics

            validate_control_flows(dsl_input.actions)

            # Check for conflicts
            wf_id = WorkflowUUID.new(remote_workflow.id)
            existing = await self.wf_mgmt.get_workflow(
                wf_id, normalize=normalize_existing
            )
            if is_reserved_workflow_alias(
                remote_workflow.alias,
                current_alias=existing.alias if existing is not None else None,
            ):
                diagnostics.append(
                    PullDiagnostic(
                        workflow_path=workflow_path,
                        workflow_title=remote_workflow.definition.title,
                        error_type="validation",
                        message=(
                            f"Workflow alias '{remote_workflow.alias}' uses the "
                            f"reserved '{BUILTIN_NAME_PREFIX}' prefix for "
                            "built-in resources"
                        ),
                        details={
                            "code": "reserved_builtin_prefix",
                            "prefix": BUILTIN_NAME_PREFIX,
                        },
                    )
                )

        except (ValidationError, TracecatValidationError) as e:
            validation_errors = (
                e.errors()
                if isinstance(e, ValidationError)
                else ValidationDetailListTA.dump_python(e.detail or [], mode="json")
            )
            diagnostics.append(
                PullDiagnostic(
                    workflow_path=workflow_path,
                    workflow_title=getattr(remote_workflow.definition, "title", None),
                    error_type="validation",
                    message=f"Validation error: {str(e)}",
                    details={"validation_errors": validation_errors},
                )
            )

        return diagnostics

    async def _validate_registry_actions(
        self, remote_workflows: list[RemoteWorkflowDefinition]
    ) -> list[PullDiagnostic]:
        """Check that every action in the batch resolves against the current registries.

        Imported definitions carry no registry lock, so creating a workflow and
        running one both resolve a lock with ``resolve_lock_with_bindings``.
        Resolving it here, once over the whole batch, fails the pull before any
        write. A missing action is reported on each workflow that uses it.
        """
        action_names = {
            action.action
            for remote_workflow in remote_workflows
            for action in remote_workflow.definition.actions
        }
        if not action_names:
            return []
        try:
            await RegistryLockService(
                self.session, self.role
            ).resolve_lock_with_bindings(action_names)
        except RegistryLockActionNotFoundError as e:
            diagnostics = [
                PullDiagnostic(
                    workflow_path=f"workflows/{remote_workflow.id}/definition.yml",
                    workflow_title=remote_workflow.definition.title,
                    error_type="dependency",
                    message=(
                        f"Workflow {remote_workflow.definition.title!r} uses action "
                        f"{e.action_name!r}, which is in no registry"
                    ),
                    details={"action_name": e.action_name, "registries": e.origins},
                )
                for remote_workflow in remote_workflows
                if any(
                    action.action == e.action_name
                    for action in remote_workflow.definition.actions
                )
            ]
            # A template step is in no workflow's own actions; report it once.
            return diagnostics or [_registry_diagnostic(str(e))]
        except (RegistryError, EntitlementRequired) as e:
            return [_registry_diagnostic(str(e))]
        except Exception:
            logger.exception("Workflow registry validation failed")
            return [
                PullDiagnostic(
                    workflow_path="",
                    workflow_title=None,
                    error_type="validation",
                    message="Unexpected registry validation error",
                    details={},
                )
            ]
        return []

    async def _validate_cross_workflow_integrity(
        self, remote_workflows: list[RemoteWorkflowDefinition]
    ) -> list[PullDiagnostic]:
        """Validate that alias-based child workflow calls reference valid workflows.

        Rules
        -----
        - For actions with `action == "core.workflow.execute"`, if `workflow_alias` is
          provided in `args`, it must resolve to an existing workflow in the current
          workspace OR match the alias of a workflow included in this import batch.
        - If the action uses `workflow_id`, skip alias validation.
        """
        diagnostics: list[PullDiagnostic] = []

        # Gather aliases from remote workflows
        remote_aliases: set[str] = {wf.alias for wf in remote_workflows if wf.alias}

        # Cache for database alias resolutions
        resolved_db_aliases: dict[str, bool] = {}

        async def _is_alias_valid(alias: str) -> bool:
            """Check if alias is valid (exists in remote set or database)."""
            if alias in remote_aliases:
                return True
            if alias in resolved_db_aliases:
                return resolved_db_aliases[alias]

            workflow_id = await self.wf_mgmt.resolve_workflow_alias(alias)
            is_valid = workflow_id is not None
            resolved_db_aliases[alias] = is_valid
            return is_valid

        # Validate each workflow's child workflow references
        for remote_workflow in remote_workflows:
            workflow_path = f"workflows/{remote_workflow.id}/definition.yml"

            for action in remote_workflow.definition.actions:
                try:
                    if action.action != PlatformAction.CHILD_WORKFLOW_EXECUTE:
                        continue

                    # Only validate alias-based references
                    alias = (
                        action.args.get("workflow_alias")
                        if isinstance(action.args, dict)
                        else None
                    )
                    if alias is None or alias == "":
                        continue
                    if not isinstance(alias, str):
                        diagnostics.append(
                            PullDiagnostic(
                                workflow_path=workflow_path,
                                workflow_title=remote_workflow.definition.title,
                                error_type="validation",
                                message="Child workflow alias must be a string",
                                details={"action_ref": action.ref},
                            )
                        )
                        continue

                    if await _is_alias_valid(alias):
                        continue

                    diagnostics.append(
                        PullDiagnostic(
                            workflow_path=workflow_path,
                            workflow_title=remote_workflow.definition.title,
                            error_type="validation",
                            message=(
                                f"Unknown workflow alias {alias!r} referenced by action"
                                f" {action.ref!r} (core.workflow.execute)."
                                " Alias must reference a workflow in this workspace or the import set."
                            ),
                            details={
                                "action": action.action,
                                "action_ref": action.ref,
                                "workflow_alias": alias,
                            },
                        )
                    )
                except ValidationError:
                    diagnostics.append(
                        PullDiagnostic(
                            workflow_path=workflow_path,
                            workflow_title=remote_workflow.definition.title,
                            error_type="validation",
                            message="Error validating child workflow alias reference",
                            details={},
                        )
                    )

        self.logger.debug(f"Cross-workflow integrity diagnostics: {diagnostics}")
        return diagnostics

    async def _import_single_workflow(
        self,
        remote_workflow: RemoteWorkflowDefinition,
        *,
        sync_schedules: bool = False,
    ) -> None:
        """Import a single workflow. Must be called within a transaction.

        Existing workflows will be overwritten with new definitions.
        """
        # `ai.agent` model selections carry a per-environment ``catalog_id``.
        # Best-effort re-map it to the equivalent local model so synced
        # workflows resolve credentials in this environment. Running it here
        # (the single create/update chokepoint) means existing git-synced
        # workflows self-heal on the next pull.
        remote_workflow.definition = await self.wf_mgmt.correlate_agent_catalog_ids(
            remote_workflow.definition
        )

        wf_id = WorkflowUUID.new(remote_workflow.id)
        # Locked reads normalize legacy resources without committing, so the
        # caller can atomically persist the import and its durable receipt.
        if existing_workflow := await self.wf_mgmt.get_workflow(wf_id, for_update=True):
            await self._update_existing_workflow(
                existing_workflow,
                remote_workflow,
                sync_schedules=sync_schedules,
            )
        else:
            await self._create_new_workflow(
                remote_workflow,
                sync_schedules=sync_schedules,
            )

    async def _release_changing_workflow_aliases(
        self,
        remote_workflows: list[RemoteWorkflowDefinition],
    ) -> None:
        """Park existing workflows whose aliases change in this import batch."""
        target_aliases_by_id: dict[uuid.UUID, str | None] = {
            uuid.UUID(int=WorkflowUUID.new(remote.id).int): remote.alias
            for remote in remote_workflows
        }
        duplicate_aliases = sorted(
            _duplicates(
                alias for alias in target_aliases_by_id.values() if alias is not None
            )
        )
        if duplicate_aliases:
            raise ValueError(
                "Workflow import specs must have unique aliases: "
                + ", ".join(repr(alias) for alias in duplicate_aliases)
            )

        workflow_ids = set(target_aliases_by_id)
        workflows = list(
            (
                await self.session.scalars(
                    select(Workflow).where(
                        Workflow.workspace_id == self.workspace_id,
                        Workflow.id.in_(workflow_ids),
                    )
                )
            ).all()
        )
        workflows_by_id = {workflow.id: workflow for workflow in workflows}

        for workflow in workflows:
            target_alias = target_aliases_by_id[workflow.id]
            if target_alias is None or target_alias == workflow.alias:
                continue
            conflict_id = await self.session.scalar(
                select(Workflow.id).where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.alias == target_alias,
                    Workflow.id != workflow.id,
                )
            )
            if conflict_id is None:
                continue
            if (
                conflict_id not in workflow_ids
                or target_aliases_by_id[conflict_id] == target_alias
            ):
                raise ValueError(
                    f"Workflow alias {target_alias!r} is already used by another "
                    "workflow."
                )

        reserved_aliases = {
            alias
            for alias in (
                await self.session.scalars(
                    select(Workflow.alias).where(
                        Workflow.workspace_id == self.workspace_id,
                        Workflow.alias.is_not(None),
                    )
                )
            ).all()
            if alias is not None
        } | {alias for alias in target_aliases_by_id.values() if alias is not None}
        changed = False
        for workflow_id, workflow in workflows_by_id.items():
            target_alias = target_aliases_by_id[workflow_id]
            if workflow.alias == target_alias:
                continue
            workflow.alias = _unique_temporary_workflow_alias(
                workflow,
                reserved_aliases,
            )
            self.session.add(workflow)
            changed = True
        if changed:
            await self.session.flush()

    async def _update_existing_workflow(
        self,
        existing_workflow: Workflow,
        remote_workflow: RemoteWorkflowDefinition,
        *,
        sync_schedules: bool,
    ) -> None:
        """Update existing workflow with new definition and related entities.

        Records the update, including the schedule and case trigger writes, and
        the publish.
        """
        dsl = remote_workflow.definition
        defn_service = WorkflowDefinitionsService(session=self.session, role=self.role)
        wf_id = WorkflowUUID.new(existing_workflow.id)
        async with self.wf_mgmt.events.recording_update(wf_id):
            # 1. Add new WorkflowDefinition (versioned)
            defn = await defn_service.create_workflow_definition(
                wf_id, dsl, alias=remote_workflow.alias, commit=False
            )

            # 2. Update workflow metadata
            existing_workflow.version = defn.version
            existing_workflow.alias = remote_workflow.alias
            for field, value in self.wf_mgmt._workflow_fields_from_dsl(dsl).items():
                setattr(existing_workflow, field, value)

            # 3. Resolve layout before replacing actions: preserve saved
            # positions when the graph shape is unchanged, or auto-layout when
            # the graph changed or existing actions are all piled at (0, 0).
            trigger_position, action_positions = _resolve_update_layout_positions(
                existing_workflow.actions or [], dsl.actions
            )
            if trigger_position is not None:
                existing_workflow.trigger_position_x = trigger_position[0]
                existing_workflow.trigger_position_y = trigger_position[1]

            # 4. Delete existing actions and recreate from DSL
            # (Actions are tightly coupled to the DSL definition)
            if existing_workflow.actions:
                for action in existing_workflow.actions:
                    await self.session.delete(action)
                await self.session.flush()

            # 5. Recreate actions from DSL
            actions = await self.wf_mgmt.create_actions_from_dsl(
                dsl, existing_workflow.id, action_positions=action_positions
            )
            existing_workflow.actions = actions

            # 5. Update folder if specified
            if remote_workflow.folder_path:
                folder_id = await self._ensure_folder_exists(
                    remote_workflow.folder_path
                )
                existing_workflow.folder_id = folder_id
            elif remote_workflow.folder_path is None:
                # If folder_path is explicitly None, remove from folder
                existing_workflow.folder_id = None

            # 6. Update related entities
            if sync_schedules:
                await self._update_schedules(
                    existing_workflow, remote_workflow.schedules
                )
            await self._update_webhook(existing_workflow, remote_workflow.webhook)
            await self._update_case_trigger(
                existing_workflow, remote_workflow.case_trigger
            )
            await self._update_form(existing_workflow, remote_workflow.form)
            await self._update_tags(existing_workflow, remote_workflow.tags)
        await self.wf_mgmt.events.add_event(
            wf_id, WorkflowPublishedEvent(version=defn.version)
        )

    async def _create_new_workflow(
        self,
        remote_defn: RemoteWorkflowDefinition,
        *,
        sync_schedules: bool,
    ) -> None:
        """Create a new workflow entity with all related entities."""
        wf_id = WorkflowUUID.new(remote_defn.id)
        dsl = remote_defn.definition

        # Ensure folder exists if folder_path is specified
        folder_id = None
        if remote_defn.folder_path:
            folder_id = await self._ensure_folder_exists(remote_defn.folder_path)

        # Create workflow manually to avoid transaction conflicts
        # Similar to _create_db_workflow_from_dsl but without committing
        trigger_position, action_positions = _generated_layout_positions(dsl.actions)
        workflow = await self.wf_mgmt.create_db_workflow_from_dsl(
            dsl,
            workflow_id=wf_id,
            commit=False,
            workflow_alias=remote_defn.alias,
            trigger_position=trigger_position,
            action_positions=action_positions,
        )

        # Set folder if specified
        if folder_id:
            workflow.folder_id = folder_id

        await self.session.flush()

        # Create WorkflowDefinition (versioned)
        defn_service = WorkflowDefinitionsService(session=self.session, role=self.role)
        defn = await defn_service.create_workflow_definition(
            wf_id, dsl, alias=remote_defn.alias, commit=False
        )

        # Update workflow version to match definition
        workflow.version = defn.version
        await self.wf_mgmt.events.add_event(
            wf_id, WorkflowPublishedEvent(version=defn.version)
        )

        # Setting up a new workflow is part of creating it, not an update.
        async with self.wf_mgmt.events.recording_update(wf_id, frozenset()):
            if sync_schedules:
                await self._create_schedules(workflow, remote_defn.schedules)
            await self._update_webhook(workflow, remote_defn.webhook)
            await self._update_case_trigger(workflow, remote_defn.case_trigger)
            await self._update_form(workflow, remote_defn.form)
            await self._create_tags(workflow, remote_defn.tags)

    async def _update_schedules(
        self, workflow: Workflow, remote_schedules: list[RemoteWorkflowSchedule] | None
    ) -> None:
        """Update workflow schedules - replace existing with new ones using WorkflowSchedulesService."""
        schedule_service = WorkflowSchedulesService(
            session=self.session, role=self.role
        )

        # Delete existing schedules (both DB and Temporal), except a schedule
        # with other targets whose settings the file leaves unchanged.
        wf_id = WorkflowUUID.new(workflow.id)
        existing_schedules = await schedule_service.list_schedules(wf_id)
        stale, new = await schedule_service.unkept_schedules(
            existing_schedules,
            [
                _schedule_create(workflow, schedule_data)
                for schedule_data in remote_schedules or []
            ],
            # The file carries no inputs; a kept schedule keeps its own.
            compare_inputs=False,
        )

        for schedule in stale:
            await schedule_service.delete_schedule(schedule.id, commit=False)
        await self.session.flush()

        # Create new schedules
        for schedule_create in new:
            await schedule_service.create_schedule(schedule_create, commit=False)
        await self.session.flush()

    async def _create_schedules(
        self,
        workflow: Workflow,
        remote_schedules: list[RemoteWorkflowSchedule] | None = None,
    ) -> None:
        """Create new schedules for workflow using WorkflowSchedulesService."""
        if not remote_schedules:
            return

        schedule_service = WorkflowSchedulesService(
            session=self.session, role=self.role
        )

        for schedule_data in remote_schedules:
            # Create schedule using service (handles both DB and Temporal)
            await schedule_service.create_schedule(
                _schedule_create(workflow, schedule_data), commit=False
            )
        await self.session.flush()

    async def _update_webhook(
        self, workflow: Workflow, remote_webhook: RemoteWebhook | None
    ) -> None:
        """Update webhook entity from remote webhook data.

        A webhook the file turns on gets its trigger row if it has none, as
        when it is turned on in the app.
        """
        if not remote_webhook:
            return
        webhook = workflow.webhook
        self.logger.info(f"Updating webhook {webhook.id} from remote {remote_webhook}")
        if remote_webhook.status == TriggerStatus.ONLINE:
            # Lock the webhook, as the webhook service does, so a concurrent
            # turn-on cannot add a second trigger row.
            # Done before the writes below: the webhook is read fresh.
            await lock_webhook(self.session, webhook.workspace_id, workflow.id)
            # A sync that turns the webhook on or changes its request rules
            # lets requests reach its other targets, as on the workflow page.
            goes_online = webhook.status != TriggerStatus.ONLINE
            changes_rules = sorted(webhook.methods or []) != sorted(
                remote_webhook.methods
            ) or bool(webhook.include_headers) != bool(remote_webhook.include_headers)
            if goes_online or changes_rules:
                await authorize_webhook_reach(
                    self.session, self.role, webhook, lock=False
                )

        # The webhook ID doesn't matter
        webhook.methods = remote_webhook.methods
        webhook.status = remote_webhook.status
        webhook.include_headers = remote_webhook.include_headers
        if webhook.status == TriggerStatus.ONLINE and webhook.trigger_id is None:
            await add_webhook_trigger(
                self.session, webhook, name=default_trigger_name(workflow.title)
            )

    async def _update_case_trigger(
        self, workflow: Workflow, remote_case_trigger: RemoteCaseTrigger | None
    ) -> None:
        if remote_case_trigger is None:
            await self._clear_case_trigger(workflow)
            return
        if not is_case_trigger_configured(
            status=remote_case_trigger.status,
            event_types=remote_case_trigger.event_types,
            tag_filters=remote_case_trigger.tag_filters,
        ):
            await self._clear_case_trigger(workflow)
            return
        service = CaseTriggersService(session=self.session, role=self.role)
        config = CaseTriggerConfig.model_validate(remote_case_trigger.model_dump())
        await service.sync_case_trigger(
            WorkflowUUID.new(workflow.id),
            config,
            create_missing_tags=True,
            commit=False,
        )

    async def _clear_case_trigger(self, workflow: Workflow) -> None:
        await self.session.refresh(workflow, ["case_trigger"])
        case_trigger = workflow.case_trigger
        if case_trigger is None:
            case_trigger = await CaseTriggersService(
                session=self.session, role=self.role
            )._ensure_case_trigger_exists(WorkflowUUID.new(workflow.id), commit=False)
            workflow.case_trigger = case_trigger

        case_trigger.status = "offline"
        case_trigger.event_types = []
        case_trigger.tag_filters = []
        self.session.add(case_trigger)
        await self.session.flush()

    async def _update_form(
        self, workflow: Workflow, remote_form: RemoteForm | None
    ) -> None:
        """Apply the ``form:`` block of a workflow file.

        A file with no block takes the form offline and clears its config, as
        for a case trigger; the row and its submissions are kept. The block is
        stored as written, even if it no longer matches the inputs (a push
        never checks it) or the organization lacks the forms entitlement.
        """
        status = remote_form.status if remote_form else FormStatus.OFFLINE
        await FormsService(session=self.session, role=self.role).sync_form(
            workflow.id, remote_form, status
        )

    async def _update_tags(
        self, workflow: Workflow, remote_tags: list[RemoteWorkflowTag] | None = None
    ) -> None:
        """Update workflow tags - replace existing with new ones."""
        # Delete existing workflow-tag associations
        await self.session.refresh(workflow, ["tags"])
        for workflow_tag in workflow.tags:
            await self.session.delete(workflow_tag)
        await self.session.flush()

        # Create new tag associations
        await self._create_tags(workflow, remote_tags)
        await self.session.flush()

    async def _create_tags(
        self, workflow: Workflow, remote_tags: list[RemoteWorkflowTag] | None = None
    ) -> None:
        """Create new tags and associations for workflow."""
        if not remote_tags or not self.workspace_id:
            return

        for tag_data in remote_tags:
            tag_name = tag_data.name

            # Find or create tag in workspace
            tag = await self._find_or_create_tag(tag_name)

            # Create workflow-tag association
            workflow_tag = WorkflowTagLink(workflow_id=workflow.id, tag_id=tag.id)
            self.session.add(workflow_tag)

    async def _find_or_create_tag(self, tag_name: str) -> WorkflowTag:
        """Find existing tag or create new one in workspace."""
        if not self.workspace_id:
            raise TracecatAuthorizationError("Workspace ID is required")

        stmt = select(WorkflowTag).where(
            WorkflowTag.workspace_id == self.workspace_id,
            WorkflowTag.name == tag_name,
        )
        result = await self.session.execute(stmt)
        tag = result.scalars().first()

        if not tag:
            tag = WorkflowTag(
                id=uuid.uuid4(),
                name=tag_name,
                ref=tag_name.lower().replace(" ", "-"),
                color=self._generate_tag_color(),
                workspace_id=self.workspace_id,
            )
            self.session.add(tag)

        return tag

    def _generate_tag_color(self) -> str:
        """Generate a default color for new tags."""
        return "#6B7280"  # Default gray color

    async def _ensure_folder_exists(self, folder_path: str) -> uuid.UUID:
        """Ensure folder path exists, creating any missing folders.

        Args:
            folder_path: Materialized path format, e.g. '/security/detections/'

        Returns:
            UUID of the folder at the specified path
        """
        if not folder_path or folder_path == "/":
            raise ValueError("Invalid folder path")

        # Remove leading/trailing slashes and split into segments
        path_segments = [
            segment for segment in folder_path.strip("/").split("/") if segment
        ]
        current_path = "/"

        for segment in path_segments:
            parent_path = current_path
            current_path = f"{current_path}{segment}/"

            # Check if folder exists at current path
            existing_folder = await self.folder_service.get_folder_by_path(current_path)

            if not existing_folder:
                # Create the folder
                existing_folder = await self.folder_service.create_folder(
                    name=segment, parent_path=parent_path, commit=False
                )

        # Return the final folder's ID
        final_folder = await self.folder_service.get_folder_by_path(current_path)
        if not final_folder:
            raise ValueError(f"Failed to create or find folder at path: {folder_path}")

        return final_folder.id


def _registry_diagnostic(message: str) -> PullDiagnostic:
    """A registry problem that affects the whole batch rather than one workflow."""
    return PullDiagnostic(
        workflow_path="",
        workflow_title=None,
        error_type="dependency",
        message=message,
        details={"exception": message},
    )


def _duplicates(values: Iterable[str]) -> set[str]:
    """Return duplicate string values from an iterable."""
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return duplicates


def _unique_temporary_workflow_alias(
    workflow: Workflow,
    reserved_aliases: set[str],
) -> str:
    """Return a temporary workflow alias that does not collide."""
    base = f"tracecat-sync-tmp-{workflow.id.hex}"
    candidate = base
    suffix = 1
    while candidate in reserved_aliases:
        suffix += 1
        candidate = f"{base}-{suffix}"
    reserved_aliases.add(candidate)
    return candidate


def _schedule_create(
    workflow: Workflow, schedule_data: RemoteWorkflowSchedule
) -> ScheduleCreate:
    """The schedule a synced workflow file asks for."""
    return ScheduleCreate(
        workflow_id=WorkflowUUID.new(workflow.id),
        cron=schedule_data.cron,
        every=schedule_data.every,
        offset=schedule_data.offset,
        start_at=schedule_data.start_at,
        end_at=schedule_data.end_at,
        timeout=schedule_data.timeout or 0,
        status=schedule_data.status,
    )


def _layout_inputs_from_statements(
    actions: Sequence[ActionStatement],
) -> list[WorkflowActionLayoutInput]:
    return [
        WorkflowActionLayoutInput(
            ref=action.ref,
            depends_on=[dep.removesuffix(".success") for dep in action.depends_on],
        )
        for action in actions
    ]


def _layout_inputs_from_db_actions(
    actions: Sequence[Action],
) -> list[WorkflowActionLayoutInput]:
    id_to_ref = {str(action.id): action.ref for action in actions}
    inputs: list[WorkflowActionLayoutInput] = []
    for action in actions:
        depends_on: list[str] = []
        for edge_data in action.upstream_edges or []:
            edge = UpstreamEdgeDataValidator.validate_python(edge_data)
            if (edge.get("source_type") or "udf") != "udf":
                continue
            source_ref = id_to_ref.get(edge["source_id"])
            if source_ref is None:
                continue
            if edge.get("source_handle") == "error":
                depends_on.append(f"{source_ref}.error")
            else:
                depends_on.append(source_ref)
        inputs.append(WorkflowActionLayoutInput(ref=action.ref, depends_on=depends_on))
    return inputs


def _generated_layout_positions(
    actions: Sequence[ActionStatement],
) -> tuple[tuple[float, float], dict[str, tuple[float, float]]]:
    layout = auto_generate_layout(_layout_inputs_from_statements(actions))
    trigger_position = (layout["trigger"]["x"], layout["trigger"]["y"])
    action_positions = {
        item["ref"]: (item["x"], item["y"]) for item in layout["actions"]
    }
    return trigger_position, action_positions


def _resolve_update_layout_positions(
    existing_actions: Sequence[Action],
    updated_actions: Sequence[ActionStatement],
) -> tuple[tuple[float, float] | None, dict[str, tuple[float, float]]]:
    """Keep saved positions when the graph shape is unchanged, else auto-layout.

    Returns ``(trigger_position, action_positions)``. ``trigger_position`` is
    ``None`` when existing positions are preserved so the workflow's saved
    trigger coordinates stay untouched.
    """
    if not updated_actions:
        return None, {}

    all_unpositioned = bool(existing_actions) and all(
        action.position_x == 0.0 and action.position_y == 0.0
        for action in existing_actions
    )
    if all_unpositioned or graph_requires_relayout(
        _layout_inputs_from_db_actions(existing_actions),
        _layout_inputs_from_statements(updated_actions),
    ):
        return _generated_layout_positions(updated_actions)

    return None, {
        action.ref: (action.position_x, action.position_y)
        for action in existing_actions
    }
