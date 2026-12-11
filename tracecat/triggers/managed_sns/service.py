"""Provisioning, teardown, and reconciliation of platform-owned SNS topics.

The background worker drives every managed source through
``event_source.provisioning_status``:

- ``pending``: create the topic, save its ARN on the row, set the access
  policy, subscribe the HTTPS ingest endpoint, then mark ``ready``. The topic
  name is ``<prefix><source id hex>``, so ``CreateTopic`` is idempotent and a
  crash at any step converges on retry without a second topic. A retryable AWS
  error keeps ``pending`` (retried after ``RETRY_BACKOFF``); a permanent one
  marks ``failed``.
- ``failed``: retried by the periodic pass, or after an edit.
- ``ready``: the periodic pass recreates a missing topic and re-subscribes a
  missing or unconfirmed subscription.
- ``deleting`` (soft-deleted): unsubscribe, delete the topic, then remove the
  row. The row is never removed before its topic, and every error keeps it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, TypedDict

import orjson
from pydantic import ValidationError
from sqlalchemy import (
    ColumnElement,
    and_,
    delete,
    func,
    or_,
    select,
    text,
    true,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat import config
from tracecat.db.engine import get_async_session_bypass_rls_context_manager
from tracecat.db.locks import lock_trigger_config
from tracecat.db.models import EventSource
from tracecat.db.rls import RLS_BYPASS_ON, RLS_VAR_BYPASS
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
    ManagedSnsErrorCode,
    SnsSubscription,
)
from tracecat.triggers.managed_sns.policy import (
    MANAGED_SNS_DELIVERY_POLICY,
    TOPIC_ARN_KEY,
    build_managed_topic_policy,
    format_provisioning_error,
    is_managed_topic_arn,
    managed_topic_name,
    managed_topic_tags,
)
from tracecat.triggers.schemas import AwsSnsManagedSourceConfigRead
from tracecat.triggers.types import event_source_endpoint_url

WORK_BATCH_SIZE = 50
CONVERGE_BATCH_SIZE = 100
RETRY_BACKOFF = timedelta(seconds=30)
ORPHAN_DELETE_ATTEMPTS = 3
ORPHAN_DELETE_DELAY_SECONDS = 0.5
# Stop starting new sources after this long, well inside the activity's
# start-to-close timeout, and return the cursor so the next page resumes.
CONVERGE_PAGE_SECONDS = 300
# The same for a work batch; the rows left over are taken by the next run.
WORK_BATCH_SECONDS = 300

_KIND = EventSourceKind.AWS_SNS_MANAGED.value
_PENDING = ProvisioningStatus.PENDING.value
_READY = ProvisioningStatus.READY.value
_FAILED = ProvisioningStatus.FAILED.value
_DELETING = ProvisioningStatus.DELETING.value


class _EventSourceUpdateValues(TypedDict, total=False):
    """Columns updated by ``ManagedSnsProvisioner._update``."""

    provisioning_status: str
    provisioning_error: str | None
    subscription_status: str
    subscription_ref: str | None
    updated_at: ColumnElement[datetime] | datetime


class _Refused(Exception):
    """A problem no retry can fix, with a message safe to show the user."""


def _fallback_region(source: EventSource) -> str:
    """Best-effort region string from raw source config before schema validation."""
    raw = source.config.get("region")
    return raw if isinstance(raw, str) else ""


def _config_is(cfg: AwsSnsManagedSourceConfigRead) -> ColumnElement[bool]:
    """Whether the row still has the bucket, account, and region in ``cfg``."""
    return and_(
        EventSource.config["bucket"].astext == cfg.bucket,
        EventSource.config["aws_account_id"].astext == cfg.aws_account_id,
        EventSource.config["region"].astext == cfg.region,
    )


def _read_config(source: EventSource) -> AwsSnsManagedSourceConfigRead:
    try:
        return AwsSnsManagedSourceConfigRead.model_validate(
            {**source.config, "kind": source.kind}
        )
    except ValidationError:
        raise _Refused(
            "Stored managed SNS source configuration is invalid."
            " Delete and recreate this event source."
        ) from None


def _endpoint_url(source: EventSource) -> str:
    url = event_source_endpoint_url(
        EventSourceKind.AWS_SNS_MANAGED, source.endpoint_token
    )
    if not url.startswith("https://"):
        raise _Refused(
            "Managed SNS requires TRACECAT__PUBLIC_API_URL to use https://."
            " Ask your Tracecat administrator to configure an HTTPS public API URL."
        )
    return url


def _require_region_allowed(region: str) -> None:
    """Refuse to create a topic or subscription outside the allowed regions."""
    if region not in config.TRACECAT__MANAGED_SNS_ALLOWED_REGIONS:
        raise _Refused(
            f"Region {region!r} is not enabled for managed SNS on this deployment."
            " Delete this source or ask your administrator to allow the region."
        )


def _managed_topic(source: EventSource, topic_arn: str, region: str) -> SnsTopic:
    """Parse ``topic_arn``, refusing anything but this source's own managed topic."""
    if not is_managed_topic_arn(topic_arn, source_id=source.id, region=region):
        raise _Refused("Refused to manage SNS topic outside the managed topic prefix.")
    return SnsTopic.parse(topic_arn)


