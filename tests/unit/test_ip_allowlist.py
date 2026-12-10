import ipaddress
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import meteorjson as orjson
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from tracecat.auth import ip_allowlist_enforcement
from tracecat.auth.ip_allowlist import (
    IP_ALLOWLIST_ENABLED_KEY,
    IP_ALLOWLISTS_KEY,
    PLATFORM_ADMIN_IP_ALLOWLIST_DENIED_DETAIL,
    OrgIPAllowlist,
    compile_allowlist,
    normalize_cidrs,
    parse_cidr,
    parse_client_ip,
)
from tracecat.contexts import RequestAuditContext, ctx_request_audit
from tracecat.db.models import OrganizationSetting
from tracecat.settings.schemas import (
    IPAllowlist,
    SecuritySettingsUpdate,
    ip_allowlist_cidrs,
    parse_stored_ip_allowlists,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("203.0.113.7", "203.0.113.7/32"),
        ("203.0.113.0/24", "203.0.113.0/24"),
        ("203.0.113.77/24", "203.0.113.0/24"),
        ("2001:db8::1", "2001:db8::1/128"),
        ("2001:db8::/32", "2001:db8::/32"),
        (" 203.0.113.7 ", "203.0.113.7/32"),
    ],
)
def test_parse_cidr_valid(value: str, expected: str) -> None:
    assert parse_cidr(value).with_prefixlen == expected


@pytest.mark.parametrize("value", ["", "not-an-ip", "203.0.113.999", "10.0.0.0/33"])
def test_parse_cidr_invalid(value: str) -> None:
    with pytest.raises(ValueError):
        parse_cidr(value)


def test_normalize_cidrs_dedupes_and_drops_blanks() -> None:
    assert normalize_cidrs(["203.0.113.7", "203.0.113.7/32", "", "  "]) == [
        "203.0.113.7/32"
    ]


def test_security_settings_update_rejects_invalid_cidr() -> None:
    with pytest.raises(ValidationError, match="Invalid IP address or CIDR"):
        SecuritySettingsUpdate(
            ip_allowlists=[IPAllowlist(name="Office", cidrs=["nope"])]
        )


def test_ip_allowlist_rejects_blank_name_and_empty_cidrs() -> None:
    with pytest.raises(ValidationError, match="Name cannot be blank"):
        IPAllowlist(name="   ", cidrs=["203.0.113.7"])
    with pytest.raises(ValidationError, match="At least one IP address"):
        IPAllowlist(name="Office", cidrs=["  "])


def test_security_settings_update_normalizes() -> None:
    params = SecuritySettingsUpdate(
        ip_allowlist_enabled=True,
        ip_allowlists=[
            IPAllowlist(
                name="  VPN ",
                description="  ",
                cidrs=["203.0.113.77/24", "203.0.113.0/24"],
            )
        ],
    )
    allowlist = params.ip_allowlists[0]
    assert allowlist.name == "VPN"
    assert allowlist.description is None
    assert allowlist.cidrs == ["203.0.113.0/24"]
    assert params.cidrs == ["203.0.113.0/24"]


def test_security_settings_update_rejects_duplicate_names() -> None:
    with pytest.raises(ValidationError, match="names must be unique"):
        SecuritySettingsUpdate(
            ip_allowlists=[
                IPAllowlist(name="VPN", cidrs=["203.0.113.7"]),
                IPAllowlist(name="vpn", cidrs=["198.51.100.7"]),
            ]
        )


def test_parse_stored_ip_allowlists() -> None:
    stored = [
        {"name": "VPN", "description": "Egress", "cidrs": ["203.0.113.0/24"]},
        {"name": "Office", "description": None, "cidrs": ["2001:db8::/32"]},
    ]
    allowlists = parse_stored_ip_allowlists(stored)
    assert [a.name for a in allowlists] == ["VPN", "Office"]
    assert ip_allowlist_cidrs(allowlists) == ["203.0.113.0/24", "2001:db8::/32"]
    assert parse_stored_ip_allowlists(None) == []
    assert parse_stored_ip_allowlists(["203.0.113.0/24"]) == []
    assert parse_stored_ip_allowlists([{"name": "x"}]) == []


