"""Fire-and-forget audit webhook delivery with bounded in-memory retries.

Each event is posted by its own asyncio task; transient failures are retried
in process. A retry after a lost response can deliver an exact byte-identical
duplicate. Deliveries are dropped past the pending cap and lost on
process/loop shutdown. Durable, at-least-once delivery arrives with the
ENG-1514 spool.
"""

from __future__ import annotations

import asyncio
import functools
import ssl
import time
import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Self

import httpx
import orjson
from async_lru import alru_cache
from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from tracecat.audit.enums import AuditEventActor, AuditEventStatus
from tracecat.audit.sanitization import sanitize_audit_metadata
from tracecat.audit.types import (
    AuditAction,
    AuditEvent,
    AuditMetadata,
    AuditMetadataValue,
    AuditResourceType,
    AuditSink,
    AuditWebhookConfig,
)
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import PlatformRole, Role
from tracecat.contexts import ctx_request_audit, ctx_role
from tracecat.db.engine import (
    get_async_session_audit_context_manager,
    get_async_session_context_manager,
)
from tracecat.db.models import (
    Organization,
    OrganizationSetting,
    PlatformSetting,
    ServiceAccount,
    User,
)
from tracecat.identifiers import OrganizationID
from tracecat.logger import logger
from tracecat.network import (
    DisallowedUrlError,
    validate_url_resolves_public_async,
)
from tracecat.sanitization import redact_sensitive_text
from tracecat.secrets.encryption import decrypt_value
from tracecat.service import BaseService
from tracecat.settings.schemas import AuditSettingsUpdate, AuditWebhookTestResult

# Union type for roles that can be used for audit logging
AuditableRole = Role | PlatformRole


@dataclass(frozen=True)
class _AuditDelivery:
    """A fully resolved audit webhook post, safe to run without a DB session.

    Built synchronously while the request context and session are live, then
    handed to a background worker for fire-and-forget delivery.
    """

    webhook_url: str
    request_payload: dict[str, Any]
    headers: dict[str, str] | None
    verify_ssl: bool
    # Non-sensitive discriminators for delivery logging; never the payload
    # contents and never the sink URL, whose path may carry a credential.
    resource_type: AuditResourceType
    action: AuditAction
    organization_id: uuid.UUID | None
    workspace_id: uuid.UUID | None


# Strong refs to in-flight delivery tasks; done callbacks release them.
_delivery_tasks: set[asyncio.Task[None]] = set()

# Burst-admission bound: pending deliveries past this are dropped. A full
# backlog is a few MB of suspended tasks; worst-case drain ~35 min against a
# hung sink (~33s per slot: 3 timed-out attempts plus backoff, 32 slots).
_MAX_PENDING_DELIVERIES = 2048

# Socket bound: each active post holds one connection/FD for up to the 10s
# httpx timeout; 32 stays in the noise of the smallest deployment FD envelope
# (Fargate default soft ulimit 1024).
_MAX_CONCURRENT_POSTS = 32

# asyncio primitives bind to their loop; keyed per loop and swept alongside the
# closed-loop task sweep in _spawn_delivery.
_post_semaphores: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _get_post_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if (sem := _post_semaphores.get(loop)) is None:
        sem = _post_semaphores[loop] = asyncio.Semaphore(_MAX_CONCURRENT_POSTS)
    return sem


# Retry only failures a fresh attempt can plausibly fix; other 4xx are terminal.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_DELIVERY_ATTEMPTS = 3
# Module-level so tests can swap in wait_none().
_RETRY_WAIT = wait_exponential(multiplier=1, min=1, max=10)


@functools.cache
def _delivery_ssl_context(verify_ssl: bool) -> ssl.SSLContext:
    """Build the TLS context once per mode instead of once per delivery.

    Loading the CA bundle is synchronous CPU work on the event loop, and a bulk
    operation can emit hundreds of audit events at once.
    """
    return httpx.create_ssl_context(verify=verify_ssl)


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _RETRYABLE_STATUS_CODES
    return isinstance(exc, httpx.TransportError)


