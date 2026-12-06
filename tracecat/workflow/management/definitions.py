from __future__ import annotations

from pydantic import ValidationError
from sqlalchemy import case, select
from sqlalchemy.orm import joinedload, selectinload
from temporalio import activity

from tracecat.authz.controls import require_scope
from tracecat.db.models import Workflow, WorkflowDefinition
from tracecat.dsl.common import DSLInput, expects_key_order
from tracecat.exceptions import (
    BuiltinRegistryHasNoSelectionError,
    EntitlementRequired,
    RegistryLockAmbiguousActionError,
    RegistryLockInvalidDataError,
    TracecatValidationError,
)
from tracecat.identifiers.workflow import WorkflowID
from tracecat.logger import logger
from tracecat.registry.lock.service import RegistryLockService
from tracecat.registry.lock.types import RegistryLock
from tracecat.runtime.errors import (
    RetryDisposition,
    RuntimeErrorClassification,
    RuntimeErrorKind,
)
from tracecat.service import BaseWorkspaceService
from tracecat.temporal.errors import (
    activity_error_boundary,
    raise_application_error_from_classification,
)
from tracecat.webhooks import service as webhook_service
from tracecat.workflow.management.schemas import (
    GetWorkflowDefinitionActivityInputs,
    ResolveRegistryLockActivityInputs,
    WorkflowDefinitionActivityResult,
)