def test_allowlist_match() -> None:
    allowlist = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24", "2001:db8::/32", "garbage"]
    )
    assert len(allowlist.networks) == 2
    assert allowlist.enforced
    assert allowlist.match(ipaddress.ip_address("203.0.113.9")) is not None
    assert allowlist.match(ipaddress.ip_address("198.51.100.9")) is None
    assert allowlist.match(ipaddress.ip_address("2001:db8::9")) is not None
    assert allowlist.match(ipaddress.ip_address("2001:db9::9")) is None


def test_allowlist_not_enforced_when_disabled_or_empty() -> None:
    assert not compile_allowlist(enabled=False, cidrs=["203.0.113.0/24"]).enforced
    assert not compile_allowlist(enabled=True, cidrs=[]).enforced


def test_parse_client_ip() -> None:
    assert parse_client_ip(None) is None
    assert parse_client_ip("bogus") is None
    assert parse_client_ip("203.0.113.9") == ipaddress.ip_address("203.0.113.9")


@pytest.fixture(autouse=True)
def reset_request_audit_context():
    token = ctx_request_audit.set(None)
    yield
    ctx_request_audit.reset(token)


def _set_client_ip(ip: str | None) -> None:
    ctx_request_audit.set(
        RequestAuditContext(client_ip=ip, user_agent=None, raw_user_agent=None)
    )


@pytest.fixture
def allowlist_stub(monkeypatch: pytest.MonkeyPatch):
    """Replace the cached DB loader with an in-memory allowlist."""
    state: dict[str, OrgIPAllowlist] = {}

    async def fake_loader(organization_id: uuid.UUID) -> OrgIPAllowlist:
        return state.get(
            str(organization_id), OrgIPAllowlist(enabled=False, networks=())
        )

    monkeypatch.setattr(ip_allowlist_enforcement, "get_org_ip_allowlist", fake_loader)
    return state


@pytest.mark.anyio
async def test_enforce_allows_when_no_allowlist(allowlist_stub) -> None:
    _set_client_ip("198.51.100.9")
    await ip_allowlist_enforcement.enforce_org_ip_allowlist(uuid.uuid4())


@pytest.mark.anyio
async def test_enforce_allows_matching_ip(allowlist_stub) -> None:
    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("203.0.113.9")
    await ip_allowlist_enforcement.enforce_org_ip_allowlist(org_id)


@pytest.mark.anyio
async def test_enforce_denies_non_matching_ip(allowlist_stub) -> None:
    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")
    with pytest.raises(HTTPException) as exc_info:
        await ip_allowlist_enforcement.enforce_org_ip_allowlist(org_id)
    assert exc_info.value.status_code == 403


@pytest.mark.anyio
async def test_enforce_denies_unresolvable_ip_when_enforced(allowlist_stub) -> None:
    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip(None)
    with pytest.raises(HTTPException):
        await ip_allowlist_enforcement.enforce_org_ip_allowlist(org_id)


@pytest.mark.anyio
async def test_enforce_bypass(allowlist_stub) -> None:
    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")
    await ip_allowlist_enforcement.enforce_org_ip_allowlist(org_id, bypass=True)


@pytest.mark.anyio
async def test_enforce_disabled_allowlist_admits_everyone(allowlist_stub) -> None:
    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=False, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")
    await ip_allowlist_enforcement.enforce_org_ip_allowlist(org_id)


@pytest.fixture
def platform_allowlist_stub(monkeypatch: pytest.MonkeyPatch):
    state = {"allowlist": OrgIPAllowlist(enabled=False, networks=())}

    async def fake_loader() -> OrgIPAllowlist:
        return state["allowlist"]

    monkeypatch.setattr(
        ip_allowlist_enforcement, "get_platform_admin_ip_allowlist", fake_loader
    )
    return state


