"""Default settings initialization under concurrent PostgreSQL writes."""

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from pydantic_core import to_jsonable_python
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from tracecat_ee.admin.settings.schemas import PlatformAuditSettingsUpdate
from tracecat_ee.admin.settings.service import AdminSettingsService

from tests.database import TEST_DB_CONFIG
from tracecat.audit.service import AuditService
from tracecat.auth.types import PlatformRole, Role
from tracecat.db.models import Organization, OrganizationSetting, PlatformSetting
from tracecat.headers import HeaderPatch
from tracecat.settings.constants import SENSITIVE_SETTINGS_KEYS
from tracecat.settings.schemas import AuditSettingsUpdate, SettingCreate
from tracecat.settings.service import SettingsService

pytestmark = [pytest.mark.anyio, pytest.mark.integration, pytest.mark.usefixtures("db")]


async def test_default_settings_preserve_concurrent_insert() -> None:
    # The normal session fixture uses SERIALIZABLE and an outer transaction.
    # Independent READ COMMITTED transactions exercise production conflict handling.
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url, isolation_level="READ COMMITTED"
    )
    organization_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        organization_id=organization_id,
        scopes=frozenset({"org:settings:update"}),
    )
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as writer,
            AsyncSession(engine, expire_on_commit=False) as initializer,
        ):
            writer.add(
                Organization(
                    id=organization_id,
                    name="Concurrent settings test",
                    slug=f"concurrent-settings-{organization_id.hex}",
                )
            )
            await writer.commit()

            writer_service = SettingsService(writer, role)
            setting = await writer_service._create_org_setting(
                SettingCreate(
                    key="agent_default_model",
                    value="configured-model",
                    is_sensitive=False,
                )
            )
            # Hold the unique key uncommitted so initialization cannot see it.
            await writer.flush()
            initializer_pid = await initializer.scalar(text("SELECT pg_backend_pid()"))
            service = SettingsService(initializer, role)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.init_default_settings())
                try:
                    # Wait for the actual insert conflict, not a timing assumption.
                    async with asyncio.timeout(10):
                        while not await writer.scalar(
                            text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                            {"pid": initializer_pid},
                        ):
                            await asyncio.sleep(0.01)
                finally:
                    await writer.commit()

            settings = list(await service.list_org_settings())
            expected: dict[str, Any] = {}
            for group in service.groups:
                persisted_keys = group.keys()
                for key, value in group():
                    if key in persisted_keys:
                        expected[key] = to_jsonable_python(value)
            expected["agent_default_model"] = "configured-model"
            assert {row.key: service.get_value(row) for row in settings} == expected
            assert {row.key for row in settings if row.is_encrypted} == (
                expected.keys() & SENSITIVE_SETTINGS_KEYS
            )
            persisted = {row.key: (row.id, row.value) for row in settings}
            assert persisted[setting.key] == (setting.id, setting.value)

            # Reinitializing must leave configured values and ciphertext untouched.
            await service.init_default_settings()
            rows = (
                await initializer.scalars(
                    select(OrganizationSetting)
                    .where(OrganizationSetting.organization_id == organization_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
            assert {row.key: (row.id, row.value) for row in rows} == persisted
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                delete(Organization).where(Organization.id == organization_id)
            )
            await cleanup.commit()
        await engine.dispose()


async def _wait_for_lock_wait(
    observer: AsyncSession,
    *,
    blocker_pid: int,
    waiter_pid: int,
    waiter_task: asyncio.Task[object],
) -> None:
    """Wait until PostgreSQL reports waiter_pid is blocked by blocker_pid."""
    async with asyncio.timeout(10):
        while not await observer.scalar(
            text("SELECT :blocker = ANY(pg_blocking_pids(:waiter))"),
            {"blocker": blocker_pid, "waiter": waiter_pid},
        ):
            if waiter_task.done():
                await waiter_task
                pytest.fail("Second update did not wait for the advisory lock")
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("order", ["patch_first", "url_change_first"])
async def test_audit_webhook_url_change_and_header_patch_are_serialized(
    order: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two updates at the same time never leave old headers on a new address."""
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url, isolation_level="READ COMMITTED"
    )
    organization_id = uuid.uuid4()
    role = Role(
        type="service",
        service_id="tracecat-api",
        organization_id=organization_id,
        scopes=frozenset({"org:settings:update"}),
    )
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as first_session,
            AsyncSession(engine, expire_on_commit=False) as second_session,
            AsyncSession(engine, expire_on_commit=False) as observer,
        ):
            observer.add(
                Organization(
                    id=organization_id,
                    name="Concurrent audit webhook test",
                    slug=f"concurrent-audit-{organization_id.hex}",
                )
            )
            await observer.commit()

            setup_service = SettingsService(observer, role)
            await setup_service.init_default_settings()
            await setup_service.update_audit_settings(
                AuditSettingsUpdate(
                    audit_webhook_url="https://old.example.com/audit",
                    audit_webhook_custom_headers={"Authorization": "Bearer old-token"},
                )
            )

            first_service = SettingsService(first_session, role)
            second_service = SettingsService(second_session, role)

            # Preload stale rows into second_session and keep strong references
            # through the race so SQLAlchemy's weak identity map cannot evict them.
            preloaded_rows = list(
                await second_service.list_org_settings(
                    keys={"audit_webhook_url", "audit_webhook_custom_headers"}
                )
            )
            assert {row.key for row in preloaded_rows} == {
                "audit_webhook_url",
                "audit_webhook_custom_headers",
            }
            await second_session.commit()

            first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(first_pid, int) and isinstance(second_pid, int)

            first_read = asyncio.Event()
            release_first = asyncio.Event()
            orig_list = first_service.list_org_settings

            async def _paused_list(*args: Any, **kwargs: Any) -> Any:
                rows = await orig_list(*args, **kwargs)
                first_read.set()
                await release_first.wait()
                return rows

            monkeypatch.setattr(first_service, "list_org_settings", _paused_list)

            patch_params = AuditSettingsUpdate(
                audit_webhook_custom_header_patch=HeaderPatch(
                    set={"X-New": SecretStr("1")}
                )
            )
            url_params = AuditSettingsUpdate(
                audit_webhook_url="https://new.example.com/audit"
            )
            first_params, second_params = (
                (patch_params, url_params)
                if order == "patch_first"
                else (url_params, patch_params)
            )

            async def _run_first() -> None:
                await first_service.update_audit_settings(first_params)

            async def _run_second() -> None:
                await second_service.update_audit_settings(second_params)

            first_task = asyncio.create_task(_run_first())
            await asyncio.wait_for(first_read.wait(), timeout=10)
            second_task = asyncio.create_task(_run_second())
            try:
                await _wait_for_lock_wait(
                    observer,
                    blocker_pid=first_pid,
                    waiter_pid=second_pid,
                    waiter_task=second_task,
                )
            finally:
                release_first.set()

            await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=10)
            assert len(preloaded_rows) == 2

            (
                stored_url,
                stored_headers,
                _,
                _,
            ) = await setup_service.get_stored_audit_webhook_secrets()
            assert stored_url == "https://new.example.com/audit"
            if order == "patch_first":
                assert stored_headers is None
            else:
                assert stored_headers == {"X-New": "1"}
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                delete(Organization).where(Organization.id == organization_id)
            )
            await cleanup.commit()
        await engine.dispose()


@pytest.mark.parametrize("order", ["patch_first", "url_change_first"])
async def test_platform_audit_webhook_url_change_and_header_patch_are_serialized(
    order: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two platform updates at the same time never leave old headers on a new address."""
    monkeypatch.setattr(AuditService, "create_event", AsyncMock())
    engine = create_async_engine(
        TEST_DB_CONFIG.test_url, isolation_level="READ COMMITTED"
    )
    role = PlatformRole(type="user", user_id=uuid.uuid4(), service_id="tracecat-api")
    platform_keys = ("audit_webhook_url", "audit_webhook_custom_headers")
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as first_session,
            AsyncSession(engine, expire_on_commit=False) as second_session,
            AsyncSession(engine, expire_on_commit=False) as observer,
        ):
            setup_service = AdminSettingsService(observer, role)
            await setup_service.update_audit_settings(
                PlatformAuditSettingsUpdate(
                    audit_webhook_url="https://old.example.com/platform-audit",
                    audit_webhook_custom_headers={"Authorization": "Bearer old-token"},
                )
            )

            first_service = AdminSettingsService(first_session, role)
            second_service = AdminSettingsService(second_session, role)
            # Keep strong references to preloaded platform rows through the race.
            preloaded_rows = list(
                (
                    await second_session.scalars(
                        select(PlatformSetting).where(
                            PlatformSetting.key.in_(platform_keys)
                        )
                    )
                ).all()
            )
            assert {row.key for row in preloaded_rows} == set(platform_keys)
            await second_session.commit()

            first_pid = await first_session.scalar(text("SELECT pg_backend_pid()"))
            second_pid = await second_session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(first_pid, int) and isinstance(second_pid, int)

            first_read = asyncio.Event()
            release_first = asyncio.Event()
            orig_get = first_service._get_settings_with_decryption_fallback

            async def _paused_get(*args: Any, **kwargs: Any) -> Any:
                res = await orig_get(*args, **kwargs)
                first_read.set()
                await release_first.wait()
                return res

            monkeypatch.setattr(
                first_service, "_get_settings_with_decryption_fallback", _paused_get
            )

            patch_params = PlatformAuditSettingsUpdate(
                audit_webhook_custom_header_patch=HeaderPatch(
                    set={"X-New": SecretStr("1")}
                )
            )
            url_params = PlatformAuditSettingsUpdate(
                audit_webhook_url="https://new.example.com/platform-audit"
            )
            first_params, second_params = (
                (patch_params, url_params)
                if order == "patch_first"
                else (url_params, patch_params)
            )

            async def _run_first() -> None:
                await first_service.update_audit_settings(first_params)

            async def _run_second() -> None:
                await second_service.update_audit_settings(second_params)

            first_task = asyncio.create_task(_run_first())
            await asyncio.wait_for(first_read.wait(), timeout=10)
            second_task = asyncio.create_task(_run_second())
            try:
                await _wait_for_lock_wait(
                    observer,
                    blocker_pid=first_pid,
                    waiter_pid=second_pid,
                    waiter_task=second_task,
                )
            finally:
                release_first.set()

            await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=10)
            assert len(preloaded_rows) == 2

            (
                stored_url,
                stored_headers,
                _,
                _,
            ) = await setup_service.get_stored_audit_webhook_secrets()
            assert stored_url == "https://new.example.com/platform-audit"
            if order == "patch_first":
                assert stored_headers is None
            else:
                assert stored_headers == {"X-New": "1"}
    finally:
        async with AsyncSession(engine) as cleanup:
            await cleanup.execute(
                delete(PlatformSetting).where(PlatformSetting.key.in_(platform_keys))
            )
            await cleanup.commit()
        await engine.dispose()