class WorkflowDefinitionsService(BaseWorkspaceService):
    service_name = "workflow_definitions"

    async def get_definition_by_workflow_id(
        self,
        workflow_id: WorkflowID,
        *,
        version: int | None = None,
        load_relationships: bool = True,
        load_workflow: bool = False,
    ) -> WorkflowDefinition | None:
        """Get a workflow's current definition, or a specific version.

        Args:
            workflow_id: Workflow to look up.
            version: Definition version; defaults to the workflow's current one.
            load_relationships: Load the workflow with its actions and case trigger.
            load_workflow: Load only the workflow row, in the same query. Its own
                relationships raise on access.
        """
        statement = select(WorkflowDefinition).where(
            WorkflowDefinition.workspace_id == self.workspace_id,
            WorkflowDefinition.workflow_id == workflow_id,
        )
        if load_relationships:
            statement = statement.options(
                selectinload(WorkflowDefinition.workflow).options(
                    selectinload(Workflow.case_trigger),
                    selectinload(Workflow.actions),
                )
            )
        elif load_workflow:
            statement = statement.options(
                joinedload(WorkflowDefinition.workflow).raiseload("*")
            )
        if version is not None:
            statement = statement.where(WorkflowDefinition.version == version)
        else:
            current_version_sq = (
                select(Workflow.version)
                .where(
                    Workflow.workspace_id == self.workspace_id,
                    Workflow.id == workflow_id,
                )
                .scalar_subquery()
            )
            statement = statement.order_by(
                case((WorkflowDefinition.version == current_version_sq, 0), else_=1),
                WorkflowDefinition.version.desc(),
            ).limit(1)

        result = await self.session.execute(statement)
        return result.scalars().first()

    async def list_workflow_defitinions(
        self, workflow_id: WorkflowID | None = None
    ) -> list[WorkflowDefinition]:
        statement = select(WorkflowDefinition).where(
            WorkflowDefinition.workspace_id == self.workspace_id,
        )
        if workflow_id:
            statement = statement.where(WorkflowDefinition.workflow_id == workflow_id)
        result = await self.session.execute(statement)
        return list(result.scalars().all())

    async def _create_workflow_definition(
        self,
        workflow_id: WorkflowID,
        dsl: DSLInput,
        *,
        alias: str | None = None,
        registry_lock: RegistryLock | None = None,
        commit: bool = True,
        require_initial: bool = False,
    ) -> WorkflowDefinition:
        statement = (
            select(WorkflowDefinition)
            .where(
                WorkflowDefinition.workspace_id == self.workspace_id,
                WorkflowDefinition.workflow_id == workflow_id,
            )
            .order_by(WorkflowDefinition.version.desc())
        )
        result = await self.session.execute(statement)
        latest_defn = result.scalars().first()
        if require_initial and latest_defn is not None:
            raise TracecatValidationError("Initial workflow definition already exists")
        if latest_defn is None:
            await self._authorize_first_definition(workflow_id)

        version = latest_defn.version + 1 if latest_defn else 1
        content = dsl.model_dump(exclude_unset=True)
        # JSONB does not keep key order; DSLEntrypoint reapplies it on load.
        if expects_order := expects_key_order(dsl.entrypoint.expects):
            content["entrypoint"]["expects_order"] = expects_order
        defn = WorkflowDefinition(
            workspace_id=self.workspace_id,
            workflow_id=workflow_id,
            content=content,
            version=version,
            alias=alias,
            registry_lock=registry_lock.model_dump() if registry_lock else None,
        )
        self.session.add(defn)
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()
        await self.session.refresh(defn)
        return defn

    async def _authorize_first_definition(self, workflow_id: WorkflowID) -> None:
        """A workflow's first definition lets its webhook take requests.

        A webhook answers 404 until its own workflow has a definition, so the
        first one (a publish, a Git sync or import, a workflow made from a
        file) lets requests reach the webhook's other targets: the same check
        as turning the webhook on (``authorize_webhook_reach``). Every
        definition is created here, so no path skips it. No webhook row lock:
        this writes no webhook row, and taking it after the workflow could
        deadlock with a workflow delete, which removes the webhook first.
        """
        webhook = await webhook_service.get_webhook(
            self.session, self.workspace_id, workflow_id
        )
        if webhook is not None:
            await webhook_service.authorize_webhook_reach(
                self.session, self.role, webhook, lock=False, only_if_online=True
            )

    @require_scope("workflow:update")
    async def create_workflow_definition(
        self,
        workflow_id: WorkflowID,
        dsl: DSLInput,
        *,
        alias: str | None = None,
        registry_lock: RegistryLock | None = None,
        commit: bool = True,
    ) -> WorkflowDefinition:
        """Create a new workflow definition.

        Args:
            workflow_id: The ID of the workflow this definition belongs to.
            dsl: The DSL input for the workflow definition.
            registry_lock: Optional registry version lock to freeze with this definition.
                Maps repository origin to version string.
            commit: Whether to commit the transaction.

        Returns:
            The created WorkflowDefinition.
        """
        return await self._create_workflow_definition(
            workflow_id,
            dsl,
            alias=alias,
            registry_lock=registry_lock,
            commit=commit,
        )

    @require_scope("workflow:create")
    async def create_initial_workflow_definition(
        self,
        workflow_id: WorkflowID,
        dsl: DSLInput,
        *,
        alias: str | None = None,
        registry_lock: RegistryLock | None = None,
        commit: bool = True,
    ) -> WorkflowDefinition:
        """Create the first committed definition for a newly created workflow."""
        return await self._create_workflow_definition(
            workflow_id,
            dsl,
            alias=alias,
            registry_lock=registry_lock,
            commit=commit,
            require_initial=True,
        )