def _spawn_delivery(delivery: _AuditDelivery) -> None:
    """Post the delivery on its own fire-and-forget task."""
    # Tasks stranded on closed (e.g. per-test) loops never ran their done
    # callbacks; evict them and their loops' semaphores so neither container
    # grows across loops.
    for stranded in [t for t in _delivery_tasks if t.get_loop().is_closed()]:
        _delivery_tasks.discard(stranded)
    for closed_loop in [loop for loop in _post_semaphores if loop.is_closed()]:
        del _post_semaphores[closed_loop]
    if len(_delivery_tasks) >= _MAX_PENDING_DELIVERIES:
        # Shed audit load rather than buffer without bound. No payload
        # contents or sink URL on this log line.
        logger.warning(
            "Dropped audit webhook delivery; pending limit reached",
            resource_type=delivery.resource_type,
            action=delivery.action,
            max_pending=_MAX_PENDING_DELIVERIES,
        )
        return
    task = asyncio.get_running_loop().create_task(_deliver(delivery))
    _delivery_tasks.add(task)
    task.add_done_callback(_delivery_tasks.discard)


async def _deliver(delivery: _AuditDelivery) -> None:
    """Post one resolved delivery, gated by the per-loop socket cap.

    Never uses a DB session.
    """
    response: httpx.Response | None = None
    attempts = 0
    started = time.perf_counter()
    try:
        # One slot spans all attempts; the socket itself is only open per post.
        async with _get_post_semaphore():
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(_DELIVERY_ATTEMPTS),
                wait=_RETRY_WAIT,
                retry=retry_if_exception(_is_retryable),
                reraise=True,
            ):
                with attempt:
                    attempts = attempt.retry_state.attempt_number
                    response = None
                    async with httpx.AsyncClient(
                        timeout=10.0,
                        verify=_delivery_ssl_context(delivery.verify_ssl),
                    ) as client:
                        response = await client.post(
                            delivery.webhook_url,
                            json=delivery.request_payload,
                            headers=delivery.headers,
                        )
                        response.raise_for_status()
    except Exception as exc:
        # No exception text or URL on this path: the webhook URL is
        # operator-configured and may carry a credential in its path.
        logger.warning(
            "Failed to deliver audit webhook",
            error_type=type(exc).__name__,
            status_code=response.status_code if response is not None else None,
            resource_type=delivery.resource_type,
            action=delivery.action,
            organization_id=delivery.organization_id,
            workspace_id=delivery.workspace_id,
            attempts=attempts,
            duration_ms=round((time.perf_counter() - started) * 1000),
        )
        return
    # Confirms the sink actually accepted the event, which the spawn-time
    # "Streamed audit event" line cannot. `retried` flags a delivery that
    # recovered from a transient failure. Same discriminators as the failure
    # path: no payload contents, no sink URL.
    logger.info(
        "Delivered audit webhook",
        status_code=response.status_code if response is not None else None,
        resource_type=delivery.resource_type,
        action=delivery.action,
        organization_id=delivery.organization_id,
        workspace_id=delivery.workspace_id,
        attempts=attempts,
        retried=attempts > 1,
        duration_ms=round((time.perf_counter() - started) * 1000),
    )


_AUDIT_WEBHOOK_KEYS: tuple[str, ...] = tuple(sorted(AuditSettingsUpdate.keys()))


@dataclass(frozen=True, slots=True)
class _AuditSettingsSnapshot:
    """One read of audit settings: URL decoded eagerly, rest kept as raw bytes."""

    sink: AuditSink
    url_value: Any
    ancillary: tuple[tuple[str, bytes, bool], ...] = ()


def _decode_audit_value(
    sink: AuditSink, key: str, value_bytes: bytes, *, is_encrypted: bool
) -> Any:
    if is_encrypted:
        try:
            value_bytes = decrypt_value(value_bytes, key=get_db_encryption_key())
        except (InvalidToken, ValueError) as exc:
            if sink != "platform":
                raise
            logger.warning(
                "Failed to decrypt platform audit setting",
                key=key,
                error=redact_sensitive_text(str(exc), redact_emails=True),
            )
            return None
    return orjson.loads(value_bytes)