@pytest.mark.anyio
async def test_platform_admin_enforce_allows_when_not_enforced(
    platform_allowlist_stub,
) -> None:
    _set_client_ip("198.51.100.9")
    await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist()
    platform_allowlist_stub["allowlist"] = compile_allowlist(
        enabled=False, cidrs=["203.0.113.0/24"]
    )
    await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist()
    _set_client_ip(None)
    await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("client_ip", "allowed"),
    [("203.0.113.9", True), ("198.51.100.9", False), (None, False)],
)
async def test_platform_admin_enforce_when_enforced(
    platform_allowlist_stub, client_ip: str | None, allowed: bool
) -> None:
    platform_allowlist_stub["allowlist"] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip(client_ip)
    if allowed:
        await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist()
        return
    with pytest.raises(HTTPException) as exc_info:
        await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist()
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == PLATFORM_ADMIN_IP_ALLOWLIST_DENIED_DETAIL


@pytest.mark.anyio
async def test_platform_admin_enforce_bypass_env(
    platform_allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform_allowlist_stub["allowlist"] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")
    monkeypatch.setattr(
        ip_allowlist_enforcement.config,
        "TRACECAT__PLATFORM_ADMIN_IP_ALLOWLIST_BYPASS",
        True,
    )
    await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist()


def test_ensure_allowlist_admits_caller() -> None:
    _set_client_ip("198.51.100.9")
    ip_allowlist_enforcement.ensure_allowlist_admits_caller(
        enabled=False, cidrs=["203.0.113.0/24"]
    )
    ip_allowlist_enforcement.ensure_allowlist_admits_caller(enabled=True, cidrs=[])
    with pytest.raises(HTTPException) as exc_info:
        ip_allowlist_enforcement.ensure_allowlist_admits_caller(
            enabled=True, cidrs=["203.0.113.0/24"]
        )
    assert exc_info.value.status_code == 400
    assert "198.51.100.9" in str(exc_info.value.detail)
    ip_allowlist_enforcement.ensure_allowlist_admits_caller(
        enabled=True, cidrs=["198.51.100.0/24"]
    )


def test_check_ip_against_allowlists() -> None:
    allowlists = [IPAllowlist(name="VPN", cidrs=["203.0.113.0/24"])]
    result = ip_allowlist_enforcement.check_ip_against_allowlists(
        "203.0.113.9", enabled=True, allowlists=allowlists
    )
    assert result.allowed and result.enforced
    assert result.matched_cidr == "203.0.113.0/24"
    assert result.matched_allowlist == "VPN"
    denied = ip_allowlist_enforcement.check_ip_against_allowlists(
        "198.51.100.9", enabled=True, allowlists=allowlists
    )
    assert not denied.allowed and denied.matched_allowlist is None
    not_enforced = ip_allowlist_enforcement.check_ip_against_allowlists(
        "198.51.100.9", enabled=False, allowlists=allowlists
    )
    assert not_enforced.allowed and not not_enforced.enforced
    with pytest.raises(HTTPException) as exc_info:
        ip_allowlist_enforcement.check_ip_against_allowlists(
            "bogus", enabled=True, allowlists=allowlists
        )
    assert exc_info.value.status_code == 400


@pytest.mark.anyio
async def test_get_org_ip_allowlist_reads_both_settings_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache miss should fetch enabled + allowlists in a single DB query."""
    org_id = uuid.uuid4()
    enabled_row = OrganizationSetting(
        organization_id=org_id,
        key=IP_ALLOWLIST_ENABLED_KEY,
        value=orjson.dumps(True),
        value_type="bool",
        is_encrypted=False,
    )
    lists_row = OrganizationSetting(
        organization_id=org_id,
        key=IP_ALLOWLISTS_KEY,
        value=orjson.dumps([{"name": "Office", "cidrs": ["203.0.113.0/24"]}]),
        value_type="list",
        is_encrypted=False,
    )
    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [enabled_row, lists_row]
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock
    fake_session = MagicMock()
    fake_session.execute = AsyncMock(return_value=result_mock)

    @asynccontextmanager
    async def _fake_auth_session():
        yield fake_session

    monkeypatch.setattr(
        ip_allowlist_enforcement,
        "get_async_session_auth_context_manager",
        _fake_auth_session,
    )
    ip_allowlist_enforcement.clear_ip_allowlist_cache()
    try:
        allowlist = await ip_allowlist_enforcement.get_org_ip_allowlist(org_id)
        assert allowlist.enforced
        assert allowlist.match(ipaddress.ip_address("203.0.113.7")) is not None
        assert fake_session.execute.await_count == 1
        assert fake_session.execute.await_args is not None
        compiled_params = fake_session.execute.await_args.args[0].compile().params
        assert org_id in compiled_params.values()
        in_key_sets = [
            set(val)
            for val in compiled_params.values()
            if isinstance(val, (list, tuple, set))
        ]
        assert {IP_ALLOWLIST_ENABLED_KEY, IP_ALLOWLISTS_KEY} in in_key_sets
    finally:
        ip_allowlist_enforcement.clear_ip_allowlist_cache()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "present_row_kind",
    ["enabled_only", "lists_only"],
)
async def test_get_org_ip_allowlist_applies_default_when_one_setting_row_missing(
    monkeypatch: pytest.MonkeyPatch,
    present_row_kind: str,
) -> None:
    """Missing one of the two org settings falls back to that key's default."""
    org_id = uuid.uuid4()
    if present_row_kind == "enabled_only":
        rows = [
            OrganizationSetting(
                organization_id=org_id,
                key=IP_ALLOWLIST_ENABLED_KEY,
                value=orjson.dumps(True),
                value_type="bool",
                is_encrypted=False,
            )
        ]
    else:
        rows = [
            OrganizationSetting(
                organization_id=org_id,
                key=IP_ALLOWLISTS_KEY,
                value=orjson.dumps([{"name": "Office", "cidrs": ["203.0.113.0/24"]}]),
                value_type="list",
                is_encrypted=False,
            )
        ]

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = rows
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock
    fake_session = MagicMock()
    fake_session.execute = AsyncMock(return_value=result_mock)

    @asynccontextmanager
    async def _fake_auth_session():
        yield fake_session

    monkeypatch.setattr(
        ip_allowlist_enforcement,
        "get_async_session_auth_context_manager",
        _fake_auth_session,
    )
    ip_allowlist_enforcement.clear_ip_allowlist_cache()
    try:
        allowlist = await ip_allowlist_enforcement.get_org_ip_allowlist(org_id)
        # Either enabled=True with default cidrs=[] or default enabled=False with cidrs:
        # neither enforces blocking, and both are fetched in 1 query.
        assert not allowlist.enforced
        assert allowlist.enabled is (present_row_kind == "enabled_only")
        assert len(allowlist.networks) == (
            0 if present_row_kind == "enabled_only" else 1
        )
        assert fake_session.execute.await_count == 1
        assert fake_session.execute.await_args is not None
        compiled_params = fake_session.execute.await_args.args[0].compile().params
        assert org_id in compiled_params.values()
        in_key_sets = [
            set(val)
            for val in compiled_params.values()
            if isinstance(val, (list, tuple, set))
        ]
        assert {IP_ALLOWLIST_ENABLED_KEY, IP_ALLOWLISTS_KEY} in in_key_sets
    finally:
        ip_allowlist_enforcement.clear_ip_allowlist_cache()


@pytest.mark.anyio
async def test_org_allowlist_denial_emits_audit_event(
    allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracecat.audit.enums import AuditEventStatus
    from tracecat.auth.types import Role

    org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")

    create_event = AsyncMock()
    captured_sink: list[str | None] = []
    captured_sessions: list[object | None] = []

    @asynccontextmanager
    async def _fake_audit_with_session(role=None, *, session=None, audit_sink=None):
        captured_sink.append(audit_sink)
        captured_sessions.append(session)
        svc = MagicMock()
        svc.create_event = create_event
        yield svc

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService,
        "with_session",
        _fake_audit_with_session,
    )

    role = Role(
        type="user",
        user_id=user_id,
        organization_id=org_id,
        service_id="tracecat-api",
    )
    existing_session = MagicMock()
    with pytest.raises(HTTPException) as exc_info:
        await ip_allowlist_enforcement.enforce_org_ip_allowlist(
            org_id, role=role, operation="api_request", session=existing_session
        )
    assert exc_info.value.status_code == 403
    assert captured_sink == ["organization"]
    assert captured_sessions == [existing_session]
    create_event.assert_awaited_once_with(
        resource_type="ip_allowlist",
        action="deny",
        resource_id=org_id,
        status=AuditEventStatus.FAILURE,
        data={"operation": "api_request"},
    )


@pytest.mark.anyio
async def test_org_allowlist_allowed_or_bypassed_does_not_emit_audit_event(
    allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracecat.auth.types import Role

    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )

    create_event = AsyncMock()

    @asynccontextmanager
    async def _fake_audit_with_session(role=None, *, session=None, audit_sink=None):
        svc = MagicMock()
        svc.create_event = create_event
        yield svc

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService,
        "with_session",
        _fake_audit_with_session,
    )

    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=org_id,
        service_id="tracecat-api",
    )
    _set_client_ip("203.0.113.9")
    await ip_allowlist_enforcement.enforce_org_ip_allowlist(
        org_id, role=role, operation="api_request"
    )
    _set_client_ip("198.51.100.9")
    await ip_allowlist_enforcement.enforce_org_ip_allowlist(
        org_id, bypass=True, role=role, operation="api_request"
    )
    create_event.assert_not_awaited()


