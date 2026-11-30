"""Service for event sources, triggers and trigger bindings.

Every query filters on the caller's workspace, on top of RLS. Callers check
route scopes before calling in; writes check their trigger kind's
entitlement here (``ENTITLEMENT_BY_TRIGGER_KIND``).

A ``schedule`` trigger is a workflow schedule: its settings are the
``schedule`` row, which ``WorkflowSchedulesService`` writes with the trigger
row and its one workflow binding. Until schedules start their targets
through bindings, that binding cannot be added to, changed or removed.

A ``webhook`` trigger is a workflow's webhook: its settings are the
``webhook`` row, which ``tracecat.webhooks.service`` writes with the trigger
row and binding. Its binding is fixed the same way.

A ``case_trigger`` trigger is a workflow's case trigger: its settings are the
``case_trigger`` row, which ``CaseTriggersService`` writes with the trigger
row and binding. Its binding is fixed the same way, and the kind needs the
``case_addons`` plan feature.

A ``table`` trigger fires for inserted or updated rows of one table that
match its filter. Its settings are the ``table_trigger`` row, written here
with the trigger row; the filter is stored with columns named by ID
(``tracecat.triggers.table_filter``). The kind needs the ``table_triggers``
plan feature and ``table:read``.
"""

from __future__ import annotations

import secrets
import uuid
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, Select, String, delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstrumentedAttribute

from tracecat.audit.logger import audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope
from tracecat.db.errors import is_unique_violation
from tracecat.db.locks import derive_lock_key_from_parts, pg_advisory_xact_lock
from tracecat.db.models import (
    AgentPreset,
    CaseTrigger,
    EventSource,
    ObjectStorageTrigger,
    Schedule,
    Table,
    TableTrigger,
    Trigger,
    TriggerBinding,
    Webhook,
    Workflow,
)
from tracecat.db.soft_delete import with_deleted
from tracecat.exceptions import (
    EntitlementRequired,
    TracecatConflictError,
    TracecatNotFoundError,
    TracecatValidationError,
)
from tracecat.identifiers.schedules import ScheduleUUID
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowUUID
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    BindingChange,
    EventSourceKind,
    SubscriptionStatus,
    TableTriggerOperation,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    AwsSnsSourceConfig,
    CaseEventTriggerConfig,
    CaseEventTriggerConfigRead,
    EventSourceConfig,
    EventSourceCreate,
    EventSourceRead,
    EventSourceUpdate,
    LockedTriggerCount,
    ObjectStorageTriggerConfig,
    ObjectStorageTriggerConfigRead,
    ScheduleTriggerConfig,
    ScheduleTriggerConfigRead,
    TableTriggerConfig,
    TableTriggerConfigRead,
    TriggerBindingCreate,
    TriggerBindingRead,
    TriggerBindingUpdate,
    TriggerConfig,
    TriggerConfigRead,
    TriggerCreate,
    TriggerKindCount,
    TriggerListResponse,
    TriggerOrderBy,
    TriggerRead,
    TriggerSortDirection,
    TriggerUpdate,
    WebhookTriggerConfig,
    WebhookTriggerConfigRead,
    WorkflowBindingTarget,
)
from tracecat.triggers.table_filter import read_filter, store_filter
from tracecat.triggers.types import (
    ENTITLEMENT_BY_TRIGGER_KIND,
    EXECUTE_SCOPE_BY_TARGET,
    SOURCE_KINDS_BY_TRIGGER_KIND,
    TARGETS_ENTITLEMENT_BY_TRIGGER_KIND,
    TargetsChange,
    event_source_endpoint_url,
)
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks.schemas import WebhookApiKeyRead, WebhookUpdate
from tracecat.workflow.case_triggers.schemas import CaseTriggerUpdate
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.schedules.schemas import ScheduleCreate, ScheduleUpdate
from tracecat.workflow.schedules.service import WorkflowSchedulesService

_UQ_ENDPOINT_TOKEN = "uq_event_source_endpoint_token"
_UQ_SNS_TOPIC = "uq_event_source_aws_sns_topic"
_UQ_BINDING_WORKFLOW = "uq_trigger_binding_trigger_id_workflow_id"
_UQ_BINDING_AGENT = "uq_trigger_binding_trigger_id_agent_preset_id"


# A newer version may have written rows of a kind this one does not know
# (during a rolling deploy, or after an app-only rollback). Every read of the
# ``trigger`` table keeps to these kinds, so such rows are left out of lists
# and answer not found, instead of failing in ``TriggerKind(...)``.
_KNOWN_KINDS = tuple(kind.value for kind in TriggerKind)


def _not_found(what: str) -> TriggerError:
    return TriggerError(TriggerErrorCode.NOT_FOUND, f"{what} not found")


# Until schedules start their targets through bindings, the Temporal schedule
# runs the schedule's workflow and ignores every binding.
_SCHEDULE_TARGET_FIXED = (
    "A schedule trigger runs its schedule's workflow only, so its target"
    " cannot be added, changed or removed. Create another schedule for"
    " another workflow."
)
_WEBHOOK_TARGET_FIXED = (
    "A webhook trigger runs its own workflow only, so its target cannot be"
    " added, changed or removed. Use the webhook of the other workflow"
    " instead."
)
_CASE_TRIGGER_TARGET_FIXED = (
    "A case trigger runs its own workflow only, so its target cannot be"
    " added, changed or removed. Use the case trigger of the other workflow"
    " instead."
)
_FIXED_TARGET_BY_KIND: dict[TriggerKind, str] = {
    TriggerKind.SCHEDULE: _SCHEDULE_TARGET_FIXED,
    TriggerKind.WEBHOOK: _WEBHOOK_TARGET_FIXED,
    TriggerKind.CASE_TRIGGER: _CASE_TRIGGER_TARGET_FIXED,
}

# The scope a kind's settings need to be read, on top of ``trigger:read``: the
# same as on the kind's own routes. A webhook's URL holds its secret, and
# ``workflow:read`` is what shows it on the workflow page; the same scope shows
# a workflow's case trigger there.
_READ_SCOPE_BY_KIND: dict[TriggerKind, str] = {
    TriggerKind.SCHEDULE: "schedule:read",
    TriggerKind.WEBHOOK: "workflow:read",
    TriggerKind.CASE_TRIGGER: "workflow:read",
    # The settings name the table, its columns and the values it filters on.
    TriggerKind.TABLE: "table:read",
}


# ----- Per-kind mapping between API configs and stored columns -----


def _source_config(source: EventSource) -> EventSourceConfig:
    match EventSourceKind(source.kind):
        case EventSourceKind.AWS_SNS:
            return AwsSnsSourceConfig.model_validate(
                {**source.config, "kind": source.kind}
            )


def _source_identity(config: EventSourceConfig) -> tuple[str, ...]:
    """What identifies where a source's events come from."""
    match config:
        case AwsSnsSourceConfig(topic_arn=topic_arn):
            return (topic_arn,)


def _stored_source_config(config: EventSourceConfig) -> dict[str, Any]:
    """The ``event_source.config`` JSON: unset optional fields are left out,
    so a source without a pin stores what it did before pins existed."""
    return config.model_dump(mode="json", exclude={"kind"}, exclude_none=True)


def read_event_source(source: EventSource, role: Role) -> EventSourceRead:
    """Build the API view of a source.

    The endpoint URL and the subscription ref go only to callers who may
    change the source: anyone holding the URL can reach the ingest endpoint
    (it is never rotated), and an SNS subscription ARN is enough to
    unsubscribe a subscription confirmed without authentication.
    """
    kind = EventSourceKind(source.kind)
    can_manage = has_scope(role.scopes or frozenset(), "trigger:update")
    return EventSourceRead(
        id=source.id,
        kind=kind,
        name=source.name,
        config=_source_config(source),
        status=TriggerStatus(source.status),
        subscription_status=SubscriptionStatus(source.subscription_status),
        subscription_ref=source.subscription_ref if can_manage else None,
        endpoint_url=(
            event_source_endpoint_url(kind, source.endpoint_token)
            if can_manage
            else None
        ),
        created_at=source.created_at,
        updated_at=source.updated_at,
    )


