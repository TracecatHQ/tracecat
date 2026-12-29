"""Tests for dedicated audit-pool settings reads, snapshots, and cache safety."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any, Literal

import httpx
import orjson
import pytest
import respx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import event, literal, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import QueuePool
from tenacity import wait_none

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.agent.litellm import _assert_no_prefork_db_engines
from tracecat.audit import service as audit_mod
from tracecat.audit.logger import audit_log
from tracecat.audit.service import AuditService, clear_audit_setting_cache
from tracecat.auth.secrets import get_db_encryption_key
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.contexts import ctx_role
from tracecat.db import engine as eng_mod
from tracecat.db.engine import (
    get_async_audit_engine,
    get_async_session_audit_context_manager,
    get_async_session_auth_context_manager,
    get_async_session_context_manager,
)
from tracecat.db.models import Organization, OrganizationSetting, PlatformSetting, User
from tracecat.secrets.encryption import encrypt_value
from tracecat.service import BaseService

pytestmark = pytest.mark.usefixtures("db")

K_URL, K_HDRS = "audit_webhook_url", "audit_webhook_custom_headers"
K_BODY, K_SSL = "audit_webhook_custom_payload", "audit_webhook_verify_ssl"
K_ATTR = "audit_webhook_payload_attribute"


@pytest.fixture(autouse=True)
def _isolate_audit_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_audit_setting_cache()
    monkeypatch.setattr(audit_mod, "_RETRY_WAIT", wait_none())
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(config, "TRACECAT__DB_ENCRYPTION_KEY", key)
    yield
    clear_audit_setting_cache()


async def _flush() -> None:
    loop = asyncio.get_running_loop()
    tasks = [t for t in audit_mod._delivery_tasks if t.get_loop() is loop]
    if tasks:
        await asyncio.gather(*tasks)


async def _wait_gate(gate: asyncio.Event, task: asyncio.Task[Any]) -> None:
    waiter = asyncio.create_task(gate.wait())
    done, _ = await asyncio.wait({waiter, task}, return_when=asyncio.FIRST_COMPLETED)
    if waiter not in done:
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        await task
        raise AssertionError("Task finished before reaching expected gate")


def _count_sql(engine: AsyncEngine, table: str) -> list[str]:
    stmts: list[str] = []
    event.listen(
        engine.sync_engine,
        "before_cursor_execute",
        lambda _c, _cur, s, *_: stmts.append(s) if table in s else None,
    )
    return stmts


def _encode(value: Any, *, enc: bool, key: str | None = None) -> bytes:
    raw = orjson.dumps(value)
    return encrypt_value(raw, key=key or get_db_encryption_key()) if enc else raw


def _role(org_id: uuid.UUID | None, uid: uuid.UUID) -> Role:
    return Role(
        type="user",
        organization_id=org_id,
        user_id=uid,
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


def _svc(role: Role | PlatformRole) -> AuditService:
    return AuditService.without_session(role=role)


async def _emit(
    role: Role | PlatformRole,
    *,
    rtype: Literal["workflow", "platform_setting"] = "workflow",
    actor: bool = False,
) -> None:
    await _svc(role).create_event(
        resource_type=rtype, action="update", include_actor_label=actor
    )
    await _flush()


class _DbHarness:
    def __init__(self, main: AsyncEngine, audit: AsyncEngine):
        self.main, self.audit = main, audit
        self.checkouts = self.in_use = self.overlaps = 0
        self._orgs: list[tuple[uuid.UUID, bool]] = []
        self._users: list[uuid.UUID] = []
        self._platform = False

    async def seed_org(
        self,
        settings: dict[str, tuple[Any, bool]] | None = None,
        *,
        url: str | None = None,
        org_id: uuid.UUID | None = None,
        create_org: bool = True,
        key: str | None = None,
    ) -> tuple[uuid.UUID, uuid.UUID, str]:
        oid, uid = org_id or uuid.uuid4(), uuid.uuid4()
        email = f"audit-{uid.hex[:8]}@example.test"
        async with AsyncSession(self.main, expire_on_commit=False) as s:
            if create_org:
                slug = f"org-{oid.hex[:8]}"
                s.add(Organization(id=oid, name=slug, slug=slug))
            s.add(User(id=uid, email=email, hashed_password="x"))
            await s.commit()
        self._orgs.append((oid, create_org))
        self._users.append(uid)
        merged = {**(settings or {}), **({K_URL: (url, True)} if url else {})}
        if merged:
            await self.put_org_settings(oid, merged, key=key)
        return oid, uid, email

    async def put_org_settings(
        self,
        oid: uuid.UUID,
        settings: dict[str, tuple[Any, bool]],
        *,
        key: str | None = None,
    ) -> None:
        async with AsyncSession(self.main, expire_on_commit=False) as s:
            for k, (val, enc) in settings.items():
                raw = _encode(val, enc=enc, key=key)
                ins = pg_insert(OrganizationSetting).values(
                    organization_id=oid,
                    key=k,
                    value=raw,
                    value_type="json",
                    is_encrypted=enc,
                )
                await s.execute(
                    ins.on_conflict_do_update(
                        index_elements=["organization_id", "key"],
                        set_={"value": raw, "is_encrypted": enc},
                    )
                )
            await s.commit()

    async def seed_platform(self, settings: dict[str, tuple[Any, bool]]) -> None:
        self._platform = True
        async with AsyncSession(self.main, expire_on_commit=False) as s:
            s.add_all(
                PlatformSetting(
                    key=k, value=_encode(v, enc=e), value_type="json", is_encrypted=e
                )
                for k, (v, e) in settings.items()
            )
            await s.commit()

    async def cleanup(self) -> None:
        oids = [oid for oid, _ in self._orgs]
        del_oids = [oid for oid, rm in self._orgs if rm]
        async with AsyncSession(self.main, expire_on_commit=False) as s:
            for vals, sql in (
                (
                    oids,
                    "DELETE FROM organization_settings WHERE organization_id = ANY(:v)",
                ),
                (del_oids, "DELETE FROM organization WHERE id = ANY(:v)"),
                (self._users, 'DELETE FROM "user" WHERE id = ANY(:v)'),
            ):
                if vals:
                    await s.execute(text(sql), {"v": vals})
            if self._platform:
                await s.execute(
                    text(
                        "DELETE FROM platform_settings WHERE key LIKE 'audit_webhook_%'"
                    )
                )
            await s.commit()


@pytest.fixture
async def audit_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_DbHarness]:
    """Isolated main (size=1) and audit (size=2) engines; both disposed on teardown."""
    url = TEST_DB_CONFIG.test_url
    main = create_async_engine(url, pool_size=1, max_overflow=0, pool_timeout=0.25)
    audit = create_async_engine(url, pool_size=2, max_overflow=0, pool_timeout=0.5)
    h, pool = _DbHarness(main, audit), main.sync_engine.pool
    orig_get = pool._do_get

    def _track_get(*a: Any, **kw: Any) -> Any:
        h.overlaps += int(h.in_use >= 1)
        return orig_get(*a, **kw)

    def _on_co(*_: Any) -> None:
        h.checkouts += 1
        h.in_use += 1

    monkeypatch.setattr(pool, "_do_get", _track_get)
    event.listen(main.sync_engine, "checkout", _on_co)
    event.listen(
        main.sync_engine,
        "checkin",
        lambda *_: setattr(h, "in_use", max(0, h.in_use - 1)),
    )
    prev = (eng_mod._async_engine, eng_mod._async_audit_engine)
    monkeypatch.setattr(eng_mod, "_async_engine", main)
    monkeypatch.setattr(eng_mod, "_async_audit_engine", audit)
    try:
        yield h
    finally:
        await h.cleanup()
        monkeypatch.setattr(eng_mod, "_async_engine", prev[0])
        monkeypatch.setattr(eng_mod, "_async_audit_engine", prev[1])
        await audit.dispose()
        await main.dispose()


class _SampleService(BaseService):
    service_name = "sample_audit"

    def __init__(self, session: AsyncSession, role: Role) -> None:
        super().__init__(session)
        self.role = role

    @audit_log(resource_type="workflow", action="update")
    async def run(self, workflow_id: uuid.UUID, *, fail: bool = False) -> str:
        del workflow_id
        if fail:
            await self.session.execute(text("SELECT 1 / 0"))
        return "ok"


@respx.mock
@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "configured"),
    [
        ("success", True),
        ("success", False),
        ("failure", True),
        ("failure", False),
        ("failure_no_org", True),
        ("failure_attempt_err", True),
    ],
)
async def test_pool_of_one_caller_session_held_never_checks_out_second_main_conn(
    monkeypatch: pytest.MonkeyPatch, audit_db: _DbHarness, mode: str, configured: bool
) -> None:
    """Success, failure, org-less role, and failed-ATTEMPT never wait on a 2nd main conn."""
    url = f"https://audit-sink.example.test/{mode}" if configured else None
    route = respx.post(url).mock(return_value=httpx.Response(200)) if url else None

    use_default = mode == "failure_no_org"
    default_org: uuid.UUID | None = None
    if use_default:
        async with AsyncSession(audit_db.main, expire_on_commit=False) as s:
            q = select(Organization.id).order_by(Organization.created_at).limit(1)
            default_org = (await s.execute(q)).scalar_one()
    extra = (
        {
            K_HDRS: ({"X-Audit-Token": "tok"}, True),
            K_BODY: ({"env": "test"}, True),
            K_SSL: (False, False),
            K_ATTR: ("event", False),
        }
        if configured
        else None
    )
    oid, uid, email = await audit_db.seed_org(
        extra, url=url, org_id=default_org, create_org=not use_default
    )
    role = _role(None if use_default else oid, uid)

    if mode == "failure_attempt_err":
        orig, tripped = AuditService.create_event, False

        async def fail_attempt(self: AuditService, *a: Any, **kw: Any) -> None:
            nonlocal tripped
            if not tripped:
                tripped = True
                raise RuntimeError("transient attempt failure")
            await orig(self, *a, **kw)

        monkeypatch.setattr(AuditService, "create_event", fail_attempt)

    audit_db.checkouts = audit_db.overlaps = 0
    audit_q = _count_sql(audit_db.audit, "organization_settings")
    main_q = _count_sql(audit_db.main, "organization_settings")

    token = ctx_role.set(role)
    try:
        async with get_async_session_context_manager() as caller_session:
            svc = _SampleService(caller_session, role)
            if mode == "success":
                assert await svc.run(uuid.uuid4()) == "ok"
            else:
                with pytest.raises(Exception, match="division by zero"):
                    await svc.run(uuid.uuid4(), fail=True)
            await _flush()
    finally:
        ctx_role.reset(token)

    assert (audit_db.overlaps, audit_db.checkouts, main_q) == (0, 1, [])
    assert len(audit_q) == (2 if use_default else 1)
    if configured:
        assert route is not None
        payloads = [orjson.loads(c.request.content)["event"] for c in route.calls]
        expected = {
            "success": ["ATTEMPT", "SUCCESS"],
            "failure_attempt_err": ["FAILURE"],
        }.get(mode, ["ATTEMPT", "FAILURE"])
        assert sorted(p["status"] for p in payloads) == expected
        label = None if mode == "failure_attempt_err" else email
        assert all(p["actor_label"] == label for p in payloads)
        assert payloads[0]["env"] == "test"
        assert route.calls[0].request.headers["X-Audit-Token"] == "tok"


@respx.mock
@pytest.mark.anyio
async def test_decryption_errors_and_missing_key_match_main_semantics(
    monkeypatch: pytest.MonkeyPatch, audit_db: _DbHarness
) -> None:
    """Valid URL + corrupt org headers is caught in delivery; platform warns on missing key."""
    other_key = Fernet.generate_key().decode()
    plat_url = "https://platform-plain.example.test/audit"
    plat_route = respx.post(plat_url).mock(return_value=httpx.Response(200))

    o1, u1, _ = await audit_db.seed_org(url="https://good.example.test/audit")
    await audit_db.put_org_settings(o1, {K_HDRS: ({"X-S": "s"}, True)}, key=other_key)
    o2, u2, _ = await audit_db.seed_org({K_HDRS: ({"X-S": "s"}, True)}, key=other_key)
    o3, u3, _ = await audit_db.seed_org(url="https://bad.example.test", key=other_key)
    await audit_db.seed_platform(
        {K_URL: (plat_url, False), K_HDRS: ({"X-P": "s"}, True)}
    )

    # Direct create_event() with valid URL + corrupt org headers must NOT raise.
    await _emit(_role(o1, u1))
    assert await _svc(_role(o2, u2))._get_webhook_url() is None
    for _ in range(2):
        with pytest.raises(InvalidToken):
            await _svc(_role(o3, u3))._get_webhook_url()

    monkeypatch.setattr(config, "TRACECAT__DB_ENCRYPTION_KEY", "")
    plat = PlatformRole(type="user", user_id=u1, service_id="tracecat-api")
    await _emit(plat, rtype="platform_setting")
    assert plat_route.call_count == 1
    assert "X-P" not in plat_route.calls[0].request.headers


@respx.mock
@pytest.mark.anyio
async def test_single_snapshot_per_event_and_immutable_cache_across_rotation(
    monkeypatch: pytest.MonkeyPatch, audit_db: _DbHarness
) -> None:
    """Clearing cache between URL lookup and delivery never mixes old URL with new settings."""
    old_url, new_url = "https://old.example.test/a", "https://new.example.test/a"
    old_route = respx.post(old_url).mock(return_value=httpx.Response(200))
    new_route = respx.post(new_url).mock(return_value=httpx.Response(200))

    def _cfg(tag: str, url: str, ssl: bool) -> dict[str, tuple[Any, bool]]:
        return {
            K_URL: (url, True),
            K_HDRS: ({"X-Auth": tag}, True),
            K_BODY: ({"nested": {"gen": tag}}, True),
            K_SSL: (ssl, False),
            K_ATTR: (f"{tag}_wrap", False),
        }

    oid, uid, _ = await audit_db.seed_org(_cfg("old", old_url, False))
    role = _role(oid, uid)
    svc = _svc(role)
    assert await svc._get_webhook_url() == old_url
    cfg1 = await svc._resolve_config(webhook_url=old_url)
    assert cfg1.custom_headers is not None and cfg1.custom_payload is not None
    cfg1.custom_headers["X-Auth"] = cfg1.custom_payload["nested"]["gen"] = "mutated"
    cfg2 = await svc._resolve_config(webhook_url=old_url)
    assert (cfg2.custom_headers, cfg2.custom_payload) == (
        {"X-Auth": "old"},
        {"nested": {"gen": "old"}},
    )

    seen_verify: dict[str, bool] = {}
    orig_deliver = audit_mod._deliver

    async def rec_deliver(delivery: Any) -> None:
        seen_verify[delivery.webhook_url] = delivery.verify_ssl
        await orig_deliver(delivery)

    paused_a, release_a = asyncio.Event(), asyncio.Event()

    async def pause_event_a(_self: AuditService) -> str:
        paused_a.set()
        await release_a.wait()
        return "actor-a@example.test"

    monkeypatch.setattr(audit_mod, "_deliver", rec_deliver)
    monkeypatch.setattr(AuditService, "_get_actor_label", pause_event_a)

    # Reuse ONE AuditService instance across concurrent events A and B:
    # pause A after its URL read, rotate settings, let B finish, then release A.
    event_a = asyncio.create_task(
        svc.create_event(resource_type="workflow", action="update")
    )
    await _wait_gate(paused_a, event_a)

    await audit_db.put_org_settings(oid, _cfg("new", new_url, True))
    clear_audit_setting_cache(sink="organization", organization_id=oid)

    await svc.create_event(
        resource_type="workflow", action="update", include_actor_label=False
    )
    release_a.set()
    await event_a
    await _flush()

    for route, tag in ((old_route, "old"), (new_route, "new")):
        assert route.call_count == 1
        req = route.calls[0].request
        assert req.headers["X-Auth"] == tag
        assert orjson.loads(req.content)[f"{tag}_wrap"]["nested"] == {"gen": tag}
    assert seen_verify == {old_url: False, new_url: True}


@pytest.mark.anyio
async def test_targeted_cache_clear_evicts_only_updated_organization(
    audit_db: _DbHarness,
) -> None:
    """Clearing org A leaves org B and the platform sink cached."""
    org_a, ua, _ = await audit_db.seed_org(url="https://a.test")
    org_b, ub, _ = await audit_db.seed_org(url="https://b.test")
    await audit_db.seed_platform({K_URL: ("https://p.test", True)})
    ra, rb = _role(org_a, ua), _role(org_b, ub)
    plat = PlatformRole(type="user", user_id=ua, service_id="tracecat-api")
    org_q = _count_sql(audit_db.audit, "organization_settings")
    plat_q = _count_sql(audit_db.audit, "platform_settings")

    assert all([await _svc(r)._get_webhook_url() for r in (ra, rb, plat)])
    assert (len(org_q), len(plat_q)) == (2, 1)

    clear_audit_setting_cache(sink="organization", organization_id=org_a)
    assert all([await _svc(r)._get_webhook_url() for r in (rb, plat)])
    assert (len(org_q), len(plat_q)) == (2, 1)
    assert await _svc(ra)._get_webhook_url()
    assert (len(org_q), len(plat_q)) == (3, 1)


@respx.mock
@pytest.mark.anyio
async def test_failed_audit_settings_read_is_never_cached(
    monkeypatch: pytest.MonkeyPatch, audit_db: _DbHarness
) -> None:
    """A transient DB failure on cold cache is never cached; the next read succeeds."""
    url = "https://retry-after-fail.example.test/audit"
    route = respx.post(url).mock(return_value=httpx.Response(200))
    oid, uid, _ = await audit_db.seed_org(url=url)
    role = _role(oid, uid)
    orig_cm, should_fail = audit_mod.get_async_session_audit_context_manager, True

    @contextlib.asynccontextmanager
    async def flaky() -> AsyncIterator[AsyncSession]:
        nonlocal should_fail
        if should_fail:
            should_fail = False
            raise OperationalError("SELECT 1", {}, Exception("db down"))
        async with orig_cm() as session:
            yield session

    monkeypatch.setattr(audit_mod, "get_async_session_audit_context_manager", flaky)
    with pytest.raises(OperationalError):
        await _svc(role)._get_webhook_url()
    await _emit(role)
    assert route.call_count == 1


@pytest.mark.anyio
async def test_invalidation_race_inflight_load_does_not_repopulate_old_value(
    monkeypatch: pytest.MonkeyPatch, audit_db: _DbHarness
) -> None:
    """A load started before clear_audit_setting_cache() must not leave its old value cached."""
    old_url, new_url = "https://old.example.test/a", "https://new.example.test/a"
    oid, uid, _ = await audit_db.seed_org(url=old_url)
    role = _role(oid, uid)
    paused, release = asyncio.Event(), asyncio.Event()
    orig_cm, calls = audit_mod.get_async_session_audit_context_manager, 0

    @contextlib.asynccontextmanager
    async def gated() -> AsyncIterator[AsyncSession]:
        nonlocal calls
        calls += 1
        first = calls == 1
        async with orig_cm() as session:
            yield session
            if first:
                paused.set()
                await release.wait()

    monkeypatch.setattr(audit_mod, "get_async_session_audit_context_manager", gated)
    in_flight = asyncio.create_task(_svc(role)._get_webhook_url())
    await _wait_gate(paused, in_flight)

    await audit_db.put_org_settings(oid, {K_URL: (new_url, True)})
    clear_audit_setting_cache(sink="organization", organization_id=oid)

    replacement = asyncio.create_task(_svc(role)._get_webhook_url())
    assert await replacement == new_url
    release.set()
    assert await in_flight == old_url
    assert await _svc(role)._get_webhook_url() == new_url


@pytest.mark.anyio
async def test_full_audit_pool_delays_only_audit_reads_not_main_or_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full audit pool (2/0, -audit) delays only audit reads, never main or auth checkouts."""
    monkeypatch.setattr(config, "TRACECAT__DB_POOL_TIMEOUT", 5)
    prev_audit = eng_mod._async_audit_engine
    monkeypatch.setattr(eng_mod, "_async_audit_engine", None)
    audit_engine = get_async_audit_engine()
    try:
        pool = audit_engine.sync_engine.pool
        assert isinstance(pool, QueuePool)
        assert (pool.size(), pool._max_overflow) == (2, 0)
        with pytest.raises(RuntimeError, match="before fork"):
            _assert_no_prefork_db_engines()

        queued, orig_get = asyncio.Event(), pool._do_get

        def _signal_get(*a: Any, **kw: Any) -> Any:
            if pool.checkedout() >= 2:
                queued.set()
            return orig_get(*a, **kw)

        monkeypatch.setattr(pool, "_do_get", _signal_get)
        harness = _DbHarness(audit_engine, audit_engine)
        oid, uid, _ = await harness.seed_org(url="https://bulkhead.example.test/a")
        try:
            role = _role(oid, uid)
            async with (
                get_async_session_audit_context_manager() as s1,
                get_async_session_audit_context_manager(),
            ):
                q = text("SELECT current_setting('application_name')")
                assert (await s1.execute(q)).scalar_one().endswith("-audit")
                assert pool.checkedout() == 2

                blocked = asyncio.create_task(_svc(role)._get_webhook_url())
                await _wait_gate(queued, blocked)
                assert not blocked.done()

                async with get_async_session_context_manager() as main_s:
                    assert (await main_s.execute(text("SELECT 1"))).scalar_one() == 1
                async with get_async_session_auth_context_manager() as auth_s:
                    assert (await auth_s.execute(select(literal(1)))).scalar_one() == 1
                assert not blocked.done()

            assert await blocked == "https://bulkhead.example.test/a"
        finally:
            await harness.cleanup()
    finally:
        monkeypatch.setattr(eng_mod, "_async_audit_engine", prev_audit)
        await audit_engine.dispose()