def _snapshot_from_rows(
    sink: AuditSink, rows: Sequence[tuple[str, bytes, bool]]
) -> _AuditSettingsSnapshot:
    url_row = next((r for r in rows if r[0] == "audit_webhook_url"), None)
    if url_row is None:
        return _AuditSettingsSnapshot(sink=sink, url_value=None)
    url_val = _decode_audit_value(
        sink, "audit_webhook_url", url_row[1], is_encrypted=url_row[2]
    )
    if not isinstance(url_val, str) or not url_val.strip():
        return _AuditSettingsSnapshot(sink=sink, url_value=url_val)
    return _AuditSettingsSnapshot(
        sink=sink,
        url_value=url_val,
        ancillary=tuple(r for r in rows if r[0] != "audit_webhook_url"),
    )


async def _fetch_org_audit_rows(
    session: AsyncSession, organization_id: OrganizationID
) -> Sequence[tuple[str, bytes, bool]]:
    stmt = select(
        OrganizationSetting.key,
        OrganizationSetting.value,
        OrganizationSetting.is_encrypted,
    ).where(
        OrganizationSetting.organization_id == organization_id,
        OrganizationSetting.key.in_(_AUDIT_WEBHOOK_KEYS),
    )
    return (await session.execute(stmt)).tuples().all()


async def _fetch_default_org_audit_settings() -> _AuditSettingsSnapshot:
    """Resolve the default org and read its audit settings in one audit session."""
    async with get_async_session_audit_context_manager() as session:
        org_id = (
            await session.execute(
                select(Organization.id).order_by(Organization.created_at).limit(1)
            )
        ).scalar_one_or_none()
        if org_id is None:
            return _AuditSettingsSnapshot(sink="organization", url_value=None)
        rows = await _fetch_org_audit_rows(session, org_id)
    return _snapshot_from_rows("organization", rows)


@alru_cache(ttl=30)
async def _get_audit_settings_cached(
    sink: AuditSink, organization_id: OrganizationID | None
) -> _AuditSettingsSnapshot:
    """Load and cache all five audit_webhook_* settings per (sink, org)."""
    logger.debug("Audit setting cache miss", sink=sink)
    if sink == "platform":
        async with get_async_session_audit_context_manager() as session:
            stmt = select(
                PlatformSetting.key, PlatformSetting.value, PlatformSetting.is_encrypted
            ).where(PlatformSetting.key.in_(_AUDIT_WEBHOOK_KEYS))
            rows = (await session.execute(stmt)).tuples().all()
    elif organization_id is None:
        return _AuditSettingsSnapshot(sink=sink, url_value=None)
    else:
        async with get_async_session_audit_context_manager() as session:
            rows = await _fetch_org_audit_rows(session, organization_id)
    return _snapshot_from_rows(sink, rows)


def clear_audit_setting_cache(
    *,
    sink: AuditSink | None = None,
    organization_id: OrganizationID | None = None,
) -> None:
    """Make committed audit setting changes visible to the next event."""
    if sink == "platform":
        _get_audit_settings_cached.cache_invalidate("platform", None)
    elif sink == "organization" and organization_id is not None:
        _get_audit_settings_cached.cache_invalidate("organization", organization_id)
    else:
        _get_audit_settings_cached.cache_clear()


_AUDIT_WEBHOOK_TEST_TIMEOUT_SECONDS = 5.0

_TEST_HEADER = "X-Tracecat-Test"


class AuditWebhookNotConfiguredError(Exception):
    """Raised when an audit webhook test is requested without a sink."""


class AuditWebhookUrlNotAllowedError(Exception):
    """Raised when a probe URL resolves to a non-public address."""