def _find_subscription(
    subscriptions: list[SnsSubscription], endpoint_url: str
) -> SnsSubscription | None:
    """The HTTPS subscription for ``endpoint_url``, preferring a confirmed one."""
    pending: SnsSubscription | None = None
    for sub in subscriptions:
        if sub.protocol.lower() != "https" or sub.endpoint != endpoint_url:
            continue
        if sub.confirmed:
            return sub
        pending = pending or sub
    return pending


def _log_failure(
    message: str,
    source: EventSource,
    exc: _Refused | ManagedSnsClientError,
    *,
    region: str,
    topic_arn: str | None = None,
) -> None:
    ids = {
        "source_id": str(source.id),
        "workspace_id": str(source.workspace_id),
        "region": region,
        "topic_arn": topic_arn,
    }
    if isinstance(exc, _Refused):
        logger.error(message, reason=str(exc), **ids)
        return
    # OptInRequired can mean the region was disabled with the topic still in it.
    log = (
        logger.error
        if exc.code == ManagedSnsErrorCode.OPT_IN_REQUIRED
        else logger.warning
    )
    log(message, action=exc.action, code=exc.code, retryable=exc.retryable, **ids)


class ManagedSnsProvisioner:
    """Provision, tear down, and reconcile managed SNS topics from DB state.

    ``throttled`` turns on at the first AWS throttling error; batches stop
    there so the reconciler can back off.
    """

    def __init__(self, client: ManagedSnsClient) -> None:
        self.client = client
        self.throttled = False

    # ----- Batches -----

    async def _due_work(self, limit: int) -> list[tuple[uuid.UUID, str]]:
        """``pending`` and ``deleting`` rows, skipping recent errors for ``RETRY_BACKOFF``."""
        retry_cutoff = datetime.now(UTC) - RETRY_BACKOFF
        stmt = with_deleted(
            select(EventSource.id, EventSource.provisioning_status)
            .where(
                EventSource.kind == _KIND,
                EventSource.provisioning_status.in_((_PENDING, _DELETING)),
                or_(
                    EventSource.provisioning_error.is_(None),
                    EventSource.updated_at <= retry_cutoff,
                ),
            )
            .order_by(EventSource.updated_at.asc())
            .limit(limit)
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            return list((await session.execute(stmt)).tuples().all())

    async def has_pending_work(self) -> bool:
        return bool(await self._due_work(limit=1))

    async def reconcile_work_batch(self) -> None:
        """Provision or tear down one batch of due ``pending`` and ``deleting`` rows."""
        deadline = time.monotonic() + WORK_BATCH_SECONDS
        for source_id, status in await self._due_work(limit=WORK_BATCH_SIZE):
            if status == _DELETING:
                await self.teardown_source(source_id)
            else:
                await self.provision_source(source_id)
            if self.throttled or time.monotonic() >= deadline:
                return

    async def reconcile_converge_batch(
        self, *, ready_after_id: uuid.UUID | None = None
    ) -> uuid.UUID | None:
        """Retry due ``failed`` rows, then repair one page of ``ready`` rows.

        ``ready`` rows are paged by ``id``, so every one is visited without
        touching ``updated_at`` on healthy rows.

        Returns:
            Where the next ``ready`` page starts, or ``None`` after the last
            page. When throttled or out of time, the last row finished, so the
            pass resumes there.
        """
        deadline = time.monotonic() + CONVERGE_PAGE_SECONDS
        failed_stmt = (
            select(EventSource.id)
            .where(
                EventSource.kind == _KIND,
                EventSource.provisioning_status == _FAILED,
                EventSource.updated_at <= datetime.now(UTC) - RETRY_BACKOFF,
            )
            .order_by(EventSource.updated_at.asc())
            .limit(CONVERGE_BATCH_SIZE)
        )
        ready_stmt = (
            select(EventSource.id)
            .where(
                EventSource.kind == _KIND,
                EventSource.provisioning_status == _READY,
                EventSource.id > ready_after_id if ready_after_id else true(),
            )
            .order_by(EventSource.id.asc())
            .limit(CONVERGE_BATCH_SIZE)
        )
        async with get_async_session_bypass_rls_context_manager() as session:
            failed_ids = list((await session.scalars(failed_stmt)).all())
            ready_ids = list((await session.scalars(ready_stmt)).all())

        for source_id in failed_ids:
            await self.provision_source(source_id)
            if self.throttled:
                return ready_after_id
            if time.monotonic() >= deadline:
                break  # Still repair at least one ready row below.
        for source_id in ready_ids:
            await self.reconcile_ready_source(source_id)
            if self.throttled:
                return ready_after_id
            ready_after_id = source_id
            if time.monotonic() >= deadline:
                return ready_after_id
        return ready_after_id if len(ready_ids) == CONVERGE_BATCH_SIZE else None

    # ----- One source -----

    async def provision_source(self, source_id: uuid.UUID) -> None:
        """Converge the topic, policy, and HTTPS subscription, then mark ``ready``."""
        source = await self._load_source(source_id)
        if (
            source is None
            or source.deleted_at is not None
            or source.provisioning_status == _DELETING
        ):
            return
        region = _fallback_region(source)
        cfg: AwsSnsManagedSourceConfigRead | None = None
        try:
            cfg = _read_config(source)
            endpoint_url = _endpoint_url(source)
            if cfg.topic_arn is None:
                topic = await self._create_topic(source, cfg.region)
            else:
                topic = _managed_topic(source, cfg.topic_arn, cfg.region)
            if topic is not None:
                topic = await self._apply_policy(source, cfg, topic)
            if topic is None:
                return  # The source was deleted while its topic was created.
            confirmed_arn = await self._ensure_subscription(topic, endpoint_url)
        except (_Refused, ManagedSnsClientError) as exc:
            await self._record_failure(source, exc, region=region)
            if cfg is not None:
                await self._requeue_if_edited(source, cfg)
            return

        if not await self._mark_ready(source, cfg, confirmed_arn):
            await self._requeue_if_edited(source, cfg)
            return
        logger.info(
            "Provisioned managed SNS event source",
            source_id=str(source.id),
            workspace_id=str(source.workspace_id),
            region=region,
            topic_arn=topic.arn,
            subscription_confirmed=confirmed_arn is not None,
        )

    async def reconcile_ready_source(self, source_id: uuid.UUID) -> None:
        """Recreate a missing topic, re-apply the policy, and re-subscribe.

        The policy is written again because a stale attempt may have written
        an old one after a newer attempt marked the row ``ready``. Errors are
        logged and the source stays ``ready``: its topic and
        subscription may still deliver, and a final 409 would drop events.
        """
        source = await self._load_source(source_id)
        if (
            source is None
            or source.deleted_at is not None
            or source.provisioning_status != _READY
        ):
            return
        region = _fallback_region(source)
        try:
            cfg = _read_config(source)
            if cfg.topic_arn is None:
                await self.provision_source(source.id)
                return
            topic = _managed_topic(source, cfg.topic_arn, cfg.region)
            subscriptions = await self.client.list_subscriptions_by_topic(
                region=topic.region, topic_arn=topic.arn
            )
            if subscriptions is None:
                # Deleted out of band: provisioning recreates the same topic.
                await self.provision_source(source.id)
                return
            await self._set_policy(cfg, topic)
            repaired = await self._repair_subscription(source, topic, subscriptions)
        except (_Refused, ManagedSnsClientError) as exc:
            self._note_throttling(exc)
            _log_failure(
                "Managed SNS ready-source reconciliation failed",
                source,
                exc,
                region=region,
            )
            return
        if repaired:
            logger.info(
                "Repaired managed SNS event source subscription",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                region=region,
                topic_arn=topic.arn,
            )

    async def teardown_source(self, source_id: uuid.UUID) -> None:
        """Unsubscribe and delete the topic, then remove the ``deleting`` row."""
        source = await self._load_source(source_id)
        if (
            source is None
            or source.deleted_at is None
            or source.provisioning_status != _DELETING
        ):
            return
        loaded_at = source.updated_at
        region = _fallback_region(source)
        topic_arn: str | None = source.config.get(TOPIC_ARN_KEY) or None
        try:
            if topic_arn is None:
                # CreateTopic may have succeeded before its ARN was saved: the
                # name is deterministic, so rebuild the ARN from the worker's
                # identity and delete idempotently.
                identity = await self.client.get_caller_identity(fallback_region=region)
                topic_arn = (
                    f"arn:{identity.partition}:sns:{region}:{identity.account_id}:"
                    f"{managed_topic_name(source.id)}"
                )
            topic = _managed_topic(source, topic_arn, region)
            subscriptions = await self.client.list_subscriptions_by_topic(
                region=topic.region, topic_arn=topic.arn
            )
            for sub in subscriptions or ():
                if sub.confirmed:
                    await self.client.unsubscribe(
                        region=topic.region, subscription_arn=sub.subscription_arn
                    )
            await self.client.delete_topic(region=topic.region, topic_arn=topic.arn)
        except (_Refused, ManagedSnsClientError) as exc:
            _log_failure(
                "Managed SNS teardown failed; keeping row for retry",
                source,
                exc,
                region=region,
                topic_arn=topic_arn,
            )
            await self._record_teardown_error(source, self._error_text(exc, region))
            return

        # Delete only if nothing wrote the row since this pass loaded it. A
        # stale attempt may have created a topic and saved its ARN meanwhile,
        # even the same ARN recreated after the DeleteTopic above; removing the
        # row now would orphan that topic. The next pass deletes it instead.
        async with get_async_session_bypass_rls_context_manager() as session:
            removed = await session.scalar(
                delete(EventSource)
                .where(
                    EventSource.id == source.id,
                    EventSource.workspace_id == source.workspace_id,
                    EventSource.provisioning_status == _DELETING,
                    EventSource.deleted_at.is_not(None),
                    EventSource.updated_at == loaded_at,
                )
                .returning(EventSource.id)
            )
            await session.commit()
        if removed is not None:
            logger.info(
                "Tore down managed SNS event source",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                region=region,
                topic_arn=topic_arn,
            )

    # ----- Steps -----

    async def _create_topic(self, source: EventSource, region: str) -> SnsTopic | None:
        """Create the topic and save its ARN on the row before using it.

        Returns:
            The topic, or ``None`` if the row is ``deleting`` (saving the ARN
            keeps the row for teardown's next pass, which deletes the topic) or
            gone (the topic is deleted here, since nothing else knows it exists).
        """
        _require_region_allowed(region)
        topic_arn = await self.client.create_topic(
            region=region,
            name=managed_topic_name(source.id),
            tags=managed_topic_tags(
                source_id=source.id, workspace_id=source.workspace_id
            ),
        )
        topic = _managed_topic(source, topic_arn, region)
        match await self._save_topic_arn(source, topic_arn):
            case "live":
                return topic
            case "deleting":
                return None
            case "missing":
                await self._delete_orphaned_topic(source, topic)
                return None

    async def _apply_policy(
        self, source: EventSource, cfg: AwsSnsManagedSourceConfigRead, topic: SnsTopic
    ) -> SnsTopic | None:
        """Set the topic policy, recreating the topic if it was deleted out of band."""
        try:
            await self._set_policy(cfg, topic)
            return topic
        except ManagedSnsClientError as exc:
            if not exc.is_not_found:
                raise
        # The old subscription went with the topic, so the row must not stay
        # confirmed while a new one waits for confirmation. Reset it before
        # recreating the topic: a retry after that finds the topic and would
        # not come back here.
        await self._set_subscription_state(
            source,
            topic,
            SubscriptionStatus.PENDING,
            None,
            only_if_unchanged=True,
        )
        recreated = await self._create_topic(source, cfg.region)
        if recreated is not None:
            await self._set_policy(cfg, recreated)
        return recreated

    async def _set_policy(
        self, cfg: AwsSnsManagedSourceConfigRead, topic: SnsTopic
    ) -> None:
        policy = build_managed_topic_policy(
            topic_arn=topic.arn,
            bucket=cfg.bucket,
            aws_account_id=cfg.aws_account_id,
            partition=topic.partition,
        )
        await self.client.set_topic_policy(
            region=topic.region,
            topic_arn=topic.arn,
            policy=orjson.dumps(policy).decode(),
        )

    async def _ensure_subscription(
        self, topic: SnsTopic, endpoint_url: str
    ) -> str | None:
        """Subscribe the endpoint unless a subscription exists.

        Returns:
            The subscription ARN once confirmed, else ``None``. Only the API's
            ``ConfirmSubscription`` handler or a confirmed listing marks a
            subscription confirmed.
        """
        subscriptions = await self.client.list_subscriptions_by_topic(
            region=topic.region, topic_arn=topic.arn
        )
        if subscriptions is None:
            raise ManagedSnsClientError(
                action="ListSubscriptionsByTopic",
                code=ManagedSnsErrorCode.NOT_FOUND,
                retryable=True,
            )
        if (existing := _find_subscription(subscriptions, endpoint_url)) is not None:
            # A pending subscription waits for its confirmation; no second Subscribe.
            return existing.subscription_arn if existing.confirmed else None
        await self._subscribe(topic, endpoint_url)
        return None

    async def _repair_subscription(
        self, source: EventSource, topic: SnsTopic, subscriptions: list[SnsSubscription]
    ) -> bool:
        """Sync a confirmed subscription to the row, or subscribe again.

        Returns:
            Whether anything changed.
        """
        endpoint_url = _endpoint_url(source)
        existing = _find_subscription(subscriptions, endpoint_url)
        if existing is not None and existing.confirmed:
            if (
                source.subscription_status == SubscriptionStatus.CONFIRMED.value
                and source.subscription_ref == existing.subscription_arn
            ):
                return False
            await self._set_subscription_state(
                source,
                topic,
                SubscriptionStatus.CONFIRMED,
                existing.subscription_arn,
                only_if_unchanged=True,
            )
            return True
        # Missing or still pending: subscribe again, which also resends the
        # confirmation. Mark pending first, and only if unchanged, so a fast
        # confirmation callback that lands meanwhile is not overwritten.
        _require_region_allowed(topic.region)
        if (
            source.subscription_status != SubscriptionStatus.PENDING.value
            or source.subscription_ref is not None
        ):
            await self._set_subscription_state(
                source, topic, SubscriptionStatus.PENDING, None, only_if_unchanged=True
            )
        await self._subscribe(topic, endpoint_url)
        return True

    async def _subscribe(self, topic: SnsTopic, endpoint_url: str) -> None:
        _require_region_allowed(topic.region)
        await self.client.subscribe(
            region=topic.region,
            topic_arn=topic.arn,
            endpoint=endpoint_url,
            delivery_policy=MANAGED_SNS_DELIVERY_POLICY,
        )

    async def _delete_orphaned_topic(
        self, source: EventSource, topic: SnsTopic
    ) -> None:
        """Delete a topic created after its row was removed, retrying transient errors."""
        for attempt in range(1, ORPHAN_DELETE_ATTEMPTS + 1):
            try:
                await self.client.delete_topic(region=topic.region, topic_arn=topic.arn)
            except ManagedSnsClientError as exc:
                self._note_throttling(exc)
                if exc.retryable and attempt < ORPHAN_DELETE_ATTEMPTS:
                    await asyncio.sleep(
                        ORPHAN_DELETE_DELAY_SECONDS * 2 ** (attempt - 1)
                    )
                    continue
                _log_failure(
                    "Failed to delete SNS topic created after its source was removed",
                    source,
                    exc,
                    region=topic.region,
                    topic_arn=topic.arn,
                )
                return
            logger.info(
                "Deleted SNS topic created after its source was removed",
                source_id=str(source.id),
                workspace_id=str(source.workspace_id),
                topic_arn=topic.arn,
            )
            return

    # ----- Errors -----

    def _note_throttling(self, exc: _Refused | ManagedSnsClientError) -> None:
        if isinstance(exc, ManagedSnsClientError) and exc.is_throttling:
            self.throttled = True

    def _error_text(self, exc: _Refused | ManagedSnsClientError, region: str) -> str:
        self._note_throttling(exc)
        if isinstance(exc, _Refused):
            return str(exc)
        return format_provisioning_error(exc, region=region)

    async def _record_failure(
        self, source: EventSource, exc: _Refused | ManagedSnsClientError, *, region: str
    ) -> None:
        """Save the error; a permanent one also marks the source ``failed``."""
        _log_failure("Managed SNS provisioning failed", source, exc, region=region)
        values: _EventSourceUpdateValues = {
            "provisioning_error": self._error_text(exc, region),
            "updated_at": func.now(),
        }
        if isinstance(exc, _Refused) or not exc.retryable:
            values["provisioning_status"] = _FAILED
        await self._update(
            source,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != _DELETING,
            values=values,
        )

    async def _record_teardown_error(
        self, source: EventSource, error_text: str
    ) -> None:
        await self._update(
            source,
            EventSource.deleted_at.is_not(None),
            EventSource.provisioning_status == _DELETING,
            values={"provisioning_error": error_text, "updated_at": func.now()},
        )

    # ----- Rows -----

    async def _load_source(self, source_id: uuid.UUID) -> EventSource | None:
        async with get_async_session_bypass_rls_context_manager() as session:
            return await session.scalar(
                with_deleted(
                    select(EventSource).where(
                        EventSource.id == source_id, EventSource.kind == _KIND
                    )
                )
            )

    async def _update(
        self,
        source: EventSource,
        *conditions: ColumnElement[bool],
        values: _EventSourceUpdateValues,
    ) -> bool:
        """Update the source's row if ``conditions`` hold; return whether it did."""
        async with get_async_session_bypass_rls_context_manager() as session:
            updated = await session.scalar(
                update(EventSource)
                .where(
                    EventSource.id == source.id,
                    EventSource.workspace_id == source.workspace_id,
                    *conditions,
                )
                .values(**values)
                .returning(EventSource.id)
            )
            await session.commit()
        return updated is not None

    async def _save_topic_arn(
        self, source: EventSource, topic_arn: str
    ) -> Literal["live", "deleting", "missing"]:
        """Save ``topic_arn`` on the row, even a ``deleting`` one, so teardown finds it."""
        async with get_async_session_bypass_rls_context_manager() as session:
            # Same lock order as TriggersService.update_event_source, so a
            # concurrent edit cannot overwrite the ARN with a stale config.
            await lock_trigger_config(session, source.workspace_id)
            row = await session.scalar(
                with_deleted(
                    select(EventSource)
                    .where(
                        EventSource.id == source.id,
                        EventSource.workspace_id == source.workspace_id,
                    )
                    .with_for_update()
                )
            )
            if row is None:
                return "missing"
            row.config = {**row.config, TOPIC_ARN_KEY: topic_arn}
            row.updated_at = datetime.now(UTC)
            live = row.deleted_at is None and row.provisioning_status != _DELETING
            await session.commit()
        return "live" if live else "deleting"

    async def _mark_ready(
        self,
        source: EventSource,
        cfg: AwsSnsManagedSourceConfigRead,
        confirmed_subscription_arn: str | None,
    ) -> bool:
        """Mark ``ready`` unless the row was deleted or edited since it was loaded."""
        values: _EventSourceUpdateValues = {
            "provisioning_status": _READY,
            "provisioning_error": None,
            "updated_at": func.now(),
        }
        if confirmed_subscription_arn is not None:
            values["subscription_status"] = SubscriptionStatus.CONFIRMED.value
            values["subscription_ref"] = confirmed_subscription_arn
        return await self._update(
            source,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != _DELETING,
            _config_is(cfg),
            values=values,
        )

    async def _requeue_if_edited(
        self, source: EventSource, cfg: AwsSnsManagedSourceConfigRead
    ) -> None:
        """Send the row back to ``pending`` if it was edited and is already ``ready``.

        A newer attempt made it ready, but this stale attempt may have written
        its policy after the newer one did. Provisioning again rewrites it from
        the current config now, instead of at the next ``ready`` pass.
        """
        await self._update(
            source,
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status == _READY,
            ~_config_is(cfg),
            values={"provisioning_status": _PENDING, "provisioning_error": None},
        )

    async def _set_subscription_state(
        self,
        source: EventSource,
        topic: SnsTopic,
        status: SubscriptionStatus,
        subscription_ref: str | None,
        *,
        only_if_unchanged: bool = False,
    ) -> None:
        conditions = [
            EventSource.deleted_at.is_(None),
            EventSource.provisioning_status != _DELETING,
            EventSource.config[TOPIC_ARN_KEY].astext == topic.arn,
        ]
        if only_if_unchanged:
            conditions += [
                EventSource.subscription_status == source.subscription_status,
                EventSource.subscription_ref.is_not_distinct_from(
                    source.subscription_ref
                ),
            ]
        await self._update(
            source,
            *conditions,
            values={
                "subscription_status": status.value,
                "subscription_ref": subscription_ref,
                "updated_at": func.now(),
            },
        )


async def has_managed_sns_sources(
    session: AsyncSession, workspace_ids: Sequence[uuid.UUID]
) -> bool:
    """Whether any managed SNS source, live or tearing down, is in these workspaces.

    Workspace and organization deletion refuse while this holds: ``ON DELETE
    CASCADE`` would drop a row before its topic is deleted. Each workspace's
    trigger config lock is taken first, so no source is created meanwhile.

    An organization-scoped caller cannot see workspace rows under RLS, so the
    read runs with ``app.rls_bypass`` on. The bypass is set inside a savepoint
    on the caller's own connection and rolled back right after the read, so it
    never outlives this query and no second pool connection is needed.
    """
    if not workspace_ids:
        return False
    for workspace_id in sorted(workspace_ids):
        await lock_trigger_config(session, workspace_id)
    savepoint = await session.begin_nested()
    try:
        await session.execute(
            text(f"SELECT set_config('{RLS_VAR_BYPASS}', '{RLS_BYPASS_ON}', true)")
        )
        found = await session.scalar(
            with_deleted(
                select(EventSource.id)
                .where(
                    EventSource.workspace_id.in_(workspace_ids),
                    EventSource.kind == _KIND,
                )
                .limit(1)
            )
        )
    finally:
        await savepoint.rollback()
    return found is not None
