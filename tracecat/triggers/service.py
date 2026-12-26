"""Service for event sources, triggers and trigger bindings.

Every query filters on the caller's workspace, on top of RLS. Callers check
route scopes before calling in; writes check their trigger kind's
entitlement here (``TriggerHandler.entitlement``). Per-kind metadata, CRUD
and settings hydration live in ``tracecat.triggers.handlers``.
"""

from __future__ import annotations

import secrets
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    delete,
    exists,
    false,
    func,
    or_,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstrumentedAttribute

from tracecat import config
from tracecat.audit.logger import audit_log
from tracecat.auth.types import Role
from tracecat.authz.controls import check_scopes, has_scope
from tracecat.db.errors import is_foreign_key_violation, is_unique_violation
from tracecat.db.locks import lock_trigger_config
from tracecat.db.models import (
    AgentPreset,
    EventOutbox,
    EventSource,
    Trigger,
    TriggerBinding,
    Workflow,
)
from tracecat.db.soft_delete import with_deleted
from tracecat.exceptions import EntitlementRequired
from tracecat.identifiers.workflow import AnyWorkflowID, WorkflowUUID
from tracecat.pagination import CursorPaginatedResponse, PageParams, paginate
from tracecat.service import BaseWorkspaceService
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.enums import (
    BindingChange,
    EventSourceKind,
    ProvisioningStatus,
    SubscriptionStatus,
    TriggerBindingHealth,
    TriggerErrorCode,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.extensions import execute_scope_for, extension_kind_read_access
from tracecat.triggers.handlers import TRIGGER_HANDLERS, HandlerContext, get_handler
from tracecat.triggers.handlers.base import (
    KNOWN_TRIGGER_KINDS,
)
from tracecat.triggers.handlers.base import (
    check_can_run as _check_can_run,
)
from tracecat.triggers.handlers.base import (
    get_trigger_row as _get_trigger_row,
)
from tracecat.triggers.handlers.base import (
    not_found as _not_found,
)
from tracecat.triggers.handlers.schedule import sync_schedule_action
from tracecat.triggers.handlers.webhook import (
    check_targets_change as check_webhook_targets_change,
)
from tracecat.triggers.runs.schemas import TriggerRunOrigin
from tracecat.triggers.schemas import (
    AgentBindingTarget,
    AwsSnsManagedSourceConfig,
    AwsSnsManagedSourceConfigRead,
    AwsSnsSourceConfig,
    EventSourceConfig,
    EventSourceConfigRead,
    EventSourceCreate,
    EventSourceRead,
    EventSourceUpdate,
    LockedTriggerCount,
    ManagedSnsSettingsRead,
    TriggerBindingCreate,
    TriggerBindingRead,
    TriggerBindingUpdate,
    TriggerConfigRead,
    TriggerCreate,
    TriggerKindCount,
    TriggerListResponse,
    TriggerOrderBy,
    TriggerRead,
    TriggerSortDirection,
    TriggerUpdate,
    WorkflowBindingTarget,
)
from tracecat.triggers.start import WorkflowPublishState, workflow_publish_states
from tracecat.triggers.types import (
    KNOWN_TARGET_TYPES,
    TARGETS_ENTITLEMENT_BY_TRIGGER_KIND,
    TargetsChange,
    event_source_endpoint_url,
)

_UQ_ENDPOINT_TOKEN = "uq_event_source_endpoint_token"
_UQ_SNS_TOPIC = "uq_event_source_aws_sns_topic"
_UQ_BINDING_WORKFLOW = "uq_trigger_binding_trigger_id_workflow_id"
_UQ_BINDING_AGENT = "uq_trigger_binding_trigger_id_agent_preset_id"
_FK_OBJECT_STORAGE_SOURCE = (
    "fk_object_storage_trigger_source_id_workspace_id_event_source"
)

# Kinds whose writes can join a caller's transaction (``commit=False``):
# their handlers write only rows, and their binding hooks do nothing.
_CALLER_COMMIT_KINDS = frozenset({TriggerKind.OBJECT_STORAGE, TriggerKind.TABLE})

# Derived from the registered handlers so each kind owns its fixed-target
# message in ``handlers/<kind>.py``, while binding-hook tests can override
# this mapping on the service module.
_FIXED_TARGET_BY_KIND: dict[TriggerKind, str] = {
    kind: handler.fixed_target_message
    for kind, handler in TRIGGER_HANDLERS.items()
    if handler.fixed_target_message is not None
}


# ----- Per-kind mapping between API configs and stored columns -----


def _source_config(source: EventSource) -> EventSourceConfigRead:
    match EventSourceKind(source.kind):
        case EventSourceKind.AWS_SNS:
            return AwsSnsSourceConfig.model_validate(
                {**source.config, "kind": source.kind}
            )
        case EventSourceKind.AWS_SNS_MANAGED:
            return AwsSnsManagedSourceConfigRead.model_validate(
                {**source.config, "kind": source.kind}
            )


def _source_identity(
    source_config: EventSourceConfig | EventSourceConfigRead,
) -> tuple[str, ...]:
    """What identifies where a source's events come from."""
    if isinstance(source_config, AwsSnsSourceConfig):
        return (source_config.topic_arn,)
    return (
        source_config.bucket,
        source_config.aws_account_id,
        source_config.region,
    )


def _source_input_equal(
    new_config: EventSourceConfig, current: EventSourceConfigRead
) -> bool:
    """Whether ``new_config`` matches the mutable input fields of ``current``."""
    match (new_config, current):
        case (AwsSnsSourceConfig(), AwsSnsSourceConfig()):
            return new_config == current
        case (AwsSnsManagedSourceConfig(), AwsSnsManagedSourceConfigRead()):
            return (
                new_config.bucket == current.bucket
                and new_config.aws_account_id == current.aws_account_id
                and new_config.region == current.region
            )
        case _:
            return False


def _initial_provisioning_status(kind: EventSourceKind) -> ProvisioningStatus:
    """Starting provisioning state when a source of ``kind`` is created."""
    match kind:
        case EventSourceKind.AWS_SNS:
            return ProvisioningStatus.READY
        case EventSourceKind.AWS_SNS_MANAGED:
            return ProvisioningStatus.PENDING


def _requires_async_teardown(kind: EventSourceKind) -> bool:
    """Whether deleting a source of ``kind`` requires async external teardown.

    Bring-your-own sources (``aws_sns``) own no platform resources and are
    hard-deleted immediately. Platform-managed source kinds return ``True`` so
    ``delete_event_source`` marks them ``deleting`` + ``deleted_at`` for the
    background reconciler.
    """
    match kind:
        case EventSourceKind.AWS_SNS:
            return False
        case EventSourceKind.AWS_SNS_MANAGED:
            return True


def _require_managed_sns_enabled() -> None:
    if not config.TRACECAT__MANAGED_SNS_ENABLED:
        raise TriggerError(
            TriggerErrorCode.INVALID,
            "Managed SNS event sources are not enabled on this deployment.",
        )


def _require_managed_sns_region_allowed(region: str) -> None:
    allowed = config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS
    if region in allowed:
        return
    if not allowed:
        raise TriggerError(
            TriggerErrorCode.INVALID,
            f"Region {region!r} is not allowed for managed SNS event sources."
            " No regions are enabled on this deployment.",
        )
    allowed_display = ", ".join(allowed)
    raise TriggerError(
        TriggerErrorCode.INVALID,
        f"Region {region!r} is not allowed for managed SNS event sources."
        f" Allowed regions: {allowed_display}.",
    )


def _bound_triggers_conflict(count: int) -> TriggerError:
    noun = "trigger" if count == 1 else "triggers"
    verb = "uses" if count == 1 else "use"
    return TriggerError(
        TriggerErrorCode.CONFLICT,
        f"Cannot delete this event source while {count} {noun} {verb} it."
        " Delete or repoint those triggers first.",
    )


def _stored_source_config(config: EventSourceConfig) -> dict[str, Any]:
    """The ``event_source.config`` JSON: unset optional fields are left out,
    so a source without a pin stores what it did before pins existed."""
    return config.model_dump(mode="json", exclude={"kind"}, exclude_none=True)


def managed_sns_settings() -> ManagedSnsSettingsRead:
    """Whether this deployment can create managed SNS sources, and where."""
    return ManagedSnsSettingsRead(
        enabled=config.TRACECAT__MANAGED_SNS_ENABLED,
        allowed_regions=list(config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS),
    )


def read_event_source(source: EventSource, role: Role) -> EventSourceRead:
    """Build the API view of a source.

    The endpoint URL, the subscription ref, and provisioning errors go only to
    callers who may change the source: anyone holding the URL can reach the
    ingest endpoint (it is never rotated), an SNS subscription ARN is enough to
    unsubscribe a subscription confirmed without authentication, and
    provisioning errors may carry operational details.
    """
    kind = EventSourceKind(source.kind)
    can_manage = has_scope(role.scopes or frozenset(), "trigger:update")
    return EventSourceRead(
        id=source.id,
        kind=kind,
        name=source.name,
        config=_source_config(source),
        status=TriggerStatus(source.status),
        provisioning_status=ProvisioningStatus(source.provisioning_status),
        provisioning_error=source.provisioning_error if can_manage else None,
        subscription_status=SubscriptionStatus(source.subscription_status),
        subscription_ref=source.subscription_ref if can_manage else None,
        endpoint_url=(
            event_source_endpoint_url(kind, source.endpoint_token)
            if can_manage and kind == EventSourceKind.AWS_SNS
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
            EventSource.workspace_id == self.workspace_id,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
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

    async def get_event_source(
        self, source_id: uuid.UUID, *, for_update: bool = False
    ) -> EventSource:
        """Get a source of the workspace.

        Raises:
            TriggerError: ``not_found`` if the workspace has no such source.
        """
        stmt = select(EventSource).where(
            EventSource.workspace_id == self.workspace_id,
            EventSource.id == source_id,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
        )
        if for_update:
            stmt = stmt.with_for_update()
        source = await self.session.scalar(stmt)
        if source is None:
            raise _not_found("Event source")
        return source

    @audit_log(resource_type="event_source", action="create")
    async def create_event_source(
        self, params: EventSourceCreate, *, commit: bool = True
    ) -> EventSource:
        """Create a source with a new endpoint token.

        With ``commit=False`` it flushes and leaves the commit, or the
        rollback, to the caller. A managed source then starts provisioning
        once the caller commits, as the reconciler picks up pending rows.

        Raises:
            TriggerError: ``invalid`` if managed SNS is disabled or the region
                is not allowed; ``conflict`` if the workspace already has a
                source for the same feed (for ``aws_sns``, the same topic) or
                is at its managed SNS source cap.
        """
        if isinstance(params.config, AwsSnsManagedSourceConfig):
            _require_managed_sns_enabled()
            _require_managed_sns_region_allowed(params.config.region)
            # Serialize managed creates against each other and against
            # delete_workspace so concurrent requests cannot race past the cap.
            await self._lock_config()
            managed_count = (
                await self.session.scalar(
                    with_deleted(
                        select(func.count())
                        .select_from(EventSource)
                        .where(
                            EventSource.workspace_id == self.workspace_id,
                            EventSource.kind == EventSourceKind.AWS_SNS_MANAGED.value,
                        )
                    )
                )
                or 0
            )
            cap = config.TRACECAT__MANAGED_SNS_MAX_SOURCES_PER_WORKSPACE
            if managed_count >= cap:
                raise TriggerError(
                    TriggerErrorCode.CONFLICT,
                    f"This workspace has reached the limit of {cap} managed SNS"
                    " event sources. Delete an unused source before creating"
                    " another.",
                )
        source = EventSource(
            workspace_id=self.workspace_id,
            kind=params.config.kind.value,
            name=params.name,
            config=_stored_source_config(params.config),
            status=params.status.value,
            provisioning_status=_initial_provisioning_status(params.config.kind).value,
            subscription_status=SubscriptionStatus.PENDING.value,
            # 256 random bits. The token routes ingest and is never rotated,
            # since the customer's subscription is bound to the URL.
            endpoint_token=secrets.token_urlsafe(32),
        )
        self.session.add(source)
        await self._commit_source(commit=commit)
        await self.session.refresh(source)
        return source

    @audit_log(
        resource_type="event_source", action="update", resource_id_attr="source_id"
    )
    async def update_event_source(
        self,
        source_id: uuid.UUID,
        params: EventSourceUpdate,
        *,
        commit: bool = True,
    ) -> EventSource:
        """Rename a source, change its feed, or take it online or offline.

        ``commit=False`` works as in ``create_event_source``.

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
        source = await self.get_event_source(source_id, for_update=True)
        current = _source_config(source)
        moves_feed = params.config is not None and _source_identity(
            params.config
        ) != _source_identity(current)
        # Clearing or changing a pin changes which events reach the online
        # triggers, as a new feed does, but the subscription stays.
        changes_events = params.config is not None and not _source_input_equal(
            params.config, current
        )
        if _makes_live(source.status, params.status, changed=changes_events):
            await self._check_can_run_bound(
                select(Trigger.id).where(
                    Trigger.workspace_id == self.workspace_id,
                    Trigger.status == TriggerStatus.ONLINE.value,
                    _source_filter(source.id),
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
            if isinstance(params.config, AwsSnsManagedSourceConfig) and isinstance(
                current, AwsSnsManagedSourceConfigRead
            ):
                if params.config.region != current.region:
                    raise TriggerError(
                        TriggerErrorCode.INVALID,
                        "A managed SNS source's region cannot change."
                        " Create a new event source in the target region instead.",
                    )
                retrying_failed = (
                    source.provisioning_status == ProvisioningStatus.FAILED.value
                )
                if changes_events or retrying_failed:
                    _require_managed_sns_enabled()
                    if current.topic_arn is None:
                        _require_managed_sns_region_allowed(params.config.region)
                    source.provisioning_status = ProvisioningStatus.PENDING.value
                    source.provisioning_error = None
                stored = _stored_source_config(params.config)
                if current.topic_arn is not None:
                    stored["topic_arn"] = current.topic_arn
                source.config = stored
            else:
                if moves_feed:
                    source.subscription_status = SubscriptionStatus.PENDING.value
                    source.subscription_ref = None
                source.config = _stored_source_config(params.config)
        await self._commit_source(commit=commit)
        await self.session.refresh(source)
        return source

    @audit_log(
        resource_type="event_source", action="delete", resource_id_attr="source_id"
    )
    async def delete_event_source(self, source_id: uuid.UUID) -> None:
        """Delete an event source and discard its queued and stopped outbox rows.

        Refused while any trigger references the source. Clears every
        ``event_outbox`` row for the source (both queued rows with
        ``next_attempt_at IS NOT NULL`` and stopped rows with
        ``next_attempt_at IS NULL``) in the same transaction. Bring-your-own
        sources are hard-deleted immediately; managed kinds with external
        resources transition to ``deleting`` with ``deleted_at`` set for
        asynchronous teardown.

        Raises:
            TriggerError: ``not_found`` if the workspace has no such live
                source, or ``conflict`` if one or more triggers still use it.
        """
        await self._lock_config()
        source = await self.session.scalar(
            select(EventSource)
            .where(
                EventSource.workspace_id == self.workspace_id,
                EventSource.id == source_id,
                EventSource.deleted_at.is_(None),
                EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
            )
            .with_for_update()
        )
        if source is None:
            raise _not_found("Event source")
        bound_count = (
            await self.session.scalar(
                select(func.count())
                .select_from(Trigger)
                .where(
                    Trigger.workspace_id == self.workspace_id,
                    _source_filter(source.id),
                )
            )
            or 0
        )
        if bound_count > 0:
            raise _bound_triggers_conflict(bound_count)

        # Clear all outbox rows for this source (both queued and stopped) in
        # the same transaction so neither immediate delete nor async teardown
        # leaves stale events behind.
        await self.session.execute(
            delete(EventOutbox).where(
                EventOutbox.workspace_id == self.workspace_id,
                EventOutbox.source_id == source.id,
            )
        )
        if _requires_async_teardown(EventSourceKind(source.kind)):
            source.status = TriggerStatus.OFFLINE.value
            source.provisioning_status = ProvisioningStatus.DELETING.value
            source.provisioning_error = None
            source.deleted_at = datetime.now(UTC)
        else:
            await self.session.delete(source)
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            if is_foreign_key_violation(e, _FK_OBJECT_STORAGE_SOURCE):
                raise TriggerError(
                    TriggerErrorCode.CONFLICT,
                    "Cannot delete this event source while triggers still use it."
                    " Delete or repoint those triggers first.",
                ) from e
            raise

    async def _commit_source(self, *, commit: bool = True) -> None:
        """Commit a source write, or only flush it when the caller commits."""
        try:
            if commit:
                await self.session.commit()
            else:
                await self.session.flush()
        except IntegrityError as e:
            if commit:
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
        tabs stay put while filtering. Besides the page itself, one query reads
        the page's bindings (plus at most one batched query to validate
        published workflow definitions), one per kind reads settings, one
        counts kinds, and one counts locked kinds when there are any.
        """
        readable: list[str] = []
        locked: dict[str, Entitlement] = {}
        for each in TriggerKind:
            entitlement = get_handler(each).entitlement
            if entitlement is not None and not await self.has_entitlement(entitlement):
                locked[each.value] = entitlement
            elif await self._can_read(each):
                readable.append(each.value)
        filters: list[ColumnElement[bool]] = [Trigger.workspace_id == self.workspace_id]
        if kind is not None:
            filters.append(Trigger.kind == kind.value)
        if source_id is not None:
            filters.append(_source_filter(source_id))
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
                (``TriggerHandler.read_scope``).
            TriggerError: ``not_found`` if the workspace has no such trigger.
        """
        trigger = await self._get_trigger_row(trigger_id)
        await self._check_kind_readable(TriggerKind(trigger.kind))
        (item,) = await self._read_triggers([trigger])
        return item

    async def get_trigger_origin(self, trigger_id: uuid.UUID) -> TriggerRunOrigin:
        """Resolve a trigger's display identity for a run or session origin.

        Checks the trigger kind's entitlement and read scope for both built-in
        kinds and installed trigger extension kinds. A live row whose kind is
        not installed returns without a name and with ``deleted=False``; only
        a missing row sets ``deleted=True``.

        Raises:
            EntitlementRequired: If the plan lacks the kind's feature.
            ScopeDeniedError: Without the kind's read scope.
        """
        row = (
            (
                await self.session.execute(
                    select(Trigger.name, Trigger.kind).where(
                        Trigger.workspace_id == self.workspace_id,
                        Trigger.id == trigger_id,
                    )
                )
            )
            .tuples()
            .one_or_none()
        )
        if row is None:
            return TriggerRunOrigin(trigger_id=trigger_id, deleted=True)
        name, raw_kind = row
        if raw_kind in KNOWN_TRIGGER_KINDS:
            kind = TriggerKind(raw_kind)
            await self._check_kind_readable(kind)
            return TriggerRunOrigin(
                trigger_id=trigger_id, name=name, kind=kind, deleted=False
            )
        ext_access = extension_kind_read_access(raw_kind)
        if ext_access is None:
            return TriggerRunOrigin(trigger_id=trigger_id, deleted=False)
        if ext_access.entitlement is not None:
            await self.require_entitlement(ext_access.entitlement)
        if ext_access.read_scope is not None:
            check_scopes(self.role, ext_access.read_scope)
        return TriggerRunOrigin(
            trigger_id=trigger_id,
            name=name,
            kind=ext_access.kind,
            deleted=False,
        )

    @audit_log(resource_type="trigger", action="create")
    async def create_trigger(
        self, params: TriggerCreate, *, commit: bool = True
    ) -> Trigger:
        """Create a trigger and its kind's settings in one transaction.

        Delegates kind-specific creation to ``get_handler(params.config.kind)``.
        With ``commit=False`` (``object_storage`` and ``table`` only) it flushes
        and leaves the commit, or the rollback, to the caller.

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
        kind = params.config.kind
        _check_caller_commit(kind, commit)
        await self._check_kind_readable(kind)
        return await get_handler(kind).create(
            self._handler_context(commit=commit), params
        )

    @audit_log(resource_type="trigger", action="update", resource_id_attr="trigger_id")
    async def update_trigger(
        self, trigger_id: uuid.UUID, params: TriggerUpdate, *, commit: bool = True
    ) -> Trigger:
        """Rename a trigger, replace its config, or take it online or offline.

        Turning a trigger online, or changing which events an online trigger
        matches, needs the right to run its online bindings' targets, as
        making a binding live does. Kind-specific persistence is delegated to
        ``get_handler(kind)``. ``commit=False`` works as in ``create_trigger``.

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
        kind = TriggerKind(trigger.kind)
        _check_caller_commit(kind, commit)
        await self._check_kind_readable(kind)
        if params.config is not None and params.config.kind != trigger.kind:
            raise TriggerError(
                TriggerErrorCode.INVALID, "A trigger's kind cannot change"
            )
        if _makes_live(
            trigger.status, params.status, changed=params.config is not None
        ):
            await self._check_can_run_bound(
                [trigger.id],
                builtin_targets_only=kind
                in (TriggerKind.CASE_TRIGGER, TriggerKind.SCHEDULE),
            )
        try:
            return await get_handler(kind).update(
                self._handler_context(commit=commit), trigger, params
            )
        except BaseException:
            if commit:
                await self.session.rollback()
            raise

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
        kind = TriggerKind(trigger.kind)
        await self._check_kind_entitled(kind)
        await get_handler(kind).delete(self._handler_context(), trigger)

    async def _read_configs(
        self, triggers: Sequence[Trigger]
    ) -> dict[uuid.UUID, TriggerConfigRead]:
        """Read the settings of ``triggers``: one query per kind present."""
        ids_by_kind: defaultdict[TriggerKind, list[uuid.UUID]] = defaultdict(list)
        for trigger in triggers:
            ids_by_kind[TriggerKind(trigger.kind)].append(trigger.id)
        ctx = self._handler_context()
        configs: dict[uuid.UUID, TriggerConfigRead] = {}
        for kind, trigger_ids in ids_by_kind.items():
            configs.update(await get_handler(kind).read_configs(ctx, trigger_ids))
        return configs

    # ----- Bindings -----

    @audit_log(resource_type="trigger_binding", action="create")
    async def create_binding(
        self,
        trigger_id: uuid.UUID,
        params: TriggerBindingCreate,
        *,
        commit: bool = True,
    ) -> TriggerBinding:
        """Bind a trigger to a workflow or agent preset of this workspace.

        ``commit=False`` works as in ``create_trigger``.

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
        _check_caller_commit(TriggerKind(trigger.kind), commit)
        await self._check_bindings_editable(trigger, makes_live=True)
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
            if commit:
                await self.session.rollback()
            if is_unique_violation(e, _UQ_BINDING_WORKFLOW, _UQ_BINDING_AGENT):
                raise TriggerError(
                    TriggerErrorCode.CONFLICT,
                    "The trigger is already bound to that target",
                ) from e
            raise
        await self._commit_targets_change(
            trigger, binding, BindingChange.CREATED, makes_live=True, commit=commit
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
        *,
        commit: bool = True,
    ) -> TriggerBinding:
        """Take a binding online or offline, or change an agent's instruction.

        ``commit=False`` works as in ``create_trigger``.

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
        _check_caller_commit(TriggerKind(trigger.kind), commit)
        makes_live = (
            params.status == TriggerStatus.ONLINE or params.instruction is not None
        )
        await self._check_bindings_editable(
            trigger, binding=binding, makes_live=makes_live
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
            trigger,
            binding,
            BindingChange.UPDATED,
            makes_live=makes_live,
            commit=commit,
        )
        await self.session.refresh(binding)
        return binding

    @audit_log(
        resource_type="trigger_binding", action="delete", resource_id_attr="binding_id"
    )
    async def delete_binding(
        self, trigger_id: uuid.UUID, binding_id: uuid.UUID, *, commit: bool = True
    ) -> None:
        """Delete one binding of a trigger.

        ``commit=False`` works as in ``create_trigger``.

        Raises:
            EntitlementRequired: If the plan lacks the trigger kind's feature.
            TriggerError: ``not_found`` if the trigger has no such binding,
                ``invalid`` for a ``schedule``, ``webhook`` or ``case_trigger``
                trigger, whose one target is fixed.
        """
        await self._lock_config()
        binding = await self._get_binding_row(trigger_id, binding_id)
        trigger = await self._get_trigger_row(trigger_id)
        _check_caller_commit(TriggerKind(trigger.kind), commit)
        await self._check_bindings_editable(trigger, binding=binding, makes_live=False)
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
            trigger, binding, BindingChange.DELETED, makes_live=False, commit=commit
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
        commit: bool = True,
    ) -> None:
        """Run the targets changed hooks on a written binding, then commit.

        A hook that raises refuses the change: it is rolled back. With
        ``commit=False`` the caller commits or rolls back.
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
            if commit:
                await self.session.commit()
        except BaseException:
            if commit:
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

        See ``sync_schedule_action``: switching to the starter happens now and
        refuses the change if it fails; switching back happens after commit.
        """
        del change
        await sync_schedule_action(self._handler_context(), trigger)

    async def _webhook_targets_changed(
        self, trigger: Trigger, change: TargetsChange
    ) -> None:
        """Hold a webhook's targets to its wait mode.

        With wait mode on, a webhook starts its own workflow only, so putting
        any target to work is refused (``check_targets_change``).
        """
        if change.makes_live:
            await check_webhook_targets_change(self.session, self.workspace_id, trigger)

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
        return await get_handler(TriggerKind(trigger.kind)).own_workflow_id(
            self._handler_context(), trigger
        )

    # ----- Helpers -----

    def _handler_context(self, *, commit: bool = True) -> HandlerContext:
        return HandlerContext(
            session=self.session,
            role=self.role,
            workspace_id=self.workspace_id,
            commit=commit,
        )

    async def _can_read(self, kind: TriggerKind) -> bool:
        """Whether the caller may read triggers of ``kind`` at all.

        A kind needs its plan feature and its read scope
        (``TriggerHandler.read_scope``): a schedule's settings, inputs
        included, are as private as on ``/schedules``, and a webhook's URL as
        on the workflow page.
        """
        handler = get_handler(kind)
        if handler.entitlement is not None and not await self.has_entitlement(
            handler.entitlement
        ):
            return False
        if handler.read_scope is not None:
            return has_scope(self.role.scopes or frozenset(), handler.read_scope)
        return True

    async def _check_kind_readable(self, kind: TriggerKind) -> None:
        """Require the kind's plan feature and its read scope, if any.

        Raises:
            EntitlementRequired: If the organization lacks the feature (403).
            ScopeDeniedError: Without the kind's ``read_scope``.
        """
        await self._check_kind_entitled(kind)
        if (scope := get_handler(kind).read_scope) is not None:
            check_scopes(self.role, scope)

    async def _check_kind_entitled(self, kind: TriggerKind) -> None:
        """Require the plan feature of a trigger kind, if it has one.

        Raises:
            EntitlementRequired: If the organization lacks it (403).
        """
        entitlement = get_handler(kind).entitlement
        if entitlement is not None and not await self.has_entitlement(entitlement):
            raise EntitlementRequired(entitlement.value)

    async def _check_bindings_editable(
        self,
        trigger: Trigger,
        *,
        binding: TriggerBinding | None = None,
        makes_live: bool,
    ) -> None:
        """Refuse binding changes the trigger's kind cannot honour.

        A kind with ``targets_locked_message`` keeps today's refusal for an
        organization without ``trigger_targets``. The one change it still
        allows is taking offline or removing a target the trigger kept from
        when the organization had it (decision 2a), never the own workflow's.
        """
        kind = TriggerKind(trigger.kind)
        await self._check_kind_entitled(kind)
        if (fixed := _FIXED_TARGET_BY_KIND.get(kind)) is not None:
            raise TriggerError(TriggerErrorCode.INVALID, fixed)
        locked = get_handler(kind).targets_locked_message
        if locked is None or await self.has_entitlement(
            TARGETS_ENTITLEMENT_BY_TRIGGER_KIND[kind]
        ):
            return
        leftover = (
            binding is not None
            and not makes_live
            and not (
                binding.target_type == TriggerTargetType.WORKFLOW
                and binding.workflow_id == await self._own_workflow_id(trigger)
            )
        )
        if not leftover:
            raise TriggerError(TriggerErrorCode.INVALID, locked)

    async def _lock_config(self) -> None:
        """Serialize this workspace's trigger config writes until commit.

        Whether a write needs the execute scope depends on the state of the
        source, trigger and bindings behind it. Every write that checks or
        changes that state takes this lock before reading, so the check never
        runs against a state another request is about to change.
        """
        await lock_trigger_config(self.session, self.workspace_id)

    async def _check_can_run_bound(
        self,
        trigger_ids: Select[Any] | Sequence[uuid.UUID],
        *,
        builtin_targets_only: bool = False,
    ) -> None:
        """Require the right to run every target online-bound to these triggers.

        Unless ``builtin_targets_only`` is set, also follows each online
        binding's ``target_trigger_id`` one level and requires the execute
        scopes of that trigger's online bindings, ignoring that trigger's own
        status.
        """
        stmt = select(
            TriggerBinding.target_type, TriggerBinding.target_trigger_id
        ).where(
            TriggerBinding.workspace_id == self.workspace_id,
            TriggerBinding.trigger_id.in_(trigger_ids),
            TriggerBinding.status == TriggerStatus.ONLINE.value,
        )
        if builtin_targets_only:
            stmt = stmt.where(TriggerBinding.target_type.in_(KNOWN_TARGET_TYPES))
        rows = (await self.session.execute(stmt.distinct())).tuples().all()
        target_types = {target_type for target_type, _ in rows}
        if not builtin_targets_only:
            chained_trigger_ids = {
                target_trigger_id
                for _, target_trigger_id in rows
                if target_trigger_id is not None
            }
            if chained_trigger_ids:
                chained_types = await self.session.scalars(
                    select(TriggerBinding.target_type)
                    .where(
                        TriggerBinding.workspace_id == self.workspace_id,
                        TriggerBinding.trigger_id.in_(chained_trigger_ids),
                        TriggerBinding.status == TriggerStatus.ONLINE.value,
                    )
                    .distinct()
                )
                target_types.update(chained_types)
        for target_type in sorted(target_types):
            if (scope := execute_scope_for(target_type)) is not None:
                check_scopes(self.role, scope)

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
            # A soft-deleted preset still names its binding so the UI and MCP
            # can show which target cannot start.
            with_deleted(
                statement.order_by(
                    TriggerBinding.created_at, TriggerBinding.surrogate_id
                )
            )
        )
        rows = list(result.tuples().all())
        published_ids = {
            target_id
            for binding, target_id, _, workflow_row_id, workflow_version, _, _ in rows
            if binding.target_type == TriggerTargetType.WORKFLOW.value
            and workflow_row_id is not None
            and workflow_version is not None
        }
        publish_states = await workflow_publish_states(
            self.session, self.workspace_id, published_ids
        )
        items: list[TriggerBindingRead] = []
        for (
            binding,
            target_id,
            target_name,
            workflow_row_id,
            workflow_version,
            preset_row_id,
            preset_deleted_at,
        ) in rows:
            target_type = TriggerTargetType(binding.target_type)
            health, health_reason = _binding_health(
                target_type,
                workflow_exists=workflow_row_id is not None,
                workflow_version=workflow_version,
                publish_state=publish_states.get(target_id),
                preset_exists=preset_row_id is not None,
                preset_deleted_at=preset_deleted_at,
            )
            fallback_name = (
                "Deleted workflow"
                if target_type is TriggerTargetType.WORKFLOW
                else "Deleted agent preset"
            )
            items.append(
                TriggerBindingRead(
                    id=binding.id,
                    trigger_id=binding.trigger_id,
                    target_type=target_type,
                    target_id=target_id,
                    target_name=(
                        target_name if target_name is not None else fallback_name
                    ),
                    instruction=binding.instruction,
                    status=TriggerStatus(binding.status),
                    health=health,
                    health_reason=health_reason,
                    created_at=binding.created_at,
                    updated_at=binding.updated_at,
                )
            )
        return items

    async def _get_trigger_row(self, trigger_id: uuid.UUID) -> Trigger:
        """Get a trigger row of a kind this version knows."""
        return await _get_trigger_row(self._handler_context(), trigger_id)

    async def _get_binding_row(
        self, trigger_id: uuid.UUID, binding_id: uuid.UUID
    ) -> TriggerBinding:
        binding = await self.session.scalar(
            select(TriggerBinding).where(
                TriggerBinding.workspace_id == self.workspace_id,
                TriggerBinding.trigger_id == trigger_id,
                TriggerBinding.id == binding_id,
                TriggerBinding.target_type.in_(KNOWN_TARGET_TYPES),
            )
        )
        if binding is None:
            raise _not_found("Binding")
        return binding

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


def _source_filter(source_id: uuid.UUID) -> ColumnElement[bool]:
    """Predicate matching any trigger whose handler reads from ``source_id``."""
    clauses = [
        clause
        for handler in TRIGGER_HANDLERS.values()
        if (clause := handler.source_filter(source_id)) is not None
    ]
    if not clauses:
        return false()
    if len(clauses) == 1:
        return clauses[0]
    return or_(*clauses)


def _check_caller_commit(kind: TriggerKind, commit: bool) -> None:
    """Refuse ``commit=False`` for kinds whose writes reach outside the database.

    A schedule's writes change its Temporal schedule, so they cannot wait on a
    caller's commit.
    """
    if not commit and kind not in _CALLER_COMMIT_KINDS:
        raise ValueError(f"{kind.value!r} triggers always commit their own writes")


def _makes_live(
    current: str, requested: TriggerStatus | None, *, changed: bool
) -> bool:
    """Whether an update turns a row on, or changes what an online row matches."""
    will_be_online = (requested or TriggerStatus(current)) == TriggerStatus.ONLINE
    turned_on = requested == TriggerStatus.ONLINE and current != TriggerStatus.ONLINE
    return will_be_online and (turned_on or changed)


def _check_can_receive(role: Role, kind: TriggerKind) -> None:
    """A live binding hands every event to its target, where the caller can
    read it, so it needs the scope that reads the kind's events and settings
    (``TriggerHandler.read_scope``): ``table:read`` for the rows a ``table``
    trigger delivers. A kind whose events carry more than its settings also
    names ``TriggerHandler.receive_scope``: ``case:read`` for case events."""
    handler = get_handler(kind)
    if (scope := handler.read_scope) is not None:
        check_scopes(role, scope)
    if (scope := handler.receive_scope) is not None:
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


def _binding_health(
    target_type: TriggerTargetType,
    *,
    workflow_exists: bool,
    workflow_version: int | None,
    publish_state: WorkflowPublishState | None,
    preset_exists: bool,
    preset_deleted_at: datetime | None,
) -> tuple[TriggerBindingHealth, str | None]:
    """Compute whether a binding's target can start and a plain-language reason."""
    if target_type is TriggerTargetType.WORKFLOW:
        if not workflow_exists:
            return (TriggerBindingHealth.CANNOT_START, "The workflow was deleted.")
        if workflow_version is None:
            return (
                TriggerBindingHealth.CANNOT_START,
                "This workflow has not been published yet. Publish it before"
                " events can start it.",
            )
        if publish_state is None:
            return (
                TriggerBindingHealth.CANNOT_START,
                "This workflow has no published definition. Publish it before"
                " events can start it.",
            )
        if publish_state is WorkflowPublishState.INVALID:
            return (
                TriggerBindingHealth.CANNOT_START,
                "This workflow's published definition is invalid. Fix and"
                " republish it.",
            )
        return (TriggerBindingHealth.OK, None)
    if not preset_exists or preset_deleted_at is not None:
        return (TriggerBindingHealth.CANNOT_START, "The agent preset was deleted.")
    return (TriggerBindingHealth.OK, None)


def select_bindings() -> Select[Any]:
    """Select bindings with their target's ID, display name, and live state.

    Only built-in target types: a trigger extension's bindings are its own.
    """
    return (
        select(
            TriggerBinding,
            func.coalesce(TriggerBinding.workflow_id, TriggerBinding.agent_preset_id),
            func.coalesce(Workflow.title, AgentPreset.name),
            Workflow.id,
            Workflow.version,
            AgentPreset.id,
            AgentPreset.deleted_at,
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
        .where(TriggerBinding.target_type.in_(KNOWN_TARGET_TYPES))
    )