@pytest.mark.anyio
async def test_platform_admin_allowlist_denial_emits_audit_event(
    platform_allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracecat.audit.enums import AuditEventStatus
    from tracecat.auth.types import PlatformRole

    user_id = uuid.uuid4()
    platform_allowlist_stub["allowlist"] = compile_allowlist(
        enabled=True, cidrs=["2001:db8::/32"]
    )
    _set_client_ip("2001:db9::1")

    create_event = AsyncMock()
    captured_sink: list[str | None] = []

    @asynccontextmanager
    async def _fake_audit_with_session(role=None, *, session=None, audit_sink=None):
        captured_sink.append(audit_sink)
        svc = MagicMock()
        svc.create_event = create_event
        yield svc

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService,
        "with_session",
        _fake_audit_with_session,
    )

    role = PlatformRole(type="user", user_id=user_id, service_id="tracecat-api")
    with pytest.raises(HTTPException) as exc_info:
        await ip_allowlist_enforcement.enforce_platform_admin_ip_allowlist(
            role=role, operation="platform_admin_request"
        )
    assert exc_info.value.status_code == 403
    assert captured_sink == ["platform"]
    create_event.assert_awaited_once_with(
        resource_type="ip_allowlist",
        action="deny",
        resource_id=None,
        status=AuditEventStatus.FAILURE,
        data={"operation": "platform_admin_request"},
    )