@activity.defn
async def get_workflow_definition_activity(
    input: GetWorkflowDefinitionActivityInputs,
) -> WorkflowDefinitionActivityResult:
    from tracecat import config
    from tracecat.content_pack.workflow_gate import lookup_content_pack_workflow_alias

    content_pack_alias: str | None = None
    with activity_error_boundary(_workflow_definition_lookup_error_classification):
        async with WorkflowDefinitionsService.with_session(role=input.role) as service:
            defn = await service.get_definition_by_workflow_id(
                input.workflow_id, version=input.version, load_relationships=False
            )
            if (
                defn is not None
                and not config.TRACECAT__EE_MULTI_TENANT
                and input.role.workspace_id is not None
            ):
                content_pack_alias = await lookup_content_pack_workflow_alias(
                    service.session,
                    input.role.workspace_id,
                    input.workflow_id,
                )
    if not defn:
        logger.error(
            "Workflow definition not found",
            workflow_id=input.workflow_id,
            version=input.version,
        )
        classification = RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.WORKFLOW_DEFINITION_NOT_FOUND,
            message="Tracecat could not load a published workflow definition",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
        )
        raise_application_error_from_classification(classification)
    with activity_error_boundary(_workflow_definition_invalid_data_classification):
        dsl = DSLInput.model_validate(defn.content)
        # Convert from DB dict type to RegistryLock (JSONB deserializes to dict)
        registry_lock = (
            RegistryLock.model_validate(defn.registry_lock)
            if defn.registry_lock is not None
            else None
        )
    return WorkflowDefinitionActivityResult(
        dsl=dsl,
        registry_lock=registry_lock,
        content_pack_alias=content_pack_alias,
    )


def _workflow_definition_lookup_error_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify a platform failure while loading a workflow definition."""
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_DEFINITION_LOOKUP_UNAVAILABLE,
        message="Tracecat could not query the published workflow definition",
        retry_disposition=RetryDisposition.RETRYABLE,
        cause=error,
    )


def _workflow_definition_invalid_data_classification(
    error: Exception,
) -> RuntimeErrorClassification:
    """Classify malformed data in a persisted workflow definition."""
    return RuntimeErrorClassification.platform(
        kind=RuntimeErrorKind.WORKFLOW_DEFINITION_INVALID_DATA,
        message="Tracecat could not load the published workflow definition",
        retry_disposition=RetryDisposition.NON_RETRYABLE,
        cause=error,
    )


@activity.defn
async def resolve_registry_lock_activity(
    input: ResolveRegistryLockActivityInputs,
) -> RegistryLock:
    """Resolve registry lock with action bindings for a set of actions.

    This activity is called at workflow start if no lock is provided,
    ensuring all trigger paths have a valid registry lock.
    """
    try:
        async with RegistryLockService.with_session(role=input.role) as service:
            lock = await service.resolve_lock_with_bindings(input.action_names)
    except BuiltinRegistryHasNoSelectionError as e:
        classification = RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE,
            message="Tracecat is still preparing the workflow registry",
            retry_disposition=RetryDisposition.RETRYABLE,
            cause=e,
        )
        raise_application_error_from_classification(classification, e.detail)
    except RegistryLockAmbiguousActionError as e:
        classification = RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.REGISTRY_LOCK_ACTION_AMBIGUOUS,
            message=str(e),
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=e,
        )
        raise_application_error_from_classification(classification, e.detail)
    except (RegistryLockInvalidDataError, ValidationError) as e:
        classification = RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.WORKFLOW_BOOTSTRAP_INVALID_DATA,
            message="Tracecat could not resolve the workflow registry",
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=e,
        )
        raise_application_error_from_classification(classification)
    except EntitlementRequired as e:
        classification = RuntimeErrorClassification.user(
            kind=RuntimeErrorKind.TENANT_ENTITLEMENT_DENIED,
            message=str(e),
            retry_disposition=RetryDisposition.NON_RETRYABLE,
            cause=e,
        )
        raise_application_error_from_classification(classification, e.detail)
    except Exception as e:
        classification = RuntimeErrorClassification.platform(
            kind=RuntimeErrorKind.WORKFLOW_BOOTSTRAP_UNAVAILABLE,
            message="Tracecat could not resolve the workflow registry",
            retry_disposition=RetryDisposition.RETRYABLE,
            cause=e,
        )
        raise_application_error_from_classification(classification)
    logger.info(
        "Resolved registry lock",
        num_origins=len(lock.origins),
        num_actions=len(lock.actions),
    )
    return lock
