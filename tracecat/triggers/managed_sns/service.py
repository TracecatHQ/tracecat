"""Provisioning, teardown, and DB-driven reconciliation for managed SNS sources.

Every topic name is deterministic from the event source ID (``<prefix><id.hex>``),
so ``CreateTopic`` is idempotent across crashes and retries. Source rows are
never removed before their AWS SNS topic is torn down: ``delete_event_source``
soft-deletes managed rows into ``deleting`` and teardown removes the row only
after ``Unsubscribe`` and ``DeleteTopic`` succeed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select, update

from tracecat import config
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import lock_trigger_config
from tracecat.db.models import EventSource
from tracecat.db.soft_delete import with_deleted
from tracecat.logger import logger
from tracecat.triggers.enums import (
    EventSourceKind,
    ProvisioningStatus,
    SubscriptionStatus,
)
from tracecat.triggers.ingest.aws_sns.types import SnsTopic
from tracecat.triggers.managed_sns.client import (
    ManagedSnsClient,
    ManagedSnsClientError,
    SnsSubscription,
)
from tracecat.triggers.managed_sns.policy import (
    MANAGED_SNS_DELIVERY_POLICY,
    TOPIC_ARN_KEY,
    ManagedSnsReconcileSummary,
    ProvisionOutcome,
    ReconcileReadyOutcome,
    TeardownOutcome,
    build_managed_topic_policy,
    format_provisioning_error,
    is_managed_topic_arn,
    managed_topic_name,
    managed_topic_tags,
    policies_match,
    serialize_managed_topic_policy,
)
from tracecat.triggers.schemas import AwsSnsManagedSourceConfigRead
from tracecat.triggers.types import event_source_endpoint_url

DEFAULT_WORK_BATCH_SIZE = 50
DEFAULT_CONVERGE_BATCH_SIZE = 100
DEFAULT_RETRY_BACKOFF = timedelta(seconds=30)
_MISSING_DELETE_MAX_ATTEMPTS = 3
_MISSING_DELETE_INITIAL_DELAY_SECONDS = 0.5
type _PersistTopicState = Literal["live", "deleting", "missing"]


def _find_matching_subscription(
    subscriptions: list[SnsSubscription], *, endpoint_url: str
) -> SnsSubscription | None:
    """Find a confirmed or pending HTTPS subscription for ``endpoint_url``."""
    pending_match: SnsSubscription | None = None
    for sub in subscriptions:
        if sub.protocol.lower() != "https" or sub.endpoint != endpoint_url:
            continue
        if sub.subscription_arn.startswith("arn:"):
            return sub
        if pending_match is None:
            pending_match = sub
    return pending_match


def _is_confirmed_arn(subscription_arn: str) -> bool:
    return subscription_arn.startswith("arn:")


def _map_provision_to_ready(outcome: ProvisionOutcome) -> ReconcileReadyOutcome:
    match outcome:
        case ProvisionOutcome.PROVISIONED:
            return ReconcileReadyOutcome.REPAIRED
        case ProvisionOutcome.FAILED:
            return ReconcileReadyOutcome.FAILED
        case ProvisionOutcome.RETRYING:
            return ReconcileReadyOutcome.RETRYING
        case ProvisionOutcome.SKIPPED:
            return ReconcileReadyOutcome.SKIPPED


class ManagedSnsProvisioner:
    """Provision, tear down, and reconcile platform-owned SNS topics from DB state."""

    def __init__(
        self,
        client: ManagedSnsClient,
        *,
        heartbeat: Callable[[], None] | None = None,
        work_batch_size: int = DEFAULT_WORK_BATCH_SIZE,
        converge_batch_size: int = DEFAULT_CONVERGE_BATCH_SIZE,
        retry_backoff: timedelta = DEFAULT_RETRY_BACKOFF,
        missing_delete_delay_seconds: float = _MISSING_DELETE_INITIAL_DELAY_SECONDS,
    ) -> None:
        self.client = client
        self._heartbeat = heartbeat
        self.work_batch_size = work_batch_size
        self.converge_batch_size = converge_batch_size
        self.retry_backoff = retry_backoff
        self._missing_delete_delay_seconds = missing_delete_delay_seconds
        self._throttled_in_batch = False

    def _beat(self) -> None:
        if self._heartbeat is not None:
            self._heartbeat()

    async def has_pending_work(self) -> bool:
        """Return whether any managed SNS row is ready for immediate work.

        Hits the partial index ``ix_event_source_provisioning_work``. Rows that
        previously recorded an error wait for ``retry_backoff`` so an AWS outage
        cannot spin the worker in a tight loop.
        """
        retry_cutoff = datetime.now(UTC) - self.retry_backoff
        stmt = with_deleted(
            select(EventSource.id)
            .where(
                EventSource.kind == EventSourceKind.AWS_SNS_MANAGED.value,
                EventSource.provisioning_status.in_(
                    (
                        ProvisioningStatus.PENDING.value,
                        ProvisioningStatus.DELETING.value,
                    )
                ),
                or_(
                    EventSource.provisioning_error.is_(None),
                    EventSource.updated_at <= retry_cutoff,
                ),
            )
            .limit(1)
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            return (await session.scalar(stmt)) is not None

    async def reconcile_work_batch(self) -> ManagedSnsReconcileSummary:
        """Process one bounded batch of ``pending`` and ``deleting`` managed sources."""
        retry_cutoff = datetime.now(UTC) - self.retry_backoff
        stmt = with_deleted(
            select(EventSource.id, EventSource.provisioning_status)
            .where(
                EventSource.kind == EventSourceKind.AWS_SNS_MANAGED.value,
                EventSource.provisioning_status.in_(
                    (
                        ProvisioningStatus.PENDING.value,
                        ProvisioningStatus.DELETING.value,
                    )
                ),
                or_(
                    EventSource.provisioning_error.is_(None),
                    EventSource.updated_at <= retry_cutoff,
                ),
            )
            .order_by(EventSource.updated_at.asc())
            .limit(self.work_batch_size)
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            rows = (await session.execute(stmt)).tuples().all()

        self._throttled_in_batch = False
        provisioned = failed = retrying = torn_down = skipped = 0
        for source_id, status_value in rows:
            self._beat()
            if status_value == ProvisioningStatus.DELETING.value:
                match await self.teardown_source(source_id):
                    case TeardownOutcome.TORN_DOWN:
                        torn_down += 1
                    case TeardownOutcome.RETRYING:
                        retrying += 1
                    case TeardownOutcome.SKIPPED:
                        skipped += 1
            else:
                match await self.provision_source(source_id):
                    case ProvisionOutcome.PROVISIONED:
                        provisioned += 1
                    case ProvisionOutcome.FAILED:
                        failed += 1
                    case ProvisionOutcome.RETRYING:
                        retrying += 1
                    case ProvisionOutcome.SKIPPED:
                        skipped += 1
            if self._throttled_in_batch:
                logger.warning(
                    "Stopping managed SNS work batch early after AWS throttling"
                )
                break
        return ManagedSnsReconcileSummary(
            provisioned=provisioned,
            failed=failed,
            retrying=retrying,
            torn_down=torn_down,
            skipped=skipped,
            throttled=self._throttled_in_batch,
        )

    async def reconcile_converge_batch(
        self, *, ready_after_id: uuid.UUID | None = None
    ) -> ManagedSnsReconcileSummary:
        """Converge bounded batches of ``failed`` and ``ready`` managed sources.

        ``ready`` sources are scanned in deterministic ``id`` order using
        ``ready_after_id`` so large deployments cycle through every source
        without mutating ``updated_at`` on healthy rows.
        """
        retry_cutoff = datetime.now(UTC) - self.retry_backoff
        failed_stmt = (
            select(EventSource.id)
            .where(
                EventSource.kind == EventSourceKind.AWS_SNS_MANAGED.value,
                EventSource.deleted_at.is_(None),
                EventSource.provisioning_status == ProvisioningStatus.FAILED.value,
                EventSource.updated_at <= retry_cutoff,
            )
            .order_by(EventSource.updated_at.asc())
            .limit(self.converge_batch_size)
        )
        ready_filters = [
            EventSource.kind == EventSourceKind.AWS_SNS_MANAGED.value,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status == ProvisioningStatus.READY.value,
        ]
        if ready_after_id is not None:
            ready_filters.append(EventSource.id > ready_after_id)
        ready_stmt = (
            select(EventSource.id)
            .where(*ready_filters)
            .order_by(EventSource.id.asc())
            .limit(self.converge_batch_size + 1)
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            failed_ids = list((await session.scalars(failed_stmt)).all())
            fetched_ready_ids = list((await session.scalars(ready_stmt)).all())

        has_more_ready = len(fetched_ready_ids) > self.converge_batch_size
        ready_ids = fetched_ready_ids[: self.converge_batch_size]
        next_ready_cursor = str(ready_ids[-1]) if has_more_ready and ready_ids else None

        self._throttled_in_batch = False
        provisioned = failed = retrying = repaired = skipped = 0
        for source_id in failed_ids:
            self._beat()
            match await self.provision_source(source_id):
                case ProvisionOutcome.PROVISIONED:
                    provisioned += 1
                case ProvisionOutcome.FAILED:
                    failed += 1
                case ProvisionOutcome.RETRYING:
                    retrying += 1
                case ProvisionOutcome.SKIPPED:
                    skipped += 1
            if self._throttled_in_batch:
                logger.warning(
                    "Stopping managed SNS converge batch early after AWS throttling"
                )
                break

        last_completed_ready_id: uuid.UUID | None = None
        if not self._throttled_in_batch:
            for source_id in ready_ids:
                self._beat()
                match await self.reconcile_ready_source(source_id):
                    case ReconcileReadyOutcome.REPAIRED:
                        repaired += 1
                    case ReconcileReadyOutcome.FAILED:
                        failed += 1
                    case ReconcileReadyOutcome.RETRYING:
                        retrying += 1
                    case ReconcileReadyOutcome.SKIPPED:
                        skipped += 1
                    case ReconcileReadyOutcome.OK:
                        pass
                if self._throttled_in_batch:
                    logger.warning(
                        "Stopping managed SNS ready-source batch early after AWS throttling"
                    )
                    break
                last_completed_ready_id = source_id

        if self._throttled_in_batch:
            resume_cursor = (
                str(last_completed_ready_id)
                if last_completed_ready_id is not None
                else (str(ready_after_id) if ready_after_id is not None else None)
            )
        else:
            resume_cursor = next_ready_cursor

        return ManagedSnsReconcileSummary(
            provisioned=provisioned,
            failed=failed,
            retrying=retrying,
            repaired=repaired,
            skipped=skipped,
            next_ready_cursor=resume_cursor,
            throttled=self._throttled_in_batch,
        )

    async def provision_source(self, source_id: uuid.UUID) -> ProvisionOutcome:
        """Create/converge topic, policy, and HTTPS subscription for one source."""
        source = await self._load_source(source_id)
        if (
            source is None
            or source.kind != EventSourceKind.AWS_SNS_MANAGED.value
            or source.deleted_at is not None
            or source.provisioning_status == ProvisioningStatus.DELETING.value
        ):
            return ProvisionOutcome.SKIPPED

        cfg = await self._validate_source_for_provisioning(source)
        if cfg is None:
            return ProvisionOutcome.FAILED

        endpoint_url = event_source_endpoint_url(
            EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
        )
        try:
            topic_arn = await self._ensure_topic(source=source, cfg=cfg)
            if topic_arn is None:
                return ProvisionOutcome.SKIPPED
            topic = await self._apply_policy_with_recreate(
                source=source, cfg=cfg, topic_arn=topic_arn
            )
            if topic is None:
                return ProvisionOutcome.SKIPPED
            confirmed_arn = await self._ensure_https_subscription(
                source=source, cfg=cfg, topic=topic, endpoint_url=endpoint_url
            )
            if confirmed_arn == _SUBSCRIPTION_BLOCKED:
                return ProvisionOutcome.FAILED
        except ManagedSnsClientError as exc:
            if exc.is_throttling:
                self._throttled_in_batch = True
            error_text = format_provisioning_error(exc, region=cfg.region)
            logger.warning(
                "Managed SNS provisioning failed",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                region=cfg.region,
                action=exc.action,
                code=exc.code,
                retryable=exc.retryable,
            )
            await self._record_failure(
                source.id,
                source.workspace_id,
                error_text,
                permanent=not exc.retryable,
                current_status=source.provisioning_status,
            )
            return (
                ProvisionOutcome.RETRYING if exc.retryable else ProvisionOutcome.FAILED
            )

        marked = await self._mark_ready(
            source_id=source.id,
            workspace_id=source.workspace_id,
            cfg=cfg,
            confirmed_subscription_arn=confirmed_arn,
        )
        if not marked:
            return ProvisionOutcome.SKIPPED
        logger.info(
            "Provisioned managed SNS event source",
            source_id=str(source.id),
            workspace_id=str(source.workspace_id),
            region=cfg.region,
            topic_arn=topic.arn,
            subscription_confirmed=confirmed_arn is not None,
        )
        return ProvisionOutcome.PROVISIONED

    async def teardown_source(self, source_id: uuid.UUID) -> TeardownOutcome:
        """Unsubscribe, delete topic, then hard-delete a ``deleting`` source row."""
        source = await self._load_source(source_id)
        if (
            source is None
            or source.kind != EventSourceKind.AWS_SNS_MANAGED.value
            or source.deleted_at is None
            or source.provisioning_status != ProvisioningStatus.DELETING.value
        ):
            return TeardownOutcome.SKIPPED

        raw_topic_arn = source.config.get(TOPIC_ARN_KEY)
        configured_region = source.config.get("region")
        region_hint = (
            configured_region
            if isinstance(configured_region, str) and configured_region
            else "unknown"
        )
        persisted_topic_arn: str | None = (
            raw_topic_arn if isinstance(raw_topic_arn, str) and raw_topic_arn else None
        )
        topic_arn: str | None = persisted_topic_arn
        if (
            topic_arn is None
            and isinstance(configured_region, str)
            and configured_region
        ):
            # Crash recovery: CreateTopic may have succeeded in AWS before the
            # worker crashed prior to persisting topic_arn. Derive the exact
            # deterministic ARN via sts:GetCallerIdentity in the worker's own
            # region (no IAM permission required) and clean up idempotently.
            try:
                self._beat()
                partition, account_id = await self.client.get_caller_identity(
                    fallback_region=configured_region
                )
            except ManagedSnsClientError as exc:
                if exc.is_throttling:
                    self._throttled_in_batch = True
                error_text = format_provisioning_error(exc, region=configured_region)
                logger.warning(
                    "Managed SNS teardown could not resolve caller identity;"
                    " keeping row for retry",
                    source_id=str(source.id),
                    workspace_id=str(source.workspace_id),
                    region=configured_region,
                    action=exc.action,
                    code=exc.code,
                    retryable=exc.retryable,
                )
                await self._record_teardown_error(
                    source.id, source.workspace_id, error_text
                )
                return TeardownOutcome.RETRYING
            topic_arn = (
                f"arn:{partition}:sns:{configured_region}:{account_id}:"
                f"{managed_topic_name(source.id)}"
            )

        if topic_arn is not None:
            expected_region = (
                configured_region
                if isinstance(configured_region, str) and configured_region
                else None
            )
            if not is_managed_topic_arn(
                topic_arn, source_id=source.id, region=expected_region
            ):
                logger.error(
                    "Refusing to tear down SNS topic outside managed prefix",
                    source_id=str(source.id),
                    workspace_id=str(source.workspace_id),
                    topic_arn=topic_arn,
                )
                await self._record_teardown_error(
                    source.id,
                    source.workspace_id,
                    "Refused to delete SNS topic outside the managed topic prefix.",
                )
                return TeardownOutcome.SKIPPED

            topic = SnsTopic.parse(topic_arn)
            region_hint = topic.region
            try:
                self._beat()
                subscriptions = await self.client.list_subscriptions_by_topic(
                    region=topic.region, topic_arn=topic.arn
                )
                if subscriptions is not None:
                    for sub in subscriptions:
                        if _is_confirmed_arn(sub.subscription_arn):
                            self._beat()
                            await self.client.unsubscribe(
                                region=topic.region,
                                subscription_arn=sub.subscription_arn,
                            )
                self._beat()
                await self.client.delete_topic(region=topic.region, topic_arn=topic.arn)
            except ManagedSnsClientError as exc:
                if exc.is_throttling:
                    self._throttled_in_batch = True
                error_text = format_provisioning_error(exc, region=region_hint)
                # Keep the deleting row on all teardown errors (including
                # OptInRequired, which AWS SNS also emits for account-level
                # subscription issues and cannot be distinguished reliably from
                # a disabled opt-in region by error code alone).
                log_fn = logger.error if exc.code == "OptInRequired" else logger.warning
                log_fn(
                    "Managed SNS teardown failed; keeping row for retry",
                    source_id=str(source.id),
                    workspace_id=str(source.workspace_id),
                    region=region_hint,
                    topic_arn=topic.arn,
                    action=exc.action,
                    code=exc.code,
                    retryable=exc.retryable,
                )
                await self._record_teardown_error(
                    source.id, source.workspace_id, error_text
                )
                return TeardownOutcome.RETRYING

        # Only remove the soft-deleted row after AWS teardown succeeded, and
        # require config->>'topic_arn' to still match what teardown loaded so a
        # concurrent CreateTopic that persisted a topic ARN onto this deleting
        # row cannot be orphaned.
        delete_filters = [
            EventSource.id == source.id,
            EventSource.workspace_id == source.workspace_id,
            EventSource.provisioning_status == ProvisioningStatus.DELETING.value,
            EventSource.deleted_at.is_not(None),
        ]
        if persisted_topic_arn is None:
            delete_filters.append(EventSource.config[TOPIC_ARN_KEY].astext.is_(None))
        else:
            delete_filters.append(
                EventSource.config[TOPIC_ARN_KEY].astext == persisted_topic_arn
            )
        async with get_async_session_bypass_rls_context_manager() as session:
            removed = await session.scalar(
                delete(EventSource).where(*delete_filters).returning(EventSource.id)
            )
            await session.commit()
        if removed is None:
            return TeardownOutcome.SKIPPED
        logger.info(
            "Tore down managed SNS event source",
            source_id=str(source.id),
            workspace_id=str(source.workspace_id),
            region=region_hint,
            had_topic=bool(topic_arn),
        )
        return TeardownOutcome.TORN_DOWN

    async def reconcile_ready_source(
        self, source_id: uuid.UUID
    ) -> ReconcileReadyOutcome:
        """Verify topic policy and repair any missing subscription on a ready source."""
        source = await self._load_source(source_id)
        if (
            source is None
            or source.kind != EventSourceKind.AWS_SNS_MANAGED.value
            or source.deleted_at is not None
            or source.provisioning_status != ProvisioningStatus.READY.value
        ):
            return ReconcileReadyOutcome.SKIPPED

        try:
            cfg = AwsSnsManagedSourceConfigRead.model_validate(
                {**source.config, "kind": source.kind}
            )
        except ValidationError:
            return ReconcileReadyOutcome.SKIPPED

        if cfg.topic_arn is None:
            return _map_provision_to_ready(await self.provision_source(source.id))

        if not is_managed_topic_arn(
            cfg.topic_arn, source_id=source.id, region=cfg.region
        ):
            logger.error(
                "Refusing to reconcile SNS topic outside managed prefix",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                topic_arn=cfg.topic_arn,
            )
            return ReconcileReadyOutcome.SKIPPED

        topic = SnsTopic.parse(cfg.topic_arn)
        endpoint_url = event_source_endpoint_url(
            EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
        )
        repaired = False
        try:
            self._beat()
            attrs = await self.client.get_topic_attributes(
                region=topic.region, topic_arn=topic.arn
            )
            if attrs is None:
                return _map_provision_to_ready(await self.provision_source(source.id))

            expected_policy = build_managed_topic_policy(
                topic_arn=topic.arn,
                bucket=cfg.bucket,
                aws_account_id=cfg.aws_account_id,
                partition=topic.partition,
            )
            if not policies_match(attrs.policy, expected_policy):
                self._beat()
                await self.client.set_topic_attributes(
                    region=topic.region,
                    topic_arn=topic.arn,
                    attribute_name="Policy",
                    attribute_value=serialize_managed_topic_policy(
                        topic_arn=topic.arn,
                        bucket=cfg.bucket,
                        aws_account_id=cfg.aws_account_id,
                        partition=topic.partition,
                    ),
                )
                repaired = True

            self._beat()
            subscriptions = await self.client.list_subscriptions_by_topic(
                region=topic.region, topic_arn=topic.arn
            )
            if subscriptions is None:
                return _map_provision_to_ready(await self.provision_source(source.id))

            repaired = (
                await self._reconcile_subscription(
                    source=source,
                    topic=topic,
                    subscriptions=subscriptions,
                    endpoint_url=endpoint_url,
                )
                or repaired
            )
        except ManagedSnsClientError as exc:
            if exc.is_throttling:
                self._throttled_in_batch = True
            logger.warning(
                "Managed SNS ready-source reconciliation failed",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                region=topic.region,
                action=exc.action,
                code=exc.code,
                retryable=exc.retryable,
            )
            return (
                ReconcileReadyOutcome.RETRYING
                if exc.retryable
                else ReconcileReadyOutcome.FAILED
            )

        if repaired:
            logger.info(
                "Repaired managed SNS event source",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                region=topic.region,
                topic_arn=topic.arn,
            )
            return ReconcileReadyOutcome.REPAIRED
        return ReconcileReadyOutcome.OK

    # ----- Internal helpers -----

    async def _validate_source_for_provisioning(
        self, source: EventSource
    ) -> AwsSnsManagedSourceConfigRead | None:
        try:
            cfg = AwsSnsManagedSourceConfigRead.model_validate(
                {**source.config, "kind": source.kind}
            )
        except ValidationError:
            await self._record_failure(
                source.id,
                source.workspace_id,
                "Stored managed SNS source configuration is invalid."
                " Delete and recreate this event source.",
                permanent=True,
                current_status=source.provisioning_status,
            )
            return None

        if cfg.topic_arn is None and (
            cfg.region not in config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS
        ):
            await self._record_failure(
                source.id,
                source.workspace_id,
                f"Region {cfg.region!r} is not enabled for managed SNS topic"
                " provisioning on this deployment. Delete this source or ask"
                " your administrator to allow the region.",
                permanent=True,
                current_status=source.provisioning_status,
            )
            return None

        endpoint_url = event_source_endpoint_url(
            EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
        )
        if not endpoint_url.startswith("https://"):
            await self._record_failure(
                source.id,
                source.workspace_id,
                "Managed SNS requires TRACECAT__PUBLIC_API_URL to use https://."
                " Ask your Tracecat administrator to configure an HTTPS public"
                " API URL.",
                permanent=True,
                current_status=source.provisioning_status,
            )
            return None
        return cfg

    async def _apply_policy_with_recreate(
        self,
        *,
        source: EventSource,
        cfg: AwsSnsManagedSourceConfigRead,
        topic_arn: str,
    ) -> SnsTopic | None:
        topic = SnsTopic.parse(topic_arn)
        policy_json = serialize_managed_topic_policy(
            topic_arn=topic.arn,
            bucket=cfg.bucket,
            aws_account_id=cfg.aws_account_id,
            partition=topic.partition,
        )
        try:
            self._beat()
            await self.client.set_topic_attributes(
                region=topic.region,
                topic_arn=topic.arn,
                attribute_name="Policy",
                attribute_value=policy_json,
            )
            return topic
        except ManagedSnsClientError as exc:
            if exc.code not in {"NotFound", "NotFoundException"}:
                raise
            if cfg.region not in config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS:
                raise ManagedSnsClientError(
                    action="CreateTopic", code="AuthorizationError", retryable=False
                ) from None
            recreated_arn = await self._create_and_persist_topic(
                source=source, region=cfg.region
            )
            if recreated_arn is None:
                return None
            topic = SnsTopic.parse(recreated_arn)
            self._beat()
            await self.client.set_topic_attributes(
                region=topic.region,
                topic_arn=topic.arn,
                attribute_name="Policy",
                attribute_value=serialize_managed_topic_policy(
                    topic_arn=topic.arn,
                    bucket=cfg.bucket,
                    aws_account_id=cfg.aws_account_id,
                    partition=topic.partition,
                ),
            )
            return topic

    async def _ensure_https_subscription(
        self,
        *,
        source: EventSource,
        cfg: AwsSnsManagedSourceConfigRead,
        topic: SnsTopic,
        endpoint_url: str,
    ) -> str | None:
        self._beat()
        subscriptions = await self.client.list_subscriptions_by_topic(
            region=topic.region, topic_arn=topic.arn
        )
        if subscriptions is None:
            raise ManagedSnsClientError(
                action="ListSubscriptionsByTopic", code="NotFound", retryable=True
            )
        existing = _find_matching_subscription(subscriptions, endpoint_url=endpoint_url)
        if existing is not None:
            # Wait for confirmation if a matching PendingConfirmation
            # subscription already exists rather than re-calling Subscribe on
            # every provisioning retry.
            return (
                existing.subscription_arn
                if _is_confirmed_arn(existing.subscription_arn)
                else None
            )
        if cfg.region not in config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS:
            await self._record_failure(
                source.id,
                source.workspace_id,
                f"Region {cfg.region!r} is not allowed for managed SNS"
                " subscriptions on this deployment.",
                permanent=True,
                current_status=source.provisioning_status,
            )
            return _SUBSCRIPTION_BLOCKED
        # ReturnSubscriptionArn=True returns an ARN even while the subscription
        # is still PendingConfirmation. Never mark confirmed here: only the API
        # ConfirmSubscription handler (or a confirmed entry in
        # ListSubscriptionsByTopic) transitions subscription_status to confirmed.
        self._beat()
        await self.client.subscribe(
            region=topic.region,
            topic_arn=topic.arn,
            endpoint=endpoint_url,
            delivery_policy=MANAGED_SNS_DELIVERY_POLICY,
        )
        return None

    async def _reconcile_subscription(
        self,
        *,
        source: EventSource,
        topic: SnsTopic,
        subscriptions: list[SnsSubscription],
        endpoint_url: str,
    ) -> bool:
        existing = _find_matching_subscription(subscriptions, endpoint_url=endpoint_url)
        if existing is not None and _is_confirmed_arn(existing.subscription_arn):
            if (
                source.subscription_status != SubscriptionStatus.CONFIRMED.value
                or source.subscription_ref != existing.subscription_arn
            ):
                await self._sync_subscription_state(
                    source_id=source.id,
                    workspace_id=source.workspace_id,
                    topic_arn=topic.arn,
                    status=SubscriptionStatus.CONFIRMED,
                    subscription_ref=existing.subscription_arn,
                )
                return True
            return False

        if (
            topic.region in config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS
            and endpoint_url.startswith("https://")
        ):
            # Mark pending BEFORE calling Subscribe so a fast
            # SubscriptionConfirmation callback arriving while Subscribe is in
            # flight cannot be overwritten back to pending after Subscribe returns.
            if (
                source.subscription_status != SubscriptionStatus.PENDING.value
                or source.subscription_ref is not None
            ):
                await self._sync_subscription_state(
                    source_id=source.id,
                    workspace_id=source.workspace_id,
                    topic_arn=topic.arn,
                    status=SubscriptionStatus.PENDING,
                    subscription_ref=None,
                    expected_status=source.subscription_status,
                    expected_ref=source.subscription_ref,
                )
            self._beat()
            await self.client.subscribe(
                region=topic.region,
                topic_arn=topic.arn,
                endpoint=endpoint_url,
                delivery_policy=MANAGED_SNS_DELIVERY_POLICY,
            )
            return True

        logger.warning(
            "Skipping managed SNS subscription repair in disallowed region"
            " or non-HTTPS endpoint",
            source_id=str(source.id),
            workspace_id=str(source.workspace_id),
            region=topic.region,
        )
        return False

    async def _ensure_topic(
        self, *, source: EventSource, cfg: AwsSnsManagedSourceConfigRead
    ) -> str | None:
        if cfg.topic_arn is not None:
            if not is_managed_topic_arn(
                cfg.topic_arn, source_id=source.id, region=cfg.region
            ):
                logger.error(
                    "Refusing to provision SNS topic outside managed prefix",
                    source_id=str(source.id),
                    workspace_id=str(source.workspace_id),
                    topic_arn=cfg.topic_arn,
                )
                await self._record_failure(
                    source.id,
                    source.workspace_id,
                    "Refused to manage SNS topic outside the managed topic prefix.",
                    permanent=True,
                    current_status=source.provisioning_status,
                )
                return None
            return cfg.topic_arn
        return await self._create_and_persist_topic(source=source, region=cfg.region)

    async def _create_and_persist_topic(
        self, *, source: EventSource, region: str
    ) -> str | None:
        topic_name = managed_topic_name(source.id)
        tags = managed_topic_tags(source_id=source.id, workspace_id=source.workspace_id)
        self._beat()
        topic_arn = await self.client.create_topic(
            region=region, name=topic_name, tags=tags
        )
        if not is_managed_topic_arn(topic_arn, source_id=source.id, region=region):
            logger.error(
                "AWS returned SNS topic ARN outside managed prefix",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                topic_arn=topic_arn,
            )
            await self._record_failure(
                source.id,
                source.workspace_id,
                "Created SNS topic ARN did not match the configured managed prefix.",
                permanent=True,
                current_status=source.provisioning_status,
            )
            return None

        # Persist topic_arn immediately (even if delete_event_source raced with
        # CreateTopic) so teardown always knows the ARN and never leaves an orphan.
        # If the row was already hard-deleted by an overlapping teardown attempt,
        # delete the just-created topic immediately before returning.
        persist_state = await self._persist_topic_arn(
            source_id=source.id,
            workspace_id=source.workspace_id,
            topic_arn=topic_arn,
        )
        if persist_state == "missing":
            await self._delete_orphaned_topic_with_retries(
                source_id=source.id,
                workspace_id=source.workspace_id,
                region=region,
                topic_arn=topic_arn,
            )
            return None
        return topic_arn if persist_state == "live" else None

    async def _delete_orphaned_topic_with_retries(
        self,
        *,
        source_id: uuid.UUID,
        workspace_id: uuid.UUID,
        region: str,
        topic_arn: str,
    ) -> None:
        """Retry DeleteTopic when the source row was already hard-deleted."""
        delay = self._missing_delete_delay_seconds
        for attempt in range(1, _MISSING_DELETE_MAX_ATTEMPTS + 1):
            try:
                self._beat()
                await self.client.delete_topic(region=region, topic_arn=topic_arn)
            except ManagedSnsClientError as exc:
                if exc.is_throttling:
                    self._throttled_in_batch = True
                if exc.retryable and attempt < _MISSING_DELETE_MAX_ATTEMPTS:
                    if delay > 0:
                        await asyncio.sleep(delay)
                    delay *= 2
                    continue
                logger.error(
                    "Failed to delete SNS topic created after source row was removed",
                    source_id=str(source_id),
                    workspace_id=str(workspace_id),
                    region=region,
                    topic_arn=topic_arn,
                    code=exc.code,
                    attempts=attempt,
                )
                return
            else:
                logger.info(
                    "Deleted SNS topic created after source row was already removed",
                    source_id=str(source_id),
                    workspace_id=str(workspace_id),
                    region=region,
                    topic_arn=topic_arn,
                    attempts=attempt,
                )
                return

    async def _load_source(self, source_id: uuid.UUID) -> EventSource | None:
        stmt = with_deleted(select(EventSource).where(EventSource.id == source_id))
        async with get_async_session_bypass_rls_context_manager() as session:
            return await session.scalar(stmt)

    async def _persist_topic_arn(
        self,
        *,
        source_id: uuid.UUID,
        workspace_id: uuid.UUID,
        topic_arn: str,
    ) -> _PersistTopicState:
        """Save ``topic_arn`` into ``event_source.config``; return live/deleting/missing."""
        async with get_async_session_bypass_rls_context_manager() as session:
            # Same lock order as TriggersService.update_event_source and
            # delete_event_source so a concurrent config update cannot overwrite
            # the newly persisted topic_arn with a stale snapshot.
            await lock_trigger_config(session, workspace_id)
            source = await session.scalar(
                with_deleted(
                    select(EventSource)
                    .where(
                        EventSource.id == source_id,
                        EventSource.workspace_id == workspace_id,
                    )
                    .with_for_update()
                )
            )
            if source is None:
                return "missing"
            source.config = {**source.config, TOPIC_ARN_KEY: topic_arn}
            source.updated_at = datetime.now(UTC)
            still_live = (
                source.deleted_at is None
                and source.provisioning_status != ProvisioningStatus.DELETING.value
            )
            await session.commit()
            return "live" if still_live else "deleting"

    async def _mark_ready(
        self,
        *,
        source_id: uuid.UUID,
        workspace_id: uuid.UUID,
        cfg: AwsSnsManagedSourceConfigRead,
        confirmed_subscription_arn: str | None,
    ) -> bool:
        values: dict[str, Any] = {
            "provisioning_status": ProvisioningStatus.READY.value,
            "provisioning_error": None,
            "updated_at": func.now(),
        }
        if confirmed_subscription_arn is not None:
            values["subscription_status"] = SubscriptionStatus.CONFIRMED.value
            values["subscription_ref"] = confirmed_subscription_arn
        stmt = (
            update(EventSource)
            .where(
                EventSource.id == source_id,
                EventSource.workspace_id == workspace_id,
                EventSource.deleted_at.is_(None),
                EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
                EventSource.config["bucket"].astext == cfg.bucket,
                EventSource.config["aws_account_id"].astext == cfg.aws_account_id,
                EventSource.config["region"].astext == cfg.region,
            )
            .values(**values)
            .returning(EventSource.id)
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            updated = (await session.execute(stmt)).scalar_one_or_none()
            await session.commit()
            return updated is not None

    async def _record_failure(
        self,
        source_id: uuid.UUID,
        workspace_id: uuid.UUID,
        error_text: str,
        *,
        permanent: bool,
        current_status: str,
    ) -> None:
        next_status = ProvisioningStatus.FAILED.value if permanent else current_status
        stmt = (
            update(EventSource)
            .where(
                EventSource.id == source_id,
                EventSource.workspace_id == workspace_id,
                EventSource.deleted_at.is_(None),
                EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
            )
            .values(
                provisioning_status=next_status,
                provisioning_error=error_text,
                updated_at=func.now(),
            )
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            await session.execute(stmt)
            await session.commit()

    async def _record_teardown_error(
        self, source_id: uuid.UUID, workspace_id: uuid.UUID, error_text: str
    ) -> None:
        stmt = (
            update(EventSource)
            .where(
                EventSource.id == source_id,
                EventSource.workspace_id == workspace_id,
                EventSource.provisioning_status == ProvisioningStatus.DELETING.value,
                EventSource.deleted_at.is_not(None),
            )
            .values(
                provisioning_error=error_text,
                updated_at=func.now(),
            )
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            await session.execute(stmt)
            await session.commit()

    async def _sync_subscription_state(
        self,
        *,
        source_id: uuid.UUID,
        workspace_id: uuid.UUID,
        topic_arn: str,
        status: SubscriptionStatus,
        subscription_ref: str | None,
        expected_status: str | None = None,
        expected_ref: str | None = None,
    ) -> None:
        filters = [
            EventSource.id == source_id,
            EventSource.workspace_id == workspace_id,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != ProvisioningStatus.DELETING.value,
            EventSource.config[TOPIC_ARN_KEY].astext == topic_arn,
        ]
        if expected_status is not None:
            filters.append(EventSource.subscription_status == expected_status)
            filters.append(
                EventSource.subscription_ref.is_(None)
                if expected_ref is None
                else EventSource.subscription_ref == expected_ref
            )
        stmt = (
            update(EventSource)
            .where(*filters)
            .values(
                subscription_status=status.value,
                subscription_ref=subscription_ref,
                updated_at=func.now(),
            )
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            await session.execute(stmt)
            await session.commit()


_SUBSCRIPTION_BLOCKED = "__subscription_blocked__"