class AuditService(BaseService):
    """Stream user-driven events to an audit webhook if configured.

    This service accepts an optional role to support both:
    - Platform operations (PlatformRole - no org/workspace context)
    - Org-scoped operations (Role - with org context)

    The role is used for audit attribution (who performed the action).
    """

    service_name = "audit"
    role: AuditableRole | None

    def _init_audit_state(
        self,
        role: AuditableRole | None,
        audit_sink: AuditSink | None,
        *,
        has_session: bool,
    ) -> None:
        self.role = role or ctx_role.get()
        self.audit_sink = audit_sink or (
            "platform" if isinstance(self.role, PlatformRole) else "organization"
        )
        self._has_session = has_session
        self._last_actor_label: str | None = None

    def __init__(
        self,
        session: AsyncSession,
        role: AuditableRole | None = None,
        *,
        audit_sink: AuditSink | None = None,
    ):
        super().__init__(session)
        self._init_audit_state(role, audit_sink, has_session=True)

    @classmethod
    def without_session(
        cls,
        role: AuditableRole | None = None,
        *,
        audit_sink: AuditSink | None = None,
    ) -> Self:
        """Create an AuditService without a main-pool session (audit pool only)."""
        svc = cls.__new__(cls)
        svc.logger = logger.bind(service=cls.service_name)
        svc._init_audit_state(role, audit_sink, has_session=False)
        return svc

    @classmethod
    @asynccontextmanager
    async def with_session(
        cls,
        role: AuditableRole | None = None,
        *,
        session: AsyncSession | None = None,
        audit_sink: AuditSink | None = None,
    ) -> AsyncGenerator[Self, None]:
        """Create an AuditService instance with a database session.

        Override BaseService.with_session to accept optional role parameter.
        Accepts both Role (org-scoped) and PlatformRole (platform-scoped).
        """
        if session is not None:
            yield cls(session, role=role, audit_sink=audit_sink)
        else:
            async with get_async_session_context_manager() as session:
                yield cls(session, role=role, audit_sink=audit_sink)

    async def _get_audit_snapshot(self) -> _AuditSettingsSnapshot:
        """Read one consistent settings snapshot for an audit event."""
        if self.audit_sink == "organization":
            if not isinstance(self.role, Role):
                return _AuditSettingsSnapshot(sink="organization", url_value=None)
            if self.role.organization_id is None:
                return await _fetch_default_org_audit_settings()
            return await _get_audit_settings_cached(
                "organization", self.role.organization_id
            )
        return await _get_audit_settings_cached("platform", None)

    @staticmethod
    def _decode_from_snapshot(
        snapshot: _AuditSettingsSnapshot, key: str, *, default: Any = None
    ) -> Any | None:
        if key == "audit_webhook_url":
            value = snapshot.url_value
        else:
            raw = next(((v, e) for k, v, e in snapshot.ancillary if k == key), None)
            value = (
                _decode_audit_value(snapshot.sink, key, raw[0], is_encrypted=raw[1])
                if raw is not None
                else None
            )
        return default if value is None and default is not None else value

    async def _get_audit_setting(
        self,
        key: str,
        *,
        default: Any = None,
        snapshot: _AuditSettingsSnapshot | None = None,
    ) -> Any | None:
        """Fetch an audit setting from a snapshot (or a fresh read if omitted)."""
        snap = snapshot if snapshot is not None else await self._get_audit_snapshot()
        return self._decode_from_snapshot(snap, key, default=default)

    def _extract_webhook_url(self, snapshot: _AuditSettingsSnapshot) -> str | None:
        value = snapshot.url_value
        if value is None:
            return None
        if not isinstance(value, str):
            self.logger.warning(
                "audit_webhook_url must be a string",
                value_type=type(value),
            )
            return None
        return value.strip() or None

    async def _get_webhook_url(self) -> str | None:
        """Fetch the configured audit webhook URL."""
        return self._extract_webhook_url(await self._get_audit_snapshot())

    async def _resolve_config(
        self,
        *,
        webhook_url: str,
        snapshot: _AuditSettingsSnapshot | None = None,
    ) -> AuditWebhookConfig:
        """Resolve loosely typed stored settings into one delivery config."""
        snap = snapshot if snapshot is not None else await self._get_audit_snapshot()
        custom_headers = self._decode_from_snapshot(
            snap, "audit_webhook_custom_headers"
        )
        if custom_headers is not None and not isinstance(custom_headers, dict):
            self.logger.warning(
                "audit_webhook_custom_headers must be a dict",
                value_type=type(custom_headers),
            )
            custom_headers = None

        custom_payload = self._decode_from_snapshot(
            snap, "audit_webhook_custom_payload"
        )
        if custom_payload is not None and not isinstance(custom_payload, dict):
            self.logger.warning(
                "audit_webhook_custom_payload must be a dict",
                value_type=type(custom_payload),
            )
            custom_payload = None

        verify_ssl = self._decode_from_snapshot(
            snap, "audit_webhook_verify_ssl", default=True
        )
        if not isinstance(verify_ssl, bool):
            self.logger.warning(
                "audit_webhook_verify_ssl must be a bool",
                value_type=type(verify_ssl),
            )
            verify_ssl = True

        payload_attribute = self._decode_from_snapshot(
            snap, "audit_webhook_payload_attribute"
        )
        if payload_attribute is not None and not isinstance(payload_attribute, str):
            self.logger.warning(
                "audit_webhook_payload_attribute must be a string",
                value_type=type(payload_attribute),
            )
            payload_attribute = None
        elif payload_attribute is not None:
            payload_attribute = payload_attribute.strip() or None

        return AuditWebhookConfig(
            webhook_url=webhook_url,
            custom_headers=custom_headers,
            custom_payload=custom_payload,
            verify_ssl=verify_ssl,
            payload_attribute=payload_attribute,
        )

    async def _build_delivery(
        self,
        *,
        webhook_url: str,
        payload: AuditEvent,
        snapshot: _AuditSettingsSnapshot | None = None,
    ) -> _AuditDelivery:
        """Resolve webhook settings and assemble the request body.

        Runs while the request session is live; the returned delivery needs no
        session and is safe to post from a detached background task.
        """
        config = await self._resolve_config(webhook_url=webhook_url, snapshot=snapshot)
        return self._assemble_delivery(config=config, payload=payload)

    @staticmethod
    def _assemble_delivery(
        *,
        config: AuditWebhookConfig,
        payload: AuditEvent,
    ) -> _AuditDelivery:
        """Assemble a detached delivery from already-resolved settings."""
        event_payload = payload.model_dump(mode="json")
        if config.custom_payload:
            # Custom fields may enrich an event but cannot replace the canonical
            # audit contract with invalid or misleading values.
            event_payload = {**config.custom_payload, **event_payload}
        request_payload: dict[str, Any]
        if config.payload_attribute:
            request_payload = {config.payload_attribute: event_payload}
        else:
            request_payload = event_payload
        return _AuditDelivery(
            webhook_url=config.webhook_url,
            request_payload=request_payload,
            headers=config.custom_headers,
            verify_ssl=config.verify_ssl,
            resource_type=payload.resource_type,
            action=payload.action,
            organization_id=payload.organization_id,
            workspace_id=payload.workspace_id,
        )

    @classmethod
    async def probe_webhook(
        cls,
        *,
        sink: AuditSink,
        organization_id: OrganizationID | None,
        role: AuditableRole,
        settings: AuditSettingsUpdate,
    ) -> AuditWebhookTestResult:
        """Post one marked test event to the submitted webhook configuration.

        Probes the caller-provided settings rather than persisted state, so a
        connection can be tested while it is being configured and a save can be
        verified with exactly the values that were just written. Reuses the
        real payload assembly and delivery headers so a passing probe exercises
        the same request shape as live delivery. Never touches the database.
        """
        webhook_url = (settings.audit_webhook_url or "").strip()
        if not webhook_url:
            raise AuditWebhookNotConfiguredError
        payload_attribute = settings.audit_webhook_payload_attribute
        config = AuditWebhookConfig(
            webhook_url=webhook_url,
            custom_headers=settings.audit_webhook_custom_headers,
            custom_payload=settings.audit_webhook_custom_payload,
            verify_ssl=settings.audit_webhook_verify_ssl,
            payload_attribute=(
                payload_attribute.strip() or None
                if payload_attribute is not None
                else None
            ),
        )

        try:
            async with asyncio.timeout(_AUDIT_WEBHOOK_TEST_TIMEOUT_SECONDS):
                # A probe is a caller-controlled request that echoes the
                # receiver's status, so an unresolved-to-public URL would be an
                # internal-network oracle. Reject before any connection; the
                # error carries no address.
                try:
                    await validate_url_resolves_public_async(webhook_url)
                except DisallowedUrlError as exc:
                    raise AuditWebhookUrlNotAllowedError from exc

                event = cls._build_test_event(
                    sink=sink, organization_id=organization_id, role=role
                )
                delivery = cls._assemble_delivery(config=config, payload=event)

                headers = {
                    key: value
                    for key, value in (delivery.headers or {}).items()
                    if key.lower() != _TEST_HEADER.lower()
                }
                headers[_TEST_HEADER] = "true"

                # Probes share the process-wide socket budget with live
                # delivery; one that cannot get a slot within the wall clock
                # times out instead of queueing without bound.
                async with _get_post_semaphore():
                    async with httpx.AsyncClient(
                        timeout=_AUDIT_WEBHOOK_TEST_TIMEOUT_SECONDS,
                        verify=delivery.verify_ssl,
                    ) as client:
                        # Stream so the receiver's body is never buffered; the
                        # probe only ever reads the status line.
                        async with client.stream(
                            "POST",
                            delivery.webhook_url,
                            json=delivery.request_payload,
                            headers=headers,
                        ) as response:
                            ok = response.is_success
                            receiver_status_code = response.status_code
        except (TimeoutError, httpx.TimeoutException) as exc:
            logger.warning(
                "Audit webhook test timed out",
                sink=sink,
                error_type=type(exc).__name__,
            )
            return AuditWebhookTestResult(ok=False, error_category="timeout")
        except httpx.RequestError as exc:
            logger.warning(
                "Audit webhook test request failed",
                sink=sink,
                error_type=type(exc).__name__,
            )
            return AuditWebhookTestResult(ok=False, error_category="request_error")

        return AuditWebhookTestResult(
            ok=ok,
            receiver_status_code=receiver_status_code,
            error_category=None if ok else "receiver_error",
        )

    @staticmethod
    def _build_test_event(
        *,
        sink: AuditSink,
        organization_id: OrganizationID | None,
        role: AuditableRole,
    ) -> AuditEvent:
        """Build the clearly-marked synthetic event a probe delivers."""
        actor_id = role.actor_id
        if actor_id is None:
            raise ValueError("Audit webhook test requires an auditable actor")
        resource_type = (
            "platform_setting" if sink == "platform" else "organization_setting"
        )
        request_audit = ctx_request_audit.get()
        return AuditEvent(
            organization_id=organization_id,
            workspace_id=role.workspace_id if isinstance(role, Role) else None,
            actor_type=AuditEventActor.USER,
            actor_id=actor_id,
            actor_label=None,
            ip_address=request_audit.client_ip if request_audit is not None else None,
            user_agent=request_audit.user_agent if request_audit is not None else None,
            resource_type=resource_type,
            resource_id=None,
            action="connect",
            status=AuditEventStatus.SUCCESS,
            data={"test": True},
        )

    async def _post_event(
        self,
        *,
        webhook_url: str,
        payload: AuditEvent,
        snapshot: _AuditSettingsSnapshot | None = None,
    ) -> None:
        """Resolve the delivery synchronously, then spawn its delivery task."""
        try:
            delivery = await self._build_delivery(
                webhook_url=webhook_url, payload=payload, snapshot=snapshot
            )
        except Exception as exc:
            # Best-effort: a failed settings lookup must never abort the audited
            # operation, and this path never logs the sink URL.
            self.logger.warning(
                "Failed to resolve audit webhook delivery",
                error_type=type(exc).__name__,
            )
            return
        _spawn_delivery(delivery)

    async def _get_actor_label(self) -> str | None:
        if self.role is None or not self._has_session:
            return None
        # A scim connection has no name of its own; the connection id is the label.
        if isinstance(self.role, Role) and self.role.type == "scim":
            return None
        if isinstance(self.role, Role) and self.role.type == "service_account":
            service_account_id = self.role.service_account_id
            if service_account_id is None:
                return None
            try:
                result = await self.session.execute(
                    select(ServiceAccount).where(
                        ServiceAccount.id == service_account_id
                    )
                )
                if (service_account := result.scalar_one_or_none()) is not None:
                    return service_account.name
            except Exception as exc:
                self.logger.warning(
                    "Failed to fetch service account actor name",
                    error=redact_sensitive_text(str(exc), redact_emails=True),
                )
            return None
        if self.role.user_id is None:
            return None
        actor_label: str | None = None
        try:
            result = await self.session.execute(
                select(User).where(User.id == self.role.user_id)  # ty: ignore[invalid-argument-type] -- role.user_id is narrowed non-None above
            )
            if (user := result.scalar_one_or_none()) is not None:
                actor_label = user.email
        except Exception as exc:
            self.logger.warning(
                "Failed to fetch actor email",
                error=redact_sensitive_text(str(exc), redact_emails=True),
            )
        return actor_label

    def _build_payload(
        self,
        *,
        resource_type: AuditResourceType,
        action: AuditAction,
        resource_id: uuid.UUID | None,
        status: AuditEventStatus,
        actor_label: str | None,
        ip_address: str | None,
        user_agent: str | None,
        data: dict[str, AuditMetadataValue] | None,
    ) -> AuditEvent:
        if self.role is None or self.role.actor_id is None:
            raise ValueError("Audit payload requires an auditable actor")
        # Only org-scoped Role carries org/workspace context; PlatformRole lacks it.
        organization_id = (
            self.role.organization_id if isinstance(self.role, Role) else None
        )
        workspace_id = self.role.workspace_id if isinstance(self.role, Role) else None
        actor_type = AuditEventActor.USER
        if isinstance(self.role, Role):
            if self.role.type == "service_account":
                actor_type = AuditEventActor.SERVICE_ACCOUNT
            elif self.role.type == "scim":
                actor_type = AuditEventActor.SCIM
        return AuditEvent(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=self.role.actor_id,
            actor_label=actor_label,
            resource_type=resource_type,
            resource_id=resource_id,
            action=action,
            status=status,
            ip_address=ip_address,
            user_agent=user_agent,
            data=data,
        )

    async def create_event(
        self,
        *,
        resource_type: AuditResourceType,
        action: AuditAction,
        resource_id: uuid.UUID | None = None,
        status: AuditEventStatus = AuditEventStatus.SUCCESS,
        data: AuditMetadata | None = None,
        include_actor_label: bool = True,
        include_ip_address: bool = True,
        include_user_agent: bool = True,
        actor_label: str | None = None,
    ) -> None:
        """Deliver a privacy-bounded audit event when a sink is configured.

        Generic ``data`` is reduced to stable identifiers, changed-field names,
        and a small set of operational discriminators. Unknown fields are
        dropped. An otherwise allowed field is also dropped if its string value
        contains a recognized credential pattern. Raw function arguments and
        return values are never inspected.

        Actor labels, client IPs, and user agents are separate opt-out fields
        because they are useful for attribution and security investigations but
        contain PII or sensitive client metadata. Stable actor and resource IDs
        remain the preferred identifiers.

        Args:
            resource_type: Type of resource affected by the operation.
            action: Operation performed on the resource.
            resource_id: Stable resource ID, when one is available.
            status: Lifecycle state or outcome of the operation.
            data: Explicitly selected operational metadata. Arbitrary resource
                content, descriptions, inputs, outputs, bodies, headers, and
                secret-bearing values are not accepted by the audit policy.
                Secret and variable names are the only resource names kept.
            include_actor_label: Whether to resolve and include the actor email
                or service-account name. This field contains PII or user-provided
                identifying text.
            include_ip_address: Whether to include the request client IP from
                context. This field is sensitive security metadata.
            include_user_agent: Whether to include the bounded request
                user-agent from context. This field is sensitive security
                metadata and may identify client software or devices.
            actor_label: A fixed label to show instead of resolving one, for
                actors that are not a user or service account, such as
                Tracecat staff acting in a customer organization.
        """

        if self.role is None or self.role.actor_id is None:
            self.logger.debug(
                "Skipping audit log",
                reason="non_auditable_role",
                role_type=self.role.type if self.role is not None else None,
            )
            return

        self._last_actor_label = None
        snapshot = await self._get_audit_snapshot()
        webhook_url = self._extract_webhook_url(snapshot)
        if not webhook_url:
            self.logger.debug("Skipping audit log", reason="webhook_unconfigured")
            return

        if actor_label is None and include_actor_label:
            actor_label = await self._get_actor_label()
        self._last_actor_label = actor_label
        request_audit = ctx_request_audit.get()
        payload = self._build_payload(
            resource_type=resource_type,
            action=action,
            resource_id=resource_id,
            status=status,
            actor_label=actor_label,
            ip_address=(
                request_audit.client_ip
                if include_ip_address and request_audit is not None
                else None
            ),
            user_agent=(
                request_audit.user_agent
                if include_user_agent and request_audit is not None
                else None
            ),
            data=sanitize_audit_metadata(data),
        )
        await self._post_event(
            webhook_url=webhook_url, payload=payload, snapshot=snapshot
        )
        self.logger.debug(
            "Streamed audit event", resource_type=resource_type, action=action
        )