@pytest.mark.anyio
async def test_allowlist_denial_still_returns_403_if_audit_fails(
    allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracecat.auth.types import Role

    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")

    @asynccontextmanager
    async def _broken_audit_with_session(role=None, *, session=None, audit_sink=None):
        raise RuntimeError("audit sink down")
        yield

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService,
        "with_session",
        _broken_audit_with_session,
    )

    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=org_id,
        service_id="tracecat-api",
    )
    with pytest.raises(HTTPException) as exc_info:
        await ip_allowlist_enforcement.enforce_org_ip_allowlist(org_id, role=role)
    assert exc_info.value.status_code == 403


@pytest.mark.anyio
async def test_login_allowlist_denial_emits_audit_event_with_auth_method(
    allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tracecat.audit.enums import AuditEventStatus
    from tracecat.auth import users as auth_users

    org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    allowlist_stub[str(other_org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )
    _set_client_ip("198.51.100.9")

    create_event = AsyncMock()
    captured_sink: list[str | None] = []

    @asynccontextmanager
    async def _fake_audit_with_session(role=None, *, session=None, audit_sink=None):
        captured_sink.append(audit_sink)
        svc = MagicMock()
        svc.create_event = create_event
        yield svc

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService,
        "with_session",
        _fake_audit_with_session,
    )

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [org_id, other_org_id]
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock
    fake_session = MagicMock()
    fake_session.execute = AsyncMock(return_value=result_mock)

    @asynccontextmanager
    async def _fake_auth_session():
        yield fake_session

    monkeypatch.setattr(
        auth_users,
        "get_async_session_auth_context_manager",
        _fake_auth_session,
    )

    user = MagicMock()
    user.id = user_id
    user.is_superuser = False
    manager = object.__new__(auth_users.UserManager)
    manager.logger = MagicMock()

    # Unscoped sign-in (basic/OIDC) must emit to the platform sink only,
    # never fanning out client metadata to member organizations.
    with pytest.raises(HTTPException) as exc_info:
        await manager._enforce_login_ip_allowlist(user, auth_method="basic")
    assert exc_info.value.status_code == 403
    assert captured_sink == ["platform"]
    create_event.assert_awaited_once_with(
        resource_type="ip_allowlist",
        action="deny",
        resource_id=None,
        status=AuditEventStatus.FAILURE,
        data={"operation": "sign_in", "auth_method": "basic"},
    )

    # Explicit org-scoped sign-in (SAML) emits to that organization's sink.
    create_event.reset_mock()
    captured_sink.clear()
    with pytest.raises(HTTPException) as exc_info:
        await manager._enforce_login_ip_allowlist(
            user, organization_id=org_id, auth_method="saml"
        )
    assert exc_info.value.status_code == 403
    assert captured_sink == ["organization"]
    create_event.assert_awaited_once_with(
        resource_type="ip_allowlist",
        action="deny",
        resource_id=org_id,
        status=AuditEventStatus.FAILURE,
        data={"operation": "sign_in", "auth_method": "saml"},
    )


@pytest.mark.anyio
async def test_denial_audit_includes_http_method_and_redacted_request_path(
    allowlist_stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.requests import Request

    from tracecat.audit.sanitization import sanitize_audit_metadata
    from tracecat.audit.types import AuditMetadataValue
    from tracecat.auth.types import Role
    from tracecat.middleware.request import build_request_audit_context

    org_id = uuid.uuid4()
    allowlist_stub[str(org_id)] = compile_allowlist(
        enabled=True, cidrs=["203.0.113.0/24"]
    )

    scope = {
        "type": "http",
        "method": "post",
        "path": "/agent/channel-links/secret-link-token/sign-in",
        "headers": [
            (b"x-forwarded-for", b"198.51.100.42"),
            (b"user-agent", b"curl/8.7.1"),
        ],
        "client": ("127.0.0.1", 12345),
    }
    audit_ctx = build_request_audit_context(Request(scope))
    assert audit_ctx.http_method == "POST"
    assert audit_ctx.request_path == "/agent/channel-links/[redacted]/sign-in"

    captured_data: list[dict[str, AuditMetadataValue] | None] = []

    @asynccontextmanager
    async def _fake_audit_with_session(role=None, *, session=None, audit_sink=None):
        svc = MagicMock()

        async def _capture_event(**kwargs):
            captured_data.append(sanitize_audit_metadata(kwargs.get("data")))

        svc.create_event = AsyncMock(side_effect=_capture_event)
        yield svc

    monkeypatch.setattr(
        ip_allowlist_enforcement.AuditService,
        "with_session",
        _fake_audit_with_session,
    )

    role = Role(
        type="user",
        user_id=uuid.uuid4(),
        organization_id=org_id,
        service_id="tracecat-api",
    )
    token = ctx_request_audit.set(audit_ctx)
    try:
        with pytest.raises(HTTPException) as exc_info:
            await ip_allowlist_enforcement.enforce_org_ip_allowlist(
                org_id, role=role, operation="channel_link"
            )
    finally:
        ctx_request_audit.reset(token)

    assert exc_info.value.status_code == 403
    assert captured_data == [
        {
            "operation": "channel_link",
            "http_method": "POST",
            "request_path": "/agent/channel-links/[redacted]/sign-in",
        }
    ]
