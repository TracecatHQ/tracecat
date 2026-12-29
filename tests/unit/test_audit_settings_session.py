"""Tests for dedicated audit-pool settings reads, caching, and failure path."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import orjson
import pytest
import respx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import event, literal, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import QueuePool
from tenacity import wait_none

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.agent.litellm import _assert_no_prefork_db_engines
from tracecat.audit import service as audit_service_module
from tracecat.audit.logger import audit_log
from tracecat.audit.service import AuditService, clear_audit_setting_cache
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.contexts import ctx_role
from tracecat.db import engine as db_engine_module
from tracecat.db.engine import (
    get_async_audit_engine,
    get_async_session_audit_context_manager,
    get_async_session_auth_context_manager,
    get_async_session_context_manager,
    reset_async_engine,
)
from tracecat.db.models import Organization, OrganizationSetting, PlatformSetting, User
from tracecat.secrets.encryption import encrypt_value
from tracecat.service import BaseService

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def _isolate_audit_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_audit_setting_cache()
    monkeypatch.setattr(audit_service_module, "_RETRY_WAIT", wait_none())
    monkeypatch.setattr(
        config,
        "TRACECAT__DB_ENCRYPTION_KEY",
        Fernet.generate_key().decode(),
    )
    yield
    clear_audit_setting_cache()


async def _flush_audit_deliveries() -> None:
    loop = asyncio.get_running_loop()
    tasks = [t for t in audit_service_module._delivery_tasks if t.get_loop() is loop]
    if tasks:
        await asyncio.gather(*tasks)


@dataclass
class _PoolCheckoutStats:
    total_checkouts: int = 0
    in_use: int = 0
    max_concurrent: int = 0
    overlapping_attempts: int = 0


def _attach_pool_tracker(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> _PoolCheckoutStats:
    """Count checkouts and detect any overlapping checkout attempt on the pool."""
    stats = _PoolCheckoutStats()
    pool = engine.sync_engine.pool
    orig_do_get = pool._do_get

    def tracked_do_get(*args: Any, **kwargs: Any) -> Any:
        if stats.in_use >= 1:
            stats.overlapping_attempts += 1
        return orig_do_get(*args, **kwargs)

    monkeypatch.setattr(pool, "_do_get", tracked_do_get)

    @event.listens_for(engine.sync_engine, "checkout")
    def _on_checkout(*_args: Any) -> None:
        stats.total_checkouts += 1
        stats.in_use += 1
        if stats.in_use > stats.max_concurrent:
            stats.max_concurrent = stats.in_use

    @event.listens_for(engine.sync_engine, "checkin")
    def _on_checkin(*_args: Any) -> None:
        stats.in_use = max(0, stats.in_use - 1)

    return stats


def _attach_sql_counter(engine: AsyncEngine, table_name: str) -> list[str]:
    """Record SQL statements mentioning ``table_name`` executed on ``engine``."""
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _before_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        *_rest: Any,
    ) -> None:
        if table_name in statement:
            statements.append(statement)

    return statements


@contextlib.asynccontextmanager
async def _single_conn_main_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncEngine, _PoolCheckoutStats, AsyncEngine]]:
    """Patch main engine to QueuePool(size=1, overflow=0) and track the audit engine."""
    main_engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.25,
    )
    audit_engine = create_async_engine(
        TEST_DB_CONFIG.test_url,
        pool_size=2,
        max_overflow=0,
        pool_timeout=0.5,
    )
    stats = _attach_pool_tracker(main_engine, monkeypatch)
    monkeypatch.setattr(db_engine_module, "_async_engine", main_engine)
    monkeypatch.setattr(db_engine_module, "_async_audit_engine", audit_engine)
    try:
        yield main_engine, stats, audit_engine
    finally:
        monkeypatch.setattr(db_engine_module, "_async_engine", None)
        monkeypatch.setattr(db_engine_module, "_async_audit_engine", None)
        await audit_engine.dispose()
        await main_engine.dispose()


def _encode_setting(value: Any, *, encrypted: bool, key: str | None = None) -> bytes:
    raw = orjson.dumps(value)
    if encrypted:
        return encrypt_value(raw, key=key or get_db_encryption_key())
    return raw


async def _seed_org_and_user(
    engine: AsyncEngine,
    *,
    webhook_url: str | None = None,
    custom_headers: dict[str, str] | None = None,
    custom_payload: dict[str, Any] | None = None,
    verify_ssl: bool | None = None,
    payload_attribute: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID, str]:
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    email = f"audit-{user_id.hex[:8]}@example.test"
    async with AsyncSession(engine, expire_on_commit=False) as s:
        s.add(
            Organization(
                id=org_id,
                name=f"org-{org_id.hex[:8]}",
                slug=f"org-{org_id.hex[:8]}",
            )
        )
        s.add(
            User(
                id=user_id,
                email=email,
                hashed_password="x",
                is_active=True,
                is_superuser=False,
                is_verified=True,
            )
        )
        settings_to_insert: list[tuple[str, Any, bool]] = []
        if webhook_url is not None:
            settings_to_insert.append(("audit_webhook_url", webhook_url, True))
        if custom_headers is not None:
            settings_to_insert.append(
                ("audit_webhook_custom_headers", custom_headers, True)
            )
        if custom_payload is not None:
            settings_to_insert.append(
                ("audit_webhook_custom_payload", custom_payload, True)
            )
        if verify_ssl is not None:
            settings_to_insert.append(("audit_webhook_verify_ssl", verify_ssl, False))
        if payload_attribute is not None:
            settings_to_insert.append(
                ("audit_webhook_payload_attribute", payload_attribute, False)
            )
        for key, value, is_encrypted in settings_to_insert:
            s.add(
                OrganizationSetting(
                    organization_id=org_id,
                    key=key,
                    value=_encode_setting(value, encrypted=is_encrypted),
                    value_type="json",
                    is_encrypted=is_encrypted,
                )
            )
        await s.commit()
    return org_id, user_id, email


async def _cleanup_org_and_user(
    engine: AsyncEngine, org_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as s:
        await s.execute(
            text("DELETE FROM organization_settings WHERE organization_id = :org_id"),
            {"org_id": org_id},
        )
        await s.execute(
            text("DELETE FROM organization WHERE id = :org_id"),
            {"org_id": org_id},
        )
        await s.execute(
            text('DELETE FROM "user" WHERE id = :user_id'),
            {"user_id": user_id},
        )
        await s.commit()


async def _cleanup_platform_audit_settings(engine: AsyncEngine) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as s:
        await s.execute(
            text("DELETE FROM platform_settings WHERE key LIKE 'audit_webhook_%'")
        )
        await s.commit()


class _SampleService(BaseService):
    service_name = "sample_audit"

    def __init__(self, session: AsyncSession, role: Role | PlatformRole) -> None:
        super().__init__(session)
        self.role = role

    @audit_log(resource_type="workflow", action="update")
    async def run(self, workflow_id: uuid.UUID, *, abort_and_fail: bool = False) -> str:
        del workflow_id
        if abort_and_fail:
            await self.session.execute(text("SELECT 1 / 0"))
        return "ok"


@respx.mock
@pytest.mark.anyio
@pytest.mark.parametrize("configured", [True, False])
async def test_pool_of_one_caller_session_held_no_second_checkout(
    monkeypatch: pytest.MonkeyPatch,
    configured: bool,
) -> None:
    """Cold cache with a held caller session on a pool of 1 never checks out a 2nd main conn."""
    webhook_url = "https://audit-sink.example.test/events" if configured else None
    route = (
        respx.post(webhook_url).mock(return_value=httpx.Response(200))
        if webhook_url is not None
        else None
    )

    async with _single_conn_main_engine(monkeypatch) as (
        main_engine,
        stats,
        audit_engine,
    ):
        org_id, user_id, email = await _seed_org_and_user(
            main_engine,
            webhook_url=webhook_url,
            custom_headers={"X-Audit-Token": "tok"} if configured else None,
            custom_payload={"env": "test"} if configured else None,
            verify_ssl=False if configured else None,
            payload_attribute="event" if configured else None,
        )
        try:
            role = Role(
                type="user",
                organization_id=org_id,
                user_id=user_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            stats.total_checkouts = 0
            stats.overlapping_attempts = 0
            stats.max_concurrent = 0
            audit_queries = _attach_sql_counter(audit_engine, "organization_settings")
            main_setting_queries = _attach_sql_counter(
                main_engine, "organization_settings"
            )

            token = ctx_role.set(role)
            try:
                async with get_async_session_context_manager() as caller_session:
                    svc = _SampleService(caller_session, role)
                    assert await svc.run(uuid.uuid4()) == "ok"
                    await _flush_audit_deliveries()
            finally:
                ctx_role.reset(token)

            assert stats.overlapping_attempts == 0
            assert stats.max_concurrent == 1
            assert stats.total_checkouts == 1
            assert main_setting_queries == []
            assert len(audit_queries) == 1
            if configured:
                assert route is not None
                assert route.call_count == 2
                statuses = sorted(
                    orjson.loads(call.request.content)["event"]["status"]
                    for call in route.calls
                )
                assert statuses == ["ATTEMPT", "SUCCESS"]
                first = orjson.loads(route.calls[0].request.content)["event"]
                assert first["actor_label"] == email
                assert first["env"] == "test"
                assert route.calls[0].request.headers["X-Audit-Token"] == "tok"
        finally:
            await _cleanup_org_and_user(main_engine, org_id, user_id)


@respx.mock
@pytest.mark.anyio
@pytest.mark.parametrize("configured", [True, False])
async def test_pool_of_one_failure_path_no_second_checkout_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
    configured: bool,
) -> None:
    """Failure path of @audit_log on a pool of 1 never checks out a 2nd main conn and reraises."""
    webhook_url = "https://audit-sink.example.test/fail-events" if configured else None
    route = (
        respx.post(webhook_url).mock(return_value=httpx.Response(200))
        if webhook_url is not None
        else None
    )

    async with _single_conn_main_engine(monkeypatch) as (
        main_engine,
        stats,
        audit_engine,
    ):
        org_id, user_id, email = await _seed_org_and_user(
            main_engine, webhook_url=webhook_url
        )
        try:
            role = Role(
                type="user",
                organization_id=org_id,
                user_id=user_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            stats.total_checkouts = 0
            stats.overlapping_attempts = 0
            stats.max_concurrent = 0
            audit_queries = _attach_sql_counter(audit_engine, "organization_settings")

            token = ctx_role.set(role)
            try:
                async with get_async_session_context_manager() as caller_session:
                    svc = _SampleService(caller_session, role)
                    with pytest.raises(Exception, match="division by zero"):
                        await svc.run(uuid.uuid4(), abort_and_fail=True)
                    await _flush_audit_deliveries()
            finally:
                ctx_role.reset(token)

            assert stats.overlapping_attempts == 0
            assert stats.max_concurrent == 1
            assert stats.total_checkouts == 1
            assert len(audit_queries) == 1
            if configured:
                assert route is not None
                assert route.call_count == 2
                payloads = [orjson.loads(c.request.content) for c in route.calls]
                assert sorted(p["status"] for p in payloads) == ["ATTEMPT", "FAILURE"]
                assert all(p["actor_label"] == email for p in payloads)
        finally:
            await _cleanup_org_and_user(main_engine, org_id, user_id)


@respx.mock
@pytest.mark.anyio
async def test_failure_path_when_attempt_fails_before_label_sends_without_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ATTEMPT fails before getting a label, FAILURE still delivers with actor_label=None and 0 extra main conns."""
    webhook_url = "https://audit-sink.example.test/attempt-failed"
    route = respx.post(webhook_url).mock(return_value=httpx.Response(200))

    async with _single_conn_main_engine(monkeypatch) as (main_engine, stats, _):
        org_id, user_id, _ = await _seed_org_and_user(
            main_engine, webhook_url=webhook_url
        )
        try:
            role = Role(
                type="user",
                organization_id=org_id,
                user_id=user_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            orig_create_event = AuditService.create_event
            attempt_failed = False

            async def fail_first_attempt(
                self: AuditService, *args: Any, **kwargs: Any
            ) -> None:
                nonlocal attempt_failed
                if not attempt_failed:
                    attempt_failed = True
                    raise RuntimeError("transient attempt audit failure")
                await orig_create_event(self, *args, **kwargs)

            monkeypatch.setattr(AuditService, "create_event", fail_first_attempt)
            stats.total_checkouts = 0
            stats.overlapping_attempts = 0
            stats.max_concurrent = 0

            token = ctx_role.set(role)
            try:
                async with get_async_session_context_manager() as caller_session:
                    svc = _SampleService(caller_session, role)
                    with pytest.raises(Exception, match="division by zero"):
                        await svc.run(uuid.uuid4(), abort_and_fail=True)
                    await _flush_audit_deliveries()
            finally:
                ctx_role.reset(token)

            assert stats.overlapping_attempts == 0
            assert stats.total_checkouts == 1
            assert route.call_count == 1
            payload = orjson.loads(route.calls[0].request.content)
            assert payload["status"] == "FAILURE"
            assert payload["actor_label"] is None
        finally:
            await _cleanup_org_and_user(main_engine, org_id, user_id)


@respx.mock
@pytest.mark.anyio
async def test_two_organizations_never_see_each_others_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit organization_id isolates both the SQL query and cache across orgs, ignoring ctx_role."""
    url_a = "https://org-a.example.test/audit"
    url_b = "https://org-b.example.test/audit"
    url_platform = "https://platform.example.test/audit"
    route_a = respx.post(url_a).mock(return_value=httpx.Response(200))
    route_b = respx.post(url_b).mock(return_value=httpx.Response(200))
    route_platform = respx.post(url_platform).mock(return_value=httpx.Response(200))

    async with _single_conn_main_engine(monkeypatch) as (main_engine, _, audit_engine):
        org_a, user_a, _ = await _seed_org_and_user(
            main_engine,
            webhook_url=url_a,
            custom_headers={"X-Org": "A"},
        )
        org_b, user_b, _ = await _seed_org_and_user(
            main_engine,
            webhook_url=url_b,
            custom_headers={"X-Org": "B"},
        )
        async with AsyncSession(main_engine, expire_on_commit=False) as s:
            s.add(
                PlatformSetting(
                    key="audit_webhook_url",
                    value=_encode_setting(url_platform, encrypted=True),
                    value_type="json",
                    is_encrypted=True,
                )
            )
            await s.commit()
        try:
            role_a = Role(
                type="user",
                organization_id=org_a,
                user_id=user_a,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            role_b = Role(
                type="user",
                organization_id=org_b,
                user_id=user_b,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            platform_role = PlatformRole(
                type="user", user_id=user_a, service_id="tracecat-api"
            )
            audit_queries = _attach_sql_counter(audit_engine, "organization_settings")

            # Ambient ctx_role points to org_a while auditing org_b: must still use org_b.
            token = ctx_role.set(role_a)
            try:
                await AuditService.without_session(role=role_b).create_event(
                    resource_type="workflow",
                    action="update",
                    include_actor_label=False,
                )
                await AuditService.without_session(role=role_a).create_event(
                    resource_type="workflow",
                    action="update",
                    include_actor_label=False,
                )
                await AuditService.without_session(role=platform_role).create_event(
                    resource_type="platform_setting",
                    action="update",
                    include_actor_label=False,
                )
                # Second call for org_b hits cache (no extra org_settings query).
                await AuditService.without_session(role=role_b).create_event(
                    resource_type="workflow",
                    action="delete",
                    include_actor_label=False,
                )
                await _flush_audit_deliveries()
            finally:
                ctx_role.reset(token)

            assert len(audit_queries) == 2
            assert route_a.call_count == 1
            assert route_a.calls[0].request.headers["X-Org"] == "A"
            assert route_b.call_count == 2
            assert all(c.request.headers["X-Org"] == "B" for c in route_b.calls)
            assert route_platform.call_count == 1
        finally:
            await _cleanup_platform_audit_settings(main_engine)
            await _cleanup_org_and_user(main_engine, org_a, user_a)
            await _cleanup_org_and_user(main_engine, org_b, user_b)


@respx.mock
@pytest.mark.anyio
async def test_failed_audit_settings_read_is_never_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient DB failure on cold cache is never cached; the next read succeeds."""
    webhook_url = "https://retry-after-fail.example.test/audit"
    route = respx.post(webhook_url).mock(return_value=httpx.Response(200))

    async with _single_conn_main_engine(monkeypatch) as (main_engine, _, _):
        org_id, user_id, _ = await _seed_org_and_user(
            main_engine, webhook_url=webhook_url
        )
        try:
            role = Role(
                type="user",
                organization_id=org_id,
                user_id=user_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            orig_cm = audit_service_module.get_async_session_audit_context_manager
            should_fail = True

            @contextlib.asynccontextmanager
            async def flaky_audit_session() -> AsyncIterator[AsyncSession]:
                nonlocal should_fail
                if should_fail:
                    should_fail = False
                    raise OperationalError("SELECT 1", {}, Exception("db down"))
                async with orig_cm() as session:
                    yield session

            monkeypatch.setattr(
                audit_service_module,
                "get_async_session_audit_context_manager",
                flaky_audit_session,
            )

            with pytest.raises(OperationalError):
                await AuditService.without_session(role=role)._get_webhook_url()

            # Next call must retry the DB read and deliver (failure was not cached).
            await AuditService.without_session(role=role).create_event(
                resource_type="workflow",
                action="update",
                include_actor_label=False,
            )
            await _flush_audit_deliveries()
            assert route.call_count == 1
        finally:
            await _cleanup_org_and_user(main_engine, org_id, user_id)


@pytest.mark.anyio
async def test_decryption_semantics_and_url_first_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Org decrypt errors propagate (uncached); platform decrypt errors warn and yield None; URL decoded first."""
    other_key = Fernet.generate_key().decode()
    async with _single_conn_main_engine(monkeypatch) as (main_engine, _, _):
        # 1. Org with unset URL and undecryptable stale headers: URL-first avoids failing.
        org_unconfigured, user_1, _ = await _seed_org_and_user(main_engine)
        # 2. Org with undecryptable URL: propagates InvalidToken and is not cached.
        org_corrupt, user_2, _ = await _seed_org_and_user(main_engine)
        async with AsyncSession(main_engine, expire_on_commit=False) as s:
            s.add(
                OrganizationSetting(
                    organization_id=org_unconfigured,
                    key="audit_webhook_custom_headers",
                    value=_encode_setting(
                        {"X-Old": "v"}, encrypted=True, key=other_key
                    ),
                    value_type="json",
                    is_encrypted=True,
                )
            )
            s.add(
                OrganizationSetting(
                    organization_id=org_corrupt,
                    key="audit_webhook_url",
                    value=_encode_setting(
                        "https://bad.example.test", encrypted=True, key=other_key
                    ),
                    value_type="json",
                    is_encrypted=True,
                )
            )
            s.add(
                PlatformSetting(
                    key="audit_webhook_url",
                    value=_encode_setting(
                        "https://bad-platform.example.test",
                        encrypted=True,
                        key=other_key,
                    ),
                    value_type="json",
                    is_encrypted=True,
                )
            )
            await s.commit()
        try:
            role_unconfigured = Role(
                type="user",
                organization_id=org_unconfigured,
                user_id=user_1,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            assert (
                await AuditService.without_session(
                    role=role_unconfigured
                )._get_webhook_url()
                is None
            )

            role_corrupt = Role(
                type="user",
                organization_id=org_corrupt,
                user_id=user_2,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            with pytest.raises(InvalidToken):
                await AuditService.without_session(role=role_corrupt)._get_webhook_url()
            # Not cached: still raises InvalidToken on retry.
            with pytest.raises(InvalidToken):
                await AuditService.without_session(role=role_corrupt)._get_webhook_url()

            platform_role = PlatformRole(
                type="user", user_id=user_1, service_id="tracecat-api"
            )
            assert (
                await AuditService.without_session(
                    role=platform_role
                )._get_webhook_url()
                is None
            )
        finally:
            await _cleanup_platform_audit_settings(main_engine)
            await _cleanup_org_and_user(main_engine, org_unconfigured, user_1)
            await _cleanup_org_and_user(main_engine, org_corrupt, user_2)


@pytest.mark.anyio
async def test_invalidation_race_inflight_load_does_not_repopulate_old_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load started before clear_audit_setting_cache() must not leave its old value cached."""
    old_url = "https://old.example.test/audit"
    new_url = "https://new.example.test/audit"

    async with _single_conn_main_engine(monkeypatch) as (main_engine, _, _):
        org_id, user_id, _ = await _seed_org_and_user(main_engine, webhook_url=old_url)
        try:
            role = Role(
                type="user",
                organization_id=org_id,
                user_id=user_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            first_read_paused = asyncio.Event()
            release_first_read = asyncio.Event()
            orig_cm = audit_service_module.get_async_session_audit_context_manager
            call_num = 0

            @contextlib.asynccontextmanager
            async def gated_audit_session() -> AsyncIterator[AsyncSession]:
                nonlocal call_num
                call_num += 1
                is_first = call_num == 1
                async with orig_cm() as session:
                    yield session
                    if is_first:
                        # Pause AFTER the first query read old_url, before returning.
                        first_read_paused.set()
                        await release_first_read.wait()

            monkeypatch.setattr(
                audit_service_module,
                "get_async_session_audit_context_manager",
                gated_audit_session,
            )

            in_flight = asyncio.create_task(
                AuditService.without_session(role=role)._get_webhook_url()
            )
            await first_read_paused.wait()

            # Commit new URL and clear cache while the first load is still in flight.
            async with AsyncSession(main_engine, expire_on_commit=False) as s:
                await s.execute(
                    text(
                        "UPDATE organization_settings SET value = :val "
                        "WHERE organization_id = :org_id AND key = 'audit_webhook_url'"
                    ),
                    {
                        "val": _encode_setting(new_url, encrypted=True),
                        "org_id": org_id,
                    },
                )
                await s.commit()
            clear_audit_setting_cache()

            release_first_read.set()
            assert await in_flight == old_url

            # Subsequent read must see the new URL, not old_url left in cache.
            assert (
                await AuditService.without_session(role=role)._get_webhook_url()
                == new_url
            )
        finally:
            await _cleanup_org_and_user(main_engine, org_id, user_id)


@pytest.mark.anyio
async def test_full_audit_pool_delays_only_audit_reads_not_main_or_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both audit-pool connections are held, main and auth checkouts proceed immediately."""
    monkeypatch.setattr(config, "TRACECAT__DB_POOL_TIMEOUT", 5)
    reset_async_engine()
    audit_engine = get_async_audit_engine()
    try:
        org_id, user_id, _ = await _seed_org_and_user(
            audit_engine, webhook_url="https://bulkhead.example.test/audit"
        )
        try:
            role = Role(
                type="user",
                organization_id=org_id,
                user_id=user_id,
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            )
            audit_pool = audit_engine.sync_engine.pool
            assert isinstance(audit_pool, QueuePool)
            # Occupy both connections of the pool_size=2, max_overflow=0 audit pool.
            async with (
                get_async_session_audit_context_manager(),
                get_async_session_audit_context_manager(),
            ):
                assert audit_pool.checkedout() == 2
                blocked_audit_read = asyncio.create_task(
                    AuditService.without_session(role=role)._get_webhook_url()
                )
                # Let the task reach the audit pool wait.
                for _ in range(10):
                    await asyncio.sleep(0)
                assert not blocked_audit_read.done()

                # Both main-pool and auth-pool checkouts must complete unblocked.
                async with get_async_session_context_manager() as main_session:
                    assert (
                        await main_session.execute(text("SELECT 1"))
                    ).scalar_one() == 1
                async with get_async_session_auth_context_manager() as auth_session:
                    assert (
                        await auth_session.execute(select(literal(1)))
                    ).scalar_one() == 1

                # Audit read is still waiting while both audit conns remain held.
                assert not blocked_audit_read.done()

            # Both audit connections released: the waiting audit read now completes.
            assert await blocked_audit_read == "https://bulkhead.example.test/audit"
        finally:
            await _cleanup_org_and_user(audit_engine, org_id, user_id)
    finally:
        await audit_engine.dispose()
        reset_async_engine()


@pytest.mark.anyio
async def test_audit_engine_configuration_and_lifecycle() -> None:
    """Audit engine is lazy, pool_size=2/overflow=0, suffixed -audit, resettable, and checked pre-fork."""
    reset_async_engine()
    assert db_engine_module._async_audit_engine is None
    engine = get_async_audit_engine()
    try:
        pool = engine.sync_engine.pool
        assert isinstance(pool, QueuePool)
        assert pool.size() == 2
        assert pool._max_overflow == 0
        async with get_async_session_audit_context_manager() as session:
            app_name = (
                await session.execute(
                    text("SELECT current_setting('application_name')")
                )
            ).scalar_one()
        assert app_name.endswith("-audit")
        with pytest.raises(RuntimeError, match="before fork"):
            _assert_no_prefork_db_engines()
    finally:
        await engine.dispose()
        reset_async_engine()
    assert db_engine_module._async_audit_engine is None