class TriggersService(BaseWorkspaceService):
    """Manage a workspace's event sources, triggers and bindings."""

    service_name = "triggers"

    # ----- Event sources -----

    async def list_event_sources(
        self, page: PageParams
    ) -> CursorPaginatedResponse[EventSourceRead]:
        """List event sources, newest first."""
        statement = select(EventSource).where(
            EventSource.workspace_id == self.workspace_id
        )
        result = await paginate(
            self.session,
            statement,
            page=page,
            order_by=(EventSource.created_at.desc(), EventSource.surrogate_id.desc()),
        )
        return CursorPaginatedResponse(
            items=[read_event_source(source, self.role) for source in result.items],
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
        )

    async def get_event_source(self, source_id: uuid.UUID) -> EventSource:
        """Get a source of the workspace.

        Raises:
            TriggerError: ``not_found`` if the workspace has no such source.
        """
        source = await self.session.scalar(
            select(EventSource).where(
                EventSource.workspace_id == self.workspace_id,
                EventSource.id == source_id,
            )
        )
        if source is None:
            raise _not_found("Event source")
        return source

    @audit_log(resource_type="event_source", action="create")
    async def create_event_source(self, params: EventSourceCreate) -> EventSource:
        """Create a source with a new endpoint token.

        Raises:
            TriggerError: ``conflict`` if the workspace already has a source for
                the same feed (for ``aws_sns``, the same topic).
        """
        source = EventSource(
            workspace_id=self.workspace_id,
            kind=params.config.kind.value,
            name=params.name,
            config=_stored_source_config(params.config),
            status=params.status.value,
            subscription_status=SubscriptionStatus.PENDING.value,
            # 256 random bits. The token routes ingest and is never rotated,
            # since the customer's subscription is bound to the URL.
            endpoint_token=secrets.token_urlsafe(32),
        )
        self.session.add(source)
        await self._commit_source()
        await self.session.refresh(source)
        return source

    @audit_log(
        resource_type="event_source", action="update", resource_id_attr="source_id"
    )
    async def update_event_source(
        self, source_id: uuid.UUID, params: EventSourceUpdate
    ) -> EventSource:
        """Rename a source, change its feed, or take it online or offline.

        Changing where events come from resets the subscription: the new feed
        has to confirm again. Turning an online source's feed on, pointing it
        elsewhere or changing its pin changes what the online triggers on it
        run, so it needs the right to run their online bindings' targets.

        Raises:
            ScopeDeniedError: If the change needs the right to run a bound
                target and the caller lacks it.
            TriggerError: ``not_found``, ``invalid`` if the config changes
                kind, or ``conflict`` as for create.
        """
        await self._lock_config()
        source = await self.get_event_source(source_id)
        current = _source_config(source)
        moves_feed = params.config is not None and _source_identity(
            params.config
        ) != _source_identity(current)
        # Clearing or changing a pin changes which events reach the online
        # triggers, as a new feed does, but the subscription stays.
        changes_events = params.config is not None and params.config != current
        if _makes_live(source.status, params.status, changed=changes_events):
            await self._check_can_run_bound(
                select(ObjectStorageTrigger.trigger_id)
                .join(
                    Trigger,
                    (Trigger.id == ObjectStorageTrigger.trigger_id)
                    & (Trigger.workspace_id == ObjectStorageTrigger.workspace_id),
                )
                .where(
                    ObjectStorageTrigger.workspace_id == self.workspace_id,
                    ObjectStorageTrigger.source_id == source.id,
                    Trigger.status == TriggerStatus.ONLINE.value,
                )
            )
        if params.name is not None:
            source.name = params.name
        if params.status is not None:
            source.status = params.status.value
        if params.config is not None:
            if params.config.kind != source.kind:
                raise TriggerError(
                    TriggerErrorCode.INVALID, "A source's kind cannot change"
                )
            if moves_feed:
                source.subscription_status = SubscriptionStatus.PENDING.value
                source.subscription_ref = None
            source.config = _stored_source_config(params.config)
        await self._commit_source()
        await self.session.refresh(source)
        return source

    async def _commit_source(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            if is_unique_violation(e, _UQ_SNS_TOPIC):
                raise TriggerError(
                    TriggerErrorCode.CONFLICT,
                    "This workspace already has a source for that topic",
                ) from e
            if is_unique_violation(e, _UQ_ENDPOINT_TOKEN):
                # 256 random bits: not reachable in practice.
                raise TriggerError(
                    TriggerErrorCode.CONFLICT, "Endpoint token collision, retry"
                ) from e
            raise

    # ----- Triggers -----

    async def list_triggers(
        self,
        page: PageParams,
        *,
        kind: TriggerKind | None = None,
        source_id: uuid.UUID | None = None,
        workflow_id: WorkflowUUID | None = None,
        agent_preset_id: uuid.UUID | None = None,
        status: TriggerStatus | None = None,
        search: str | None = None,
        order_by: TriggerOrderBy = "created_at",
        sort: TriggerSortDirection | None = None,
    ) -> TriggerListResponse:
        """List triggers newest first, each with its config and bindings.

        ``order_by`` sorts by another field instead, ``sort`` in which
        direction (see ``_trigger_ordering``). A cursor holds its order, so a
        cursor from one order is refused under another.

        Kinds the caller may not read (``_check_kind_readable``) and kinds
        this version does not know are left out. Those left out because the
        plan lacks their feature are counted in ``locked``, so the tab can say
        they exist; that count follows every filter but ``status`` and
        ``search``. ``source_id`` keeps triggers that read that source.
        ``workflow_id`` and ``agent_preset_id`` keep triggers with a binding
        to that target; every binding of a kept trigger is still returned.
        ``status`` keeps online or offline triggers, and ``search`` those
        whose name contains it, ignoring case. ``counts`` holds the
        workspace's listable triggers per kind, ignoring every filter, so kind
        tabs stay put while filtering. Besides the page itself, one query
        reads the page's bindings, one per kind reads settings, one counts
        kinds, and one counts locked kinds when there are any.
        """
        readable: list[str] = []
        locked: dict[str, Entitlement] = {}
        for each in TriggerKind:
            entitlement = ENTITLEMENT_BY_TRIGGER_KIND[each]
            if entitlement is not None and not await self.has_entitlement(entitlement):
                locked[each.value] = entitlement
            elif await self._can_read(each):
                readable.append(each.value)
        filters: list[ColumnElement[bool]] = [Trigger.workspace_id == self.workspace_id]
        if kind is not None:
            filters.append(Trigger.kind == kind.value)
        if source_id is not None:
            filters.append(
                exists().where(
                    ObjectStorageTrigger.workspace_id == Trigger.workspace_id,
                    ObjectStorageTrigger.trigger_id == Trigger.id,
                    ObjectStorageTrigger.source_id == source_id,
                )
            )
        if workflow_id is not None:
            filters.append(_has_binding(TriggerBinding.workflow_id == workflow_id))
        if agent_preset_id is not None:
            filters.append(
                _has_binding(TriggerBinding.agent_preset_id == agent_preset_id)
            )
        # Status and name narrow the page only: the locked count never answers
        # them, so it can't reveal a hidden trigger's name or state.
        listed = list(filters)
        if status is not None:
            listed.append(Trigger.status == status.value)
        if search:
            listed.append(Trigger.name.icontains(search, autoescape=True))
        result = await paginate(
            self.session,
            select(Trigger).where(*listed, Trigger.kind.in_(readable)),
            page=page,
            order_by=_trigger_ordering(order_by, sort),
        )
        counts: list[LockedTriggerCount] = []
        if locked:
            rows = await self.session.execute(
                select(Trigger.kind, func.count())
                .where(*filters, Trigger.kind.in_(locked))
                .group_by(Trigger.kind)
                .order_by(Trigger.kind)
            )
            counts = [
                LockedTriggerCount(
                    kind=TriggerKind(locked_kind),
                    entitlement=locked[locked_kind],
                    count=count,
                )
                for locked_kind, count in rows.tuples()
            ]
        kind_counts = await self.session.execute(
            select(Trigger.kind, func.count())
            .where(
                Trigger.workspace_id == self.workspace_id,
                Trigger.kind.in_(readable),
            )
            .group_by(Trigger.kind)
            .order_by(Trigger.kind)
        )
        return TriggerListResponse(
            items=await self._read_triggers(result.items),
            next_cursor=result.next_cursor,
            prev_cursor=result.prev_cursor,
            has_more=result.has_more,
            has_previous=result.has_previous,
            locked=counts,
            counts=[
                TriggerKindCount(kind=TriggerKind(each), count=count)
                for each, count in kind_counts.tuples()
            ],
        )

    async def get_trigger(self, trigger_id: uuid.UUID) -> TriggerRead:
        """Get a trigger with its config and bindings.

        Raises:
            EntitlementRequired: If the plan lacks the kind's feature.
            ScopeDeniedError: Without the kind's read scope
                (``_READ_SCOPE_BY_KIND``).
            TriggerError: ``not_found`` if the workspace has no such trigger.
        """
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_kind_readable(TriggerKind(trigger.kind))
        (item,) = await self._read_triggers([trigger])
        return item

    @audit_log(resource_type="trigger", action="create")
    async def create_trigger(self, params: TriggerCreate) -> Trigger:
        """Create a trigger and its kind's settings in one transaction.

        A ``schedule`` trigger is created with its schedule and bound to the
        schedule's workflow; see ``_create_schedule_trigger``. A ``webhook``
        trigger is the workflow's existing webhook, given these settings and
        bound to the workflow; see ``_create_webhook_trigger``. A
        ``case_trigger`` trigger is the workflow's existing case trigger, the
        same way; see ``_create_case_trigger_trigger``.

        Raises:
            EntitlementRequired: If the plan lacks the kind's feature.
            ScopeDeniedError: For a schedule, without ``schedule:create`` or
                ``workflow:execute``; for a webhook or case trigger, without
                ``workflow:update`` or ``workflow:execute``.
            TriggerError: ``not_found`` if the source, workflow or a case tag
                is not in the workspace, ``invalid`` if the source's kind
                cannot feed this trigger kind or a case trigger cannot go
                online, ``conflict`` if the workflow was never saved
                (schedule) or its webhook or case trigger already is a
                trigger.
        """
        # Checked up front: the routes answer with the read view, and a write
        # that commits and then fails to read back would look like a failure.
        await self._check_kind_readable(params.config.kind)
        if isinstance(params.config, ScheduleTriggerConfig):
            return await self._create_schedule_trigger(params, params.config)
        if isinstance(params.config, WebhookTriggerConfig):
            return await self._create_webhook_trigger(params, params.config)
        if isinstance(params.config, CaseEventTriggerConfig):
            return await self._create_case_trigger_trigger(params, params.config)
        trigger = Trigger(
            id=uuid.uuid4(),
            workspace_id=self.workspace_id,
            kind=params.config.kind.value,
            name=params.name,
            status=params.status.value,
        )
        try:
            self.session.add(trigger)
            # The settings row's foreign key needs the header first.
            await self.session.flush()
            await self._write_config(trigger, params.config)
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise
        await self.session.refresh(trigger)
        return trigger

    @audit_log(resource_type="trigger", action="update", resource_id_attr="trigger_id")
    async def update_trigger(
        self, trigger_id: uuid.UUID, params: TriggerUpdate
    ) -> Trigger:
        """Rename a trigger, replace its config, or take it online or offline.

        Turning a trigger online, or changing which events an online trigger
        matches, needs the right to run its online bindings' targets, as
        making a binding live does.

        For a ``schedule`` trigger the config and status go to its schedule
        (as ``POST /schedules/{id}`` does), which needs ``schedule:update``.
        For a ``webhook`` trigger they go to its webhook (as
        ``PATCH /workflows/{id}/webhook`` does), which needs
        ``workflow:update``; for a ``case_trigger`` trigger, to its case
        trigger (as ``PATCH /workflows/{id}/case-trigger`` does), the same.

        Raises:
            EntitlementRequired: If the plan lacks the kind's feature.
            ScopeDeniedError: If the change needs the right to run a bound
                target and the caller lacks it.
            TriggerError: ``not_found``, or ``invalid`` if the config is of
                another kind, names a source that cannot feed it, moves a
                schedule, webhook or case trigger to another workflow, or
                would put a case trigger online without event types.
        """
        await self._lock_config()
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_kind_readable(TriggerKind(trigger.kind))
        if params.config is not None and params.config.kind != trigger.kind:
            raise TriggerError(
                TriggerErrorCode.INVALID, "A trigger's kind cannot change"
            )
        if _makes_live(
            trigger.status, params.status, changed=params.config is not None
        ):
            await self._check_can_run_bound([trigger.id])
        try:
            if trigger.kind == TriggerKind.SCHEDULE:
                # The schedule service writes the name, status and settings
                # and commits. It locks the workflow before the trigger row,
                # the same order as /schedules, so the header must not be
                # dirtied (and flushed) here first.
                await self._update_schedule_trigger(trigger, params)
                # Committed: nothing after this may fail and report the
                # change as failed. Callers read the trigger back themselves.
                return trigger
            if trigger.kind == TriggerKind.WEBHOOK:
                # As for schedules: the webhook service locks the workflow
                # and webhook before it writes the trigger row, and commits.
                await self._update_webhook_trigger(trigger, params)
                return trigger
            if trigger.kind == TriggerKind.CASE_TRIGGER:
                # As for webhooks: the case trigger service locks the
                # workflow before it writes the trigger row, and commits.
                await self._update_case_trigger_trigger(trigger, params)
                return trigger
            if params.name is not None:
                trigger.name = params.name
            if params.status is not None:
                trigger.status = params.status.value
            if params.config is not None:
                await self._write_config(trigger, params.config)
                # The header's timestamp covers its settings too.
                trigger.updated_at = func.now()
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise
        await self.session.refresh(trigger)
        return trigger

    @audit_log(resource_type="trigger", action="delete", resource_id_attr="trigger_id")
    async def delete_trigger(self, trigger_id: uuid.UUID) -> None:
        """Delete a trigger with its settings and bindings.

        Deleting a ``schedule`` trigger deletes its schedule, Temporal
        schedule included, and needs ``schedule:delete``. Deleting a
        ``webhook`` or ``case_trigger`` trigger turns the webhook or case
        trigger offline and keeps it (every workflow has one), and needs
        ``workflow:update``.

        Raises:
            EntitlementRequired: If the plan lacks the kind's feature.
            TriggerError: ``not_found`` if the workspace has no such trigger.
        """
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_kind_entitled(TriggerKind(trigger.kind))
        if trigger.kind == TriggerKind.SCHEDULE:
            schedules = WorkflowSchedulesService(self.session, self.role)
            try:
                # Commits. The schedule's database trigger deletes the
                # trigger row.
                await schedules.delete_trigger_schedule(trigger.id)
            except TracecatNotFoundError as e:
                await self.session.rollback()
                raise _not_found("Trigger") from e
            except BaseException:
                await self.session.rollback()
                raise
            return
        if trigger.kind == TriggerKind.WEBHOOK:
            try:
                # Commits. Turns the webhook offline and deletes the trigger
                # row; the webhook stays.
                await webhook_service.delete_trigger_webhook(
                    role=self.role, session=self.session, trigger_id=trigger.id
                )
            except TracecatNotFoundError as e:
                await self.session.rollback()
                raise _not_found("Trigger") from e
            except BaseException:
                await self.session.rollback()
                raise
            return
        if trigger.kind == TriggerKind.CASE_TRIGGER:
            try:
                # Commits. Turns the case trigger offline and deletes the
                # trigger row; the case trigger stays.
                await CaseTriggersService(
                    self.session, self.role
                ).delete_trigger_case_trigger(trigger.id)
            except TracecatNotFoundError as e:
                await self.session.rollback()
                raise _not_found("Trigger") from e
            except BaseException:
                await self.session.rollback()
                raise
            return
        deleted = await self.session.scalar(
            delete(Trigger)
            .where(Trigger.workspace_id == self.workspace_id, Trigger.id == trigger_id)
            .returning(Trigger.id)
        )
        if deleted is None:
            raise _not_found("Trigger")
        await self.session.commit()

    async def _create_schedule_trigger(
        self, params: TriggerCreate, config: ScheduleTriggerConfig
    ) -> Trigger:
        """Create a schedule, its trigger row and its workflow binding.

        The schedule service writes all three. Creating the schedule needs
        ``schedule:create``, as ``POST /schedules`` does; the binding makes
        the schedule run the workflow, so it also needs ``workflow:execute``.
        """
        _check_can_run(self.role, TriggerTargetType.WORKFLOW)
        schedules = WorkflowSchedulesService(self.session, self.role)
        try:
            schedule = await schedules.create_trigger_schedule(
                ScheduleCreate(
                    workflow_id=config.workflow_id,
                    status=params.status.value,
                    **_schedule_settings(config),
                ),
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            await self.session.rollback()
            raise _not_found("Workflow") from e
        except TracecatConflictError as e:
            await self.session.rollback()
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        except BaseException:
            await self.session.rollback()
            raise
        if schedule.trigger_id is None:
            raise RuntimeError(f"Schedule {schedule.id} was created without a trigger")
        return await self._get_trigger_row(schedule.trigger_id)

    async def _update_schedule_trigger(
        self, trigger: Trigger, params: TriggerUpdate
    ) -> None:
        """Send a trigger update to its schedule, which commits it.

        A config replaces every schedule setting; its workflow must stay the
        schedule's. The schedule service also writes the name and status to
        the trigger row.
        """
        update: dict[str, Any] = {}
        if isinstance(params.config, ScheduleTriggerConfig):
            workflow_id = await self.session.scalar(
                select(Schedule.workflow_id).where(
                    Schedule.workspace_id == self.workspace_id,
                    Schedule.trigger_id == trigger.id,
                )
            )
            if workflow_id != WorkflowUUID.new(params.config.workflow_id):
                raise TriggerError(
                    TriggerErrorCode.INVALID,
                    "A schedule's workflow cannot change. Create a schedule for"
                    " the other workflow instead.",
                )
            update |= _schedule_settings(params.config)
        if params.status is not None:
            update["status"] = params.status.value
        schedules = WorkflowSchedulesService(self.session, self.role)
        try:
            await schedules.update_trigger_schedule(
                trigger.id, ScheduleUpdate(**update), trigger_name=params.name
            )
        except TracecatNotFoundError as e:
            raise _not_found("Trigger") from e

    async def _create_webhook_trigger(
        self, params: TriggerCreate, config: WebhookTriggerConfig
    ) -> Trigger:
        """Make the workflow's webhook a trigger, with its trigger row and binding.

        The webhook service writes all three. Changing a webhook needs
        ``workflow:update``, as on the workflow page; the binding makes every
        request run the workflow, so it also needs ``workflow:execute``.
        """
        _check_can_run(self.role, TriggerTargetType.WORKFLOW)
        try:
            webhook = await webhook_service.create_trigger_webhook(
                role=self.role,
                session=self.session,
                workflow_id=WorkflowUUID.new(config.workflow_id),
                # The webhook already exists and may be live: only a status
                # the caller gave changes it, never the default.
                params=_webhook_update(
                    config,
                    params.status if "status" in params.model_fields_set else None,
                ),
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            await self.session.rollback()
            raise _not_found("Workflow") from e
        except TracecatConflictError as e:
            await self.session.rollback()
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        except BaseException:
            await self.session.rollback()
            raise
        if webhook.trigger_id is None:
            raise RuntimeError(f"Webhook {webhook.id} was saved without a trigger")
        return await self._get_trigger_row(webhook.trigger_id)

    async def _update_webhook_trigger(
        self, trigger: Trigger, params: TriggerUpdate
    ) -> None:
        """Send a trigger update to its webhook, which commits it.

        A config replaces every webhook setting; its workflow must stay the
        webhook's. The webhook service also writes the name and status to the
        trigger row.
        """
        status = params.status
        if isinstance(params.config, WebhookTriggerConfig):
            workflow_id = await self.session.scalar(
                select(Webhook.workflow_id).where(
                    Webhook.workspace_id == self.workspace_id,
                    Webhook.trigger_id == trigger.id,
                )
            )
            if workflow_id != WorkflowUUID.new(params.config.workflow_id):
                raise TriggerError(
                    TriggerErrorCode.INVALID,
                    "A webhook's workflow cannot change. Use the other"
                    " workflow's webhook instead.",
                )
            update = _webhook_update(params.config, status)
        else:
            update = WebhookUpdate.model_validate(
                {"status": status.value} if status is not None else {}
            )
        try:
            await webhook_service.update_trigger_webhook(
                role=self.role,
                session=self.session,
                trigger_id=trigger.id,
                params=update,
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            raise _not_found("Trigger") from e
        except TracecatConflictError as e:
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e

    async def _create_case_trigger_trigger(
        self, params: TriggerCreate, config: CaseEventTriggerConfig
    ) -> Trigger:
        """Make the workflow's case trigger a trigger, with its trigger row
        and binding.

        The case trigger service writes all three. Changing a case trigger
        needs ``workflow:update``, as on the workflow page; the binding makes
        every matching case event run the workflow, so it also needs
        ``workflow:execute``.
        """
        _check_can_run(self.role, TriggerTargetType.WORKFLOW)
        case_triggers = CaseTriggersService(self.session, self.role)
        try:
            case_trigger = await case_triggers.create_trigger_case_trigger(
                WorkflowUUID.new(config.workflow_id),
                # The case trigger already exists and may be live: only a
                # status the caller gave changes it, never the default.
                _case_trigger_update(
                    config,
                    params.status if "status" in params.model_fields_set else None,
                ),
                trigger_name=params.name,
            )
        except TracecatNotFoundError as e:
            await self.session.rollback()
            raise TriggerError(TriggerErrorCode.NOT_FOUND, str(e)) from e
        except TracecatConflictError as e:
            await self.session.rollback()
            raise TriggerError(TriggerErrorCode.CONFLICT, str(e)) from e
        except TracecatValidationError as e:
            await self.session.rollback()
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e
        except BaseException:
            await self.session.rollback()
            raise
        if case_trigger.trigger_id is None:
            raise RuntimeError(
                f"Case trigger {case_trigger.id} was saved without a trigger"
            )
        return await self._get_trigger_row(case_trigger.trigger_id)

    async def _update_case_trigger_trigger(
        self, trigger: Trigger, params: TriggerUpdate
    ) -> None:
        """Send a trigger update to its case trigger, which commits it.

        A config sets the case trigger settings it names; its workflow must
        stay the case trigger's. The case trigger service also writes the
        name and status to the trigger row.
        """
        status = params.status
        if isinstance(params.config, CaseEventTriggerConfig):
            workflow_id = await self.session.scalar(
                select(CaseTrigger.workflow_id).where(
                    CaseTrigger.workspace_id == self.workspace_id,
                    CaseTrigger.trigger_id == trigger.id,
                )
            )
            if workflow_id != WorkflowUUID.new(params.config.workflow_id):
                raise TriggerError(
                    TriggerErrorCode.INVALID,
                    "A case trigger's workflow cannot change. Use the other"
                    " workflow's case trigger instead.",
                )
            update = _case_trigger_update(params.config, status)
        else:
            update = CaseTriggerUpdate.model_validate(
                {"status": status.value} if status is not None else {}
            )
        try:
            await CaseTriggersService(
                self.session, self.role
            ).update_trigger_case_trigger(trigger.id, update, trigger_name=params.name)
        except TracecatNotFoundError as e:
            raise TriggerError(TriggerErrorCode.NOT_FOUND, str(e)) from e
        except TracecatValidationError as e:
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e

    async def _write_config(self, trigger: Trigger, config: TriggerConfig) -> None:
        """Insert or replace the kind's settings row of ``trigger``.

        Schedules, webhooks and case triggers are written by their own
        services instead (``_create_schedule_trigger``,
        ``_create_webhook_trigger``, ``_create_case_trigger_trigger`` and the
        matching updates).
        """
        match config:
            case ObjectStorageTriggerConfig(source_id=source_id, key_prefix=key_prefix):
                await self._check_source(TriggerKind.OBJECT_STORAGE, source_id)
                values = {"source_id": source_id, "key_prefix": key_prefix}
                await self.session.execute(
                    insert(ObjectStorageTrigger)
                    .values(
                        trigger_id=trigger.id,
                        workspace_id=trigger.workspace_id,
                        **values,
                    )
                    .on_conflict_do_update(
                        index_elements=[ObjectStorageTrigger.trigger_id], set_=values
                    )
                )
            case TableTriggerConfig():
                await self._write_table_config(trigger, config)
            case ScheduleTriggerConfig():
                raise TypeError("The schedule service writes schedule settings")
            case WebhookTriggerConfig():
                raise TypeError("The webhook service writes webhook settings")
            case CaseEventTriggerConfig():
                raise TypeError("The case trigger service writes case triggers")

    async def _write_table_config(
        self, trigger: Trigger, config: TableTriggerConfig
    ) -> None:
        """Insert or replace a ``table`` trigger's settings.

        The filter is checked against the table's columns and stored with
        columns named by ID. The table cannot change after create: events
        already queued for the old table would reach the new one's targets.

        Raises:
            TriggerError: ``not_found`` if the table is not in the workspace,
                ``invalid`` if the table changes or the filter does not fit it.
        """
        current_table_id = await self.session.scalar(
            select(TableTrigger.table_id).where(
                TableTrigger.workspace_id == self.workspace_id,
                TableTrigger.trigger_id == trigger.id,
            )
        )
        if current_table_id is not None and current_table_id != config.table_id:
            raise TriggerError(
                TriggerErrorCode.INVALID,
                "A table trigger's table cannot change. Create a trigger on the"
                " other table instead.",
            )
        table = await self.session.scalar(
            select(Table).where(
                Table.workspace_id == self.workspace_id, Table.id == config.table_id
            )
        )
        if table is None:
            raise _not_found("Table")
        try:
            stored_filter = (
                store_filter(config.filter, table.columns)
                if config.filter is not None
                else None
            )
        except TracecatValidationError as e:
            raise TriggerError(TriggerErrorCode.INVALID, str(e)) from e
        values = {
            "table_id": table.id,
            "operations": [operation.value for operation in config.operations],
            "filter": stored_filter,
        }
        await self.session.execute(
            insert(TableTrigger)
            .values(trigger_id=trigger.id, workspace_id=trigger.workspace_id, **values)
            .on_conflict_do_update(
                index_elements=[TableTrigger.trigger_id], set_=values
            )
        )

    async def _read_configs(
        self, triggers: Sequence[Trigger]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Read the settings of ``triggers``: one query per kind present."""
        ids_by_kind: defaultdict[TriggerKind, list[uuid.UUID]] = defaultdict(list)
        for trigger in triggers:
            ids_by_kind[TriggerKind(trigger.kind)].append(trigger.id)
        configs: dict[uuid.UUID, TriggerConfigRead] = {}
        for kind, trigger_ids in ids_by_kind.items():
            match kind:
                case TriggerKind.OBJECT_STORAGE:
                    rows = await self.session.execute(
                        select(
                            ObjectStorageTrigger.trigger_id,
                            ObjectStorageTrigger.source_id,
                            ObjectStorageTrigger.key_prefix,
                            EventSource.name,
                        )
                        .join(
                            EventSource,
                            (EventSource.id == ObjectStorageTrigger.source_id)
                            & (
                                EventSource.workspace_id
                                == ObjectStorageTrigger.workspace_id
                            ),
                        )
                        .where(
                            ObjectStorageTrigger.workspace_id == self.workspace_id,
                            ObjectStorageTrigger.trigger_id.in_(trigger_ids),
                        )
                    )
                    for trigger_id, source_id, key_prefix, source_name in rows.tuples():
                        configs[trigger_id] = ObjectStorageTriggerConfigRead(
                            kind=TriggerKind.OBJECT_STORAGE,
                            source_id=source_id,
                            key_prefix=key_prefix,
                            source_name=source_name,
                        )
                case TriggerKind.SCHEDULE:
                    schedules = await self.session.scalars(
                        select(Schedule).where(
                            Schedule.workspace_id == self.workspace_id,
                            Schedule.trigger_id.in_(trigger_ids),
                        )
                    )
                    for schedule in schedules:
                        if schedule.trigger_id is not None:
                            configs[schedule.trigger_id] = _schedule_config(schedule)
                case TriggerKind.WEBHOOK:
                    # The API key loads with the webhook (one more query).
                    webhooks = await self.session.scalars(
                        select(Webhook).where(
                            Webhook.workspace_id == self.workspace_id,
                            Webhook.trigger_id.in_(trigger_ids),
                        )
                    )
                    for webhook in webhooks:
                        if webhook.trigger_id is not None:
                            configs[webhook.trigger_id] = _webhook_config(webhook)
                case TriggerKind.CASE_TRIGGER:
                    case_triggers = await self.session.scalars(
                        select(CaseTrigger).where(
                            CaseTrigger.workspace_id == self.workspace_id,
                            CaseTrigger.trigger_id.in_(trigger_ids),
                        )
                    )
                    for case_trigger in case_triggers:
                        if case_trigger.trigger_id is not None:
                            configs[case_trigger.trigger_id] = _case_trigger_config(
                                case_trigger
                            )
                case TriggerKind.TABLE:
                    # The table's columns load with it (one more query).
                    # Settings are written with a Core upsert, so objects
                    # already in the session are refreshed, not reused.
                    rows = await self.session.execute(
                        select(TableTrigger, Table)
                        .join(
                            Table,
                            (Table.id == TableTrigger.table_id)
                            & (Table.workspace_id == TableTrigger.workspace_id),
                        )
                        .where(
                            TableTrigger.workspace_id == self.workspace_id,
                            TableTrigger.trigger_id.in_(trigger_ids),
                        )
                        .execution_options(populate_existing=True)
                    )
                    for table_trigger, table in rows.tuples():
                        configs[table_trigger.trigger_id] = _table_trigger_config(
                            table_trigger, table
                        )
        return configs

    # ----- Bindings -----

    @audit_log(resource_type="trigger_binding", action="create")
    async def create_binding(
        self, trigger_id: uuid.UUID, params: TriggerBindingCreate
    ) -> TriggerBinding:
        """Bind a trigger to a workflow or agent preset of this workspace.

        Raises:
            EntitlementRequired: If the plan lacks the trigger kind's feature.
            ScopeDeniedError: If the caller may not run the target, or may
                not read what the trigger's events carry (its kind's read
                scope, such as ``table:read``).
            TriggerError: ``not_found`` if the trigger or target is not in the
                workspace, ``conflict`` if the trigger already has that target,
                ``invalid`` for a ``schedule``, ``webhook`` or ``case_trigger``
                trigger, whose one target is fixed.
        """
        _check_can_run(self.role, params.target.type)
        await self._lock_config()
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_bindings_editable(trigger)
        _check_can_receive(self.role, TriggerKind(trigger.kind))
        binding = TriggerBinding(
            workspace_id=self.workspace_id,
            trigger_id=trigger.id,
            status=params.status.value,
        )
        match params.target:
            case WorkflowBindingTarget(workflow_id=workflow_id):
                binding.target_type = TriggerTargetType.WORKFLOW.value
                binding.workflow_id = await self._workflow_target(workflow_id)
            case AgentBindingTarget(
                agent_preset_id=agent_preset_id, instruction=instruction
            ):
                binding.target_type = TriggerTargetType.AGENT.value
                binding.agent_preset_id = await self._agent_target(agent_preset_id)
                binding.instruction = instruction
        self.session.add(binding)
        try:
            await self.session.flush()
        except IntegrityError as e:
            await self.session.rollback()
            if is_unique_violation(e, _UQ_BINDING_WORKFLOW, _UQ_BINDING_AGENT):
                raise TriggerError(
                    TriggerErrorCode.CONFLICT,
                    "The trigger is already bound to that target",
                ) from e
            raise
        await self._commit_targets_change(
            trigger, binding, BindingChange.CREATED, makes_live=True
        )
        await self.session.refresh(binding)
        return binding

    @audit_log(
        resource_type="trigger_binding", action="update", resource_id_attr="binding_id"
    )
    async def update_binding(
        self,
        trigger_id: uuid.UUID,
        binding_id: uuid.UUID,
        params: TriggerBindingUpdate,
    ) -> TriggerBinding:
        """Take a binding online or offline, or change an agent's instruction.

        Taking a binding offline needs only ``trigger:update``. Turning it on
        or changing what the agent is told needs the right to run the target
        and to read the trigger's events, as creating it does.

        Raises:
            ScopeDeniedError: If the update needs the right to run the target
                and the caller lacks it.
            EntitlementRequired: If the plan lacks the trigger kind's feature.
            TriggerError: ``not_found``, or ``invalid`` for an instruction on a
                workflow binding or for any change to a ``schedule``,
                ``webhook`` or ``case_trigger`` trigger's binding.
        """
        await self._lock_config()
        binding = await self._get_binding_row(trigger_id, binding_id)
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_bindings_editable(trigger)
        makes_live = (
            params.status == TriggerStatus.ONLINE or params.instruction is not None
        )
        if makes_live:
            _check_can_run(self.role, TriggerTargetType(binding.target_type))
            _check_can_receive(self.role, TriggerKind(trigger.kind))
        if params.status is not None:
            binding.status = params.status.value
        if params.instruction is not None:
            if binding.target_type != TriggerTargetType.AGENT:
                raise TriggerError(
                    TriggerErrorCode.INVALID, "Only agent bindings have an instruction"
                )
            binding.instruction = params.instruction
        await self._commit_targets_change(
            trigger, binding, BindingChange.UPDATED, makes_live=makes_live
        )
        await self.session.refresh(binding)
        return binding

    @audit_log(
        resource_type="trigger_binding", action="delete", resource_id_attr="binding_id"
    )
    async def delete_binding(
        self, trigger_id: uuid.UUID, binding_id: uuid.UUID
    ) -> None:
        """Delete one binding of a trigger.

        Raises:
            EntitlementRequired: If the plan lacks the trigger kind's feature.
            TriggerError: ``not_found`` if the trigger has no such binding,
                ``invalid`` for a ``schedule``, ``webhook`` or ``case_trigger``
                trigger, whose one target is fixed.
        """
        await self._lock_config()
        binding = await self._get_binding_row(trigger_id, binding_id)
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_bindings_editable(trigger)
        deleted = await self.session.scalar(
            delete(TriggerBinding)
            .where(
                TriggerBinding.workspace_id == self.workspace_id,
                TriggerBinding.trigger_id == trigger_id,
                TriggerBinding.id == binding_id,
            )
            .returning(TriggerBinding.id)
        )
        if deleted is None:
            raise _not_found("Binding")
        await self._commit_targets_change(
            trigger, binding, BindingChange.DELETED, makes_live=False
        )

    async def read_binding(self, binding: TriggerBinding) -> TriggerBindingRead:
        """Build the API view of one binding."""
        (item,) = await self._read_bindings(
            select_bindings().where(
                TriggerBinding.workspace_id == self.workspace_id,
                TriggerBinding.trigger_id == binding.trigger_id,
                TriggerBinding.id == binding.id,
            )
        )
        return item

    # ----- Targets changed hooks -----

    async def _commit_targets_change(
        self,
        trigger: Trigger,
        binding: TriggerBinding,
        change: BindingChange,
        *,
        makes_live: bool,
    ) -> None:
        """Run the targets changed hooks on a written binding, then commit.

        A hook that raises refuses the change: it is rolled back.
        """
        try:
            await self.session.flush()
            await self._targets_changed(
                trigger,
                TargetsChange(
                    trigger_id=trigger.id,
                    kind=TriggerKind(trigger.kind),
                    binding_id=binding.id,
                    change=change,
                    target_type=TriggerTargetType(binding.target_type),
                    workflow_id=binding.workflow_id,
                    makes_live=makes_live,
                ),
            )
            await self.session.commit()
        except BaseException:
            await self.session.rollback()
            raise

    async def _targets_changed(self, trigger: Trigger, change: TargetsChange) -> None:
        """Check and apply a change to a trigger's targets, before it commits.

        An object storage or table trigger starts any targets, so nothing is
        checked.
        A schedule, webhook or case trigger belongs to one workflow (its own
        workflow, ``_own_workflow_id``) and always starts it:

        - Its own workflow's binding cannot be changed or removed. To stop
          it, turn the trigger off.
        - Putting any other target to work needs ``trigger_targets``.
          Removing a target or turning it off does not.

        Then the kind's own hook runs. Not reached for those kinds yet: their
        bindings are fixed (``_FIXED_TARGET_BY_KIND``).

        Raises:
            TriggerError: ``invalid`` for a change to the own workflow's binding.
            EntitlementRequired: Without ``trigger_targets``.
        """
        if change.kind in (TriggerKind.OBJECT_STORAGE, TriggerKind.TABLE):
            return
        # Subscripted, so a kind added without an entry fails closed.
        entitlement = TARGETS_ENTITLEMENT_BY_TRIGGER_KIND[change.kind]
        if change.change != BindingChange.CREATED and (
            change.target_type == TriggerTargetType.WORKFLOW
            and change.workflow_id is not None
            and change.workflow_id == await self._own_workflow_id(trigger)
        ):
            raise TriggerError(
                TriggerErrorCode.INVALID,
                "A trigger always starts its own workflow, so that target cannot"
                " be changed or removed. Turn the trigger off instead.",
            )
        if change.makes_live and not await self.has_entitlement(entitlement):
            raise EntitlementRequired(entitlement.value)
        match change.kind:
            case TriggerKind.SCHEDULE:
                await self._schedule_targets_changed(trigger, change)
            case TriggerKind.WEBHOOK:
                await self._webhook_targets_changed(trigger, change)
            case TriggerKind.CASE_TRIGGER:
                await self._case_trigger_targets_changed(trigger, change)

    async def _schedule_targets_changed(
        self, trigger: Trigger, change: TargetsChange
    ) -> None:
        """Keep a schedule's Temporal action in step with its targets.

        Nothing to do yet: a schedule starts its own workflow only.
        """

    async def _webhook_targets_changed(
        self, trigger: Trigger, change: TargetsChange
    ) -> None:
        """Hold a webhook's targets to its wait mode.

        Nothing to do yet: a webhook starts its own workflow only.
        """

    async def _case_trigger_targets_changed(
        self, trigger: Trigger, change: TargetsChange
    ) -> None:
        """React to a change in a case trigger's targets.

        Nothing to do yet: a case trigger starts its own workflow only.
        """

    async def _own_workflow_id(self, trigger: Trigger) -> uuid.UUID | None:
        """The workflow a schedule, webhook or case trigger belongs to.

        That is the ``workflow_id`` of the kind's settings row. ``None`` for
        another kind, or for a trigger without a workflow of its own.

        Raises:
            TriggerError: ``not_found`` if the trigger has no settings row, so
                a check that relies on the answer fails closed.
        """
        match TriggerKind(trigger.kind):
            case TriggerKind.SCHEDULE:
                stmt = select(Schedule.workflow_id).where(
                    Schedule.workspace_id == self.workspace_id,
                    Schedule.trigger_id == trigger.id,
                )
            case TriggerKind.WEBHOOK:
                stmt = select(Webhook.workflow_id).where(
                    Webhook.workspace_id == self.workspace_id,
                    Webhook.trigger_id == trigger.id,
                )
            case TriggerKind.CASE_TRIGGER:
                stmt = select(CaseTrigger.workflow_id).where(
                    CaseTrigger.workspace_id == self.workspace_id,
                    CaseTrigger.trigger_id == trigger.id,
                )
            case _:
                return None
        if (row := (await self.session.execute(stmt)).one_or_none()) is None:
            raise _not_found("Trigger settings")
        return row[0]

    # ----- Helpers -----

    async def _can_read(self, kind: TriggerKind) -> bool:
        """Whether the caller may read triggers of ``kind`` at all.

        A kind needs its plan feature and its read scope
        (``_READ_SCOPE_BY_KIND``): a schedule's settings, inputs included, are
        as private as on ``/schedules``, and a webhook's URL as on the
        workflow page.
        """
        entitlement = ENTITLEMENT_BY_TRIGGER_KIND[kind]
        if entitlement is not None and not await self.has_entitlement(entitlement):
            return False
        if (scope := _READ_SCOPE_BY_KIND.get(kind)) is not None:
            return has_scope(self.role.scopes or frozenset(), scope)
        return True

    async def _check_kind_readable(self, kind: TriggerKind) -> None:
        """Require the kind's plan feature and its read scope, if any.

        Raises:
            EntitlementRequired: If the organization lacks the feature (403).
            ScopeDeniedError: Without the kind's ``_READ_SCOPE_BY_KIND`` scope.
        """
        await self._check_kind_entitled(kind)
        if (scope := _READ_SCOPE_BY_KIND.get(kind)) is not None:
            check_scopes(self.role, scope)

    async def _check_kind_entitled(self, kind: TriggerKind) -> None:
        """Require the plan feature of a trigger kind, if it has one.

        Raises:
            EntitlementRequired: If the organization lacks it (403).
        """
        entitlement = ENTITLEMENT_BY_TRIGGER_KIND[kind]
        if entitlement is not None and not await self.has_entitlement(entitlement):
            raise EntitlementRequired(entitlement.value)

    async def _check_bindings_editable(self, trigger: Trigger) -> None:
        """Refuse binding changes the trigger's kind cannot honour yet."""
        kind = TriggerKind(trigger.kind)
        await self._check_kind_entitled(kind)
        if (fixed := _FIXED_TARGET_BY_KIND.get(kind)) is not None:
            raise TriggerError(TriggerErrorCode.INVALID, fixed)

    async def _lock_config(self) -> None:
        """Serialize this workspace's trigger config writes until commit.

        Whether a write needs the execute scope depends on the state of the
        source, trigger and bindings behind it. Every write that checks or
        changes that state takes this lock before reading, so the check never
        runs against a state another request is about to change.
        """
        await pg_advisory_xact_lock(
            self.session,
            derive_lock_key_from_parts(
                "tracecat.triggers.config", str(self.workspace_id)
            ),
        )

    async def _check_can_run_bound(
        self, trigger_ids: Select[Any] | Sequence[uuid.UUID]
    ) -> None:
        """Require the right to run every target online-bound to these triggers."""
        target_types = await self.session.scalars(
            select(TriggerBinding.target_type)
            .where(
                TriggerBinding.workspace_id == self.workspace_id,
                TriggerBinding.trigger_id.in_(trigger_ids),
                TriggerBinding.status == TriggerStatus.ONLINE.value,
            )
            .distinct()
        )
        for target_type in target_types:
            _check_can_run(self.role, TriggerTargetType(target_type))

    async def _read_triggers(self, triggers: Sequence[Trigger]) -> list[TriggerRead]:
        if not triggers:
            return []
        trigger_ids = [trigger.id for trigger in triggers]
        configs = await self._read_configs(triggers)
        bindings = await self._read_bindings(
            select_bindings().where(
                TriggerBinding.workspace_id == self.workspace_id,
                TriggerBinding.trigger_id.in_(trigger_ids),
            )
        )
        by_trigger: dict[uuid.UUID, list[TriggerBindingRead]] = {
            trigger_id: [] for trigger_id in trigger_ids
        }
        for binding in bindings:
            by_trigger[binding.trigger_id].append(binding)
        items: list[TriggerRead] = []
        for trigger in triggers:
            if (config := configs.get(trigger.id)) is None:
                # The service writes header and settings together, so this is
                # a broken row, not a user error.
                raise RuntimeError(
                    f"Trigger {trigger.id} has no {trigger.kind} settings"
                )
            items.append(
                TriggerRead(
                    id=trigger.id,
                    kind=TriggerKind(trigger.kind),
                    name=trigger.name,
                    status=TriggerStatus(trigger.status),
                    config=config,
                    bindings=by_trigger[trigger.id],
                    created_at=trigger.created_at,
                    updated_at=trigger.updated_at,
                )
            )
        return items

    async def _read_bindings(self, statement: Select[Any]) -> list[TriggerBindingRead]:
        result = await self.session.execute(
            # A soft-deleted preset still names its binding until part 4 skips it.
            with_deleted(
                statement.order_by(
                    TriggerBinding.created_at, TriggerBinding.surrogate_id
                )
            )
        )
        return [
            TriggerBindingRead(
                id=binding.id,
                trigger_id=binding.trigger_id,
                target_type=TriggerTargetType(binding.target_type),
                target_id=target_id,
                target_name=target_name,
                instruction=binding.instruction,
                status=TriggerStatus(binding.status),
                created_at=binding.created_at,
                updated_at=binding.updated_at,
            )
            for binding, target_id, target_name in result.tuples()
        ]

    async def _get_trigger_row(self, trigger_id: uuid.UUID) -> Trigger:
        """Get a trigger row of a kind this version knows (``_KNOWN_KINDS``)."""
        trigger = await self.session.scalar(
            select(Trigger).where(
                Trigger.workspace_id == self.workspace_id,
                Trigger.id == trigger_id,
                Trigger.kind.in_(_KNOWN_KINDS),
            )
        )
        if trigger is None:
            raise _not_found("Trigger")
        return trigger

    async def _get_binding_row(
        self, trigger_id: uuid.UUID, binding_id: uuid.UUID
    ) -> TriggerBinding:
        binding = await self.session.scalar(
            select(TriggerBinding).where(
                TriggerBinding.workspace_id == self.workspace_id,
                TriggerBinding.trigger_id == trigger_id,
                TriggerBinding.id == binding_id,
            )
        )
        if binding is None:
            raise _not_found("Binding")
        return binding

    async def _check_source(
        self, kind: TriggerKind, source_id: uuid.UUID | None
    ) -> None:
        """Check the source is in this workspace and can feed ``kind``."""
        allowed = SOURCE_KINDS_BY_TRIGGER_KIND.get(kind, frozenset())
        if source_id is None:
            if allowed:
                raise TriggerError(
                    TriggerErrorCode.INVALID, f"A {kind.value} trigger needs a source"
                )
            return
        source = await self.get_event_source(source_id)
        if source.kind not in allowed:
            raise TriggerError(
                TriggerErrorCode.INVALID,
                f"A {source.kind} source cannot feed a {kind.value} trigger",
            )

    async def _workflow_target(self, workflow_id: AnyWorkflowID) -> uuid.UUID:
        workflow_uuid = WorkflowUUID.new(workflow_id)
        found = await self.session.scalar(
            select(Workflow.id).where(
                Workflow.workspace_id == self.workspace_id,
                Workflow.id == workflow_uuid,
            )
        )
        if found is None:
            raise _not_found("Workflow")
        return found

    async def _agent_target(self, agent_preset_id: uuid.UUID) -> uuid.UUID:
        # Soft-deleted presets are filtered out by default.
        found = await self.session.scalar(
            select(AgentPreset.id).where(
                AgentPreset.workspace_id == self.workspace_id,
                AgentPreset.id == agent_preset_id,
            )
        )
        if found is None:
            raise _not_found("Agent preset")
        return found


def _schedule_settings(config: ScheduleTriggerConfig) -> dict[str, Any]:
    """A schedule trigger config's schedule settings: all but kind and workflow."""
    return config.model_dump(exclude={"kind", "workflow_id"})


def _schedule_config(schedule: Schedule) -> ScheduleTriggerConfigRead:
    """The trigger view of a schedule row.

    Built without validation: a row the ``/schedules`` routes wrote is shown
    as it is, even one an update left without cron or interval.
    """
    return ScheduleTriggerConfigRead.model_construct(
        kind=TriggerKind.SCHEDULE,
        workflow_id=WorkflowUUID.new(schedule.workflow_id),
        schedule_id=ScheduleUUID.new(schedule.id),
        cron=schedule.cron,
        every=schedule.every,
        offset=schedule.offset,
        start_at=schedule.start_at,
        end_at=schedule.end_at,
        timeout=schedule.timeout or 0,
        inputs=schedule.inputs,
    )


def _webhook_update(
    config: WebhookTriggerConfig, status: TriggerStatus | None
) -> WebhookUpdate:
    """A webhook trigger config as a webhook update: the settings the caller
    gave, and the status when one is given.

    Settings left out keep the webhook's saved values. Their defaults must not
    be written: an empty ``allowlisted_cidrs`` allows every address.
    """
    values: dict[str, Any] = config.model_dump(
        exclude={"kind", "workflow_id"}, exclude_unset=True
    )
    if status is not None:
        values["status"] = status.value
    return WebhookUpdate.model_validate(values)


def _webhook_config(webhook: Webhook) -> WebhookTriggerConfigRead:
    """The trigger view of a webhook row, URL included.

    Only callers with ``workflow:read`` get here (``_READ_SCOPE_BY_KIND``),
    the same callers ``GET /workflows/{id}/webhook`` shows the URL to.
    """
    api_key = webhook.api_key
    return WebhookTriggerConfigRead(
        kind=TriggerKind.WEBHOOK,
        workflow_id=WorkflowUUID.new(webhook.workflow_id),
        webhook_id=webhook.id,
        methods=list(webhook.methods or []),
        allowlisted_cidrs=list(webhook.allowlisted_cidrs or []),
        include_headers=bool(webhook.include_headers),
        url=webhook.url,
        api_key=(
            WebhookApiKeyRead.model_validate(api_key, from_attributes=True)
            if api_key is not None
            else None
        ),
    )


def _case_trigger_update(
    config: CaseEventTriggerConfig, status: TriggerStatus | None
) -> CaseTriggerUpdate:
    """A case trigger config as a case trigger update: the settings the
    caller gave, and the status when one is given.

    Settings left out keep the case trigger's saved values.
    """
    values: dict[str, Any] = config.model_dump(
        exclude={"kind", "workflow_id"}, exclude_unset=True
    )
    if status is not None:
        values["status"] = status.value
    return CaseTriggerUpdate.model_validate(values)


def _case_trigger_config(case_trigger: CaseTrigger) -> CaseEventTriggerConfigRead:
    """The trigger view of a case trigger row.

    Only callers with ``workflow:read`` and ``case_addons`` get here
    (``_READ_SCOPE_BY_KIND``, ``ENTITLEMENT_BY_TRIGGER_KIND``), the same
    callers ``GET /workflows/{id}/case-trigger`` answers.
    """
    return CaseEventTriggerConfigRead.model_validate(
        {
            "kind": TriggerKind.CASE_TRIGGER,
            "workflow_id": WorkflowUUID.new(case_trigger.workflow_id),
            "case_trigger_id": case_trigger.id,
            "event_types": list(case_trigger.event_types or []),
            "tag_filters": list(case_trigger.tag_filters or []),
        }
    )


def _table_trigger_config(
    table_trigger: TableTrigger, table: Table
) -> TableTriggerConfigRead:
    """The trigger view of a ``table_trigger`` row, with current column names."""
    read = (
        read_filter(table_trigger.filter, table.columns)
        if table_trigger.filter is not None
        else None
    )
    return TableTriggerConfigRead(
        kind=TriggerKind.TABLE,
        table_id=table.id,
        table_name=table.name,
        operations=[TableTriggerOperation(each) for each in table_trigger.operations],
        filter=read.filter if read is not None else None,
        filter_error=read.error if read is not None else None,
    )


def _makes_live(
    current: str, requested: TriggerStatus | None, *, changed: bool
) -> bool:
    """Whether an update turns a row on, or changes what an online row matches."""
    will_be_online = (requested or TriggerStatus(current)) == TriggerStatus.ONLINE
    turned_on = requested == TriggerStatus.ONLINE and current != TriggerStatus.ONLINE
    return will_be_online and (turned_on or changed)


def _check_can_run(role: Role, target_type: TriggerTargetType) -> None:
    """Binding a target means every matching event runs it, so a caller who
    makes a binding live needs the right to run its target."""
    check_scopes(role, EXECUTE_SCOPE_BY_TARGET[target_type])


def _check_can_receive(role: Role, kind: TriggerKind) -> None:
    """A live binding hands every event to its target, where the caller can
    read it, so it needs the scope that reads the kind's events and settings
    (``_READ_SCOPE_BY_KIND``): ``table:read`` for the rows a ``table``
    trigger delivers."""
    if (scope := _READ_SCOPE_BY_KIND.get(kind)) is not None:
        check_scopes(role, scope)


def _trigger_ordering(
    order_by: TriggerOrderBy, sort: TriggerSortDirection | None
) -> tuple[ColumnElement[Any], ...]:
    """The trigger list's ``ORDER BY``: the field, then newest first.

    Without ``sort``, ``created_at`` sorts newest first and the other fields
    ascending. ``name`` ignores case. Ties on ``name``, ``kind`` or
    ``status`` keep the default newest-first order; ``surrogate_id`` is
    unique, so every order is total and cursors page without gaps or repeats.
    """
    newest_first = (Trigger.created_at.desc(), Trigger.surrogate_id.desc())
    if order_by == "created_at":
        if sort == "asc":
            return (Trigger.created_at.asc(), Trigger.surrogate_id.asc())
        return newest_first
    key: ColumnElement[str] | InstrumentedAttribute[str]
    match order_by:
        case "name":
            # Typed so the paginator can carry the value in a cursor.
            key = func.lower(Trigger.name, type_=String())
        case "kind":
            key = Trigger.kind
        case "status":
            key = Trigger.status
    return (key.desc() if sort == "desc" else key.asc(), *newest_first)


def _has_binding(target: ColumnElement[bool]) -> ColumnElement[bool]:
    return exists().where(
        TriggerBinding.workspace_id == Trigger.workspace_id,
        TriggerBinding.trigger_id == Trigger.id,
        target,
    )


def select_bindings() -> Select[Any]:
    """Select bindings with their target's ID and display name."""
    return (
        select(
            TriggerBinding,
            func.coalesce(TriggerBinding.workflow_id, TriggerBinding.agent_preset_id),
            func.coalesce(Workflow.title, AgentPreset.name),
        )
        .outerjoin(
            Workflow,
            (Workflow.id == TriggerBinding.workflow_id)
            & (Workflow.workspace_id == TriggerBinding.workspace_id),
        )
        .outerjoin(
            AgentPreset,
            (AgentPreset.id == TriggerBinding.agent_preset_id)
            & (AgentPreset.workspace_id == TriggerBinding.workspace_id),
        )
    )
