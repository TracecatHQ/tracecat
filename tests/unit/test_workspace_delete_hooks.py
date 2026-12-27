"""Workspace-delete hook discovery, validation, and transaction atomicity."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from tracecat_ee.admin.organizations.service import AdminOrgService

from tests.support.membership import grant_workspace_membership
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import PlatformRole, Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.service import CaseFieldsService
from tracecat.db.models import (
    AccessToken,
    Membership,
    Organization,
    OrganizationMembership,
    User,
    Workspace,
)
from tracecat.exceptions import TracecatManagementError, TracecatValidationError
from tracecat.organization import management as org_management
from tracecat.organization.management import delete_organization_with_cleanup
from tracecat.organization.service import OrgService
from tracecat.workspaces import delete_hooks
from tracecat.workspaces.service import WorkspaceService
from tracecat.workspaces.types import WorkspaceDeleteRefusal


@pytest.fixture(autouse=True)
def clean_hook_cache() -> Iterator[None]:
    delete_hooks.load_workspace_delete_hooks.cache_clear()
    yield
    delete_hooks.load_workspace_delete_hooks.cache_clear()


def _entry(name: str, obj: object) -> SimpleNamespace:
    return SimpleNamespace(name=name, load=Mock(return_value=obj))


def _install(monkeypatch: pytest.MonkeyPatch, *entries: SimpleNamespace) -> None:
    monkeypatch.setattr(delete_hooks, "entry_points", Mock(return_value=list(entries)))


@pytest.mark.anyio
async def test_no_hooks_returns_without_touching_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch)
    fake_session = Mock(spec=AsyncSession)

    await delete_hooks.run_workspace_delete_hooks(fake_session, uuid.uuid4())

    assert dict(delete_hooks.load_workspace_delete_hooks()) == {}
    assert fake_session.mock_calls == []


@pytest.mark.anyio
async def test_hooks_load_sorted_and_accept_async_callable_objects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def beta(session: AsyncSession, workspace_id: uuid.UUID) -> None:
        _ = (session, workspace_id)
        order.append("beta")

    class AlphaHook:
        async def __call__(
            self, session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            _ = (session, workspace_id)
            order.append("alpha")

    _install(monkeypatch, _entry("beta", beta), _entry("alpha", AlphaHook()))
    fake_session = Mock(spec=AsyncSession)
    fake_session.in_transaction.return_value = False

    await delete_hooks.run_workspace_delete_hooks(fake_session, uuid.uuid4())

    assert list(delete_hooks.load_workspace_delete_hooks()) == ["alpha", "beta"]
    assert order == ["alpha", "beta"]


@pytest.mark.anyio
async def test_check_hooks_skips_legacy_and_var_kwargs_and_collects_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, bool]] = []

    async def legacy(session: AsyncSession, workspace_id: uuid.UUID) -> None:
        _ = (session, workspace_id)
        calls.append(("legacy", False))

    async def var_kwargs(*args: object, **kwargs: object) -> None:
        _ = (args, kwargs)
        calls.append(("var_kwargs", True))

    async def check_a(
        session: AsyncSession, workspace_id: uuid.UUID, *, dry_run: bool = False
    ) -> None:
        _ = (session, workspace_id)
        calls.append(("check_a", dry_run))
        raise TracecatValidationError("has active sources")

    class CheckB:
        async def __call__(
            self,
            session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = (session, workspace_id)
            calls.append(("check_b", dry_run))
            raise TracecatManagementError("cleanup in progress")

    _install(
        monkeypatch,
        _entry("legacy", legacy),
        _entry("var_kwargs", var_kwargs),
        _entry("check_a", check_a),
        _entry("check_b", CheckB()),
    )
    fake_session = Mock(spec=AsyncSession)
    fake_session.in_transaction.return_value = False

    refusals = await delete_hooks.check_workspace_delete_hooks(
        fake_session, uuid.uuid4()
    )

    assert calls == [("check_a", True), ("check_b", True)]
    assert refusals == [
        WorkspaceDeleteRefusal(hook_name="check_a", reason="has active sources"),
        WorkspaceDeleteRefusal(hook_name="check_b", reason="cleanup in progress"),
    ]


@pytest.mark.anyio
async def test_check_hooks_propagates_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(
        session: AsyncSession, workspace_id: uuid.UUID, *, dry_run: bool = False
    ) -> None:
        _ = (session, workspace_id, dry_run)
        raise RuntimeError("unexpected failure")

    _install(monkeypatch, _entry("broken", broken))
    fake_session = Mock(spec=AsyncSession)
    fake_session.in_transaction.return_value = False

    with pytest.raises(RuntimeError, match="unexpected failure"):
        await delete_hooks.check_workspace_delete_hooks(fake_session, uuid.uuid4())


async def _bad_zero_args() -> None:
    return None


async def _bad_one_arg(session: AsyncSession) -> None:
    _ = session


async def _bad_three_args(
    session: AsyncSession, workspace_id: uuid.UUID, extra: str
) -> None:
    _ = (session, workspace_id, extra)


@pytest.mark.parametrize(
    ("entries", "error"),
    [
        ([_entry("Bad-Name", AsyncMock())], ValueError),
        ([_entry("dup", AsyncMock()), _entry("dup", AsyncMock())], ValueError),
        ([_entry("not_callable", object())], TypeError),
        ([_entry("sync_fn", lambda session, ws_id: None)], TypeError),
        ([_entry("bare_class", type("Bare", (), {}))], TypeError),
        ([_entry("zero_args", _bad_zero_args)], TypeError),
        ([_entry("one_arg", _bad_one_arg)], TypeError),
        ([_entry("three_args", _bad_three_args)], TypeError),
    ],
    ids=[
        "invalid_name",
        "duplicate_name",
        "not_callable",
        "sync_fn",
        "bare_class",
        "zero_args",
        "one_arg",
        "three_args",
    ],
)
def test_invalid_hooks_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[SimpleNamespace],
    error: type[Exception],
) -> None:
    _install(monkeypatch, *entries)
    with pytest.raises(error):
        delete_hooks.load_workspace_delete_hooks()


@pytest.mark.anyio
@pytest.mark.usefixtures("db")
class TestWorkspaceDeleteHookTransactions:
    """Transactional guarantees for workspace-delete hooks against PostgreSQL."""

    async def _create_two_workspaces(
        self, session: AsyncSession, org: Organization
    ) -> tuple[uuid.UUID, uuid.UUID, WorkspaceService]:
        target = Workspace(name="target-workspace", organization_id=org.id)
        survivor = Workspace(name="survivor-workspace", organization_id=org.id)
        session.add_all([target, survivor])
        await session.commit()
        target_id = target.id
        survivor_id = survivor.id

        service = WorkspaceService(
            session=session,
            role=Role(
                type="user",
                workspace_id=target_id,
                organization_id=org.id,
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=ADMIN_SCOPES,
            ),
        )
        return target_id, survivor_id, service

    async def test_hook_commits_atomically_with_workspace_delete(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, survivor_id, service = await self._create_two_workspaces(
            session, svc_organization
        )
        external_active: dict[uuid.UUID, bool] = {target_id: True}
        steps: list[str] = []
        seen: list[uuid.UUID] = []

        orig_drop = CaseFieldsService.drop_workspace_schema

        async def traced_drop(svc: CaseFieldsService) -> None:
            steps.append("drop_schema")
            await orig_drop(svc)

        monkeypatch.setattr(
            "tracecat.workspaces.service.CaseFieldsService.drop_workspace_schema",
            traced_drop,
        )

        async def record_tombstone(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            if dry_run:
                steps.append("check")
                # Workspace row still exists during preflight.
                assert (
                    await tx_session.scalar(
                        select(Workspace.id).where(Workspace.id == workspace_id)
                    )
                    == workspace_id
                )
                return
            steps.append("run")
            # Workspace deletion is already flushed before non-dry-run hooks run.
            assert (
                await tx_session.scalar(
                    select(Workspace.id).where(Workspace.id == workspace_id)
                )
                is None
            )
            seen.append(workspace_id)
            external_active[workspace_id] = False
            # Mutate a surviving row in the same transaction to prove atomicity.
            await tx_session.execute(
                update(Workspace)
                .where(Workspace.id == survivor_id)
                .values(name=f"tombstone:{workspace_id}")
            )

        _install(monkeypatch, _entry("tombstone", record_tombstone))

        await service.delete_workspace(target_id)

        assert steps == ["check", "drop_schema", "run"]
        assert seen == [target_id]
        assert external_active == {target_id: False}
        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is None
        )
        survivor_name = await session.scalar(
            select(Workspace.name).where(Workspace.id == survivor_id)
        )
        assert survivor_name == f"tombstone:{target_id}"

    async def test_hook_write_rolls_back_when_later_step_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, survivor_id, service = await self._create_two_workspaces(
            session, svc_organization
        )

        async def first_hook(tx_session: AsyncSession, workspace_id: uuid.UUID) -> None:
            await tx_session.execute(
                update(Workspace)
                .where(Workspace.id == survivor_id)
                .values(name=f"tombstone:{workspace_id}")
            )

        async def failing_second_hook(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            _ = (tx_session, workspace_id)
            raise RuntimeError("tombstone store unavailable")

        _install(
            monkeypatch,
            _entry("alpha_tombstone", first_hook),
            _entry("beta_fail", failing_second_hook),
        )

        with pytest.raises(RuntimeError, match="tombstone store unavailable"):
            await service.delete_workspace(target_id)

        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is not None
        )
        survivor_name = await session.scalar(
            select(Workspace.name).where(Workspace.id == survivor_id)
        )
        assert survivor_name == "survivor-workspace"

    async def test_schema_drop_failure_skips_delete_hooks_and_preserves_external_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, survivor_id, service = await self._create_two_workspaces(
            session, svc_organization
        )
        external_active: dict[uuid.UUID, bool] = {target_id: True}
        checked: list[uuid.UUID] = []
        mutated: list[uuid.UUID] = []

        async def disable_external_resources(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            if dry_run:
                checked.append(workspace_id)
                return
            mutated.append(workspace_id)
            external_active[workspace_id] = False
            await tx_session.execute(
                update(Workspace)
                .where(Workspace.id == survivor_id)
                .values(name=f"tombstone:{workspace_id}")
            )

        _install(monkeypatch, _entry("tombstone", disable_external_resources))
        monkeypatch.setattr(
            "tracecat.workspaces.service.CaseFieldsService.drop_workspace_schema",
            AsyncMock(side_effect=RuntimeError("schema drop failed")),
        )

        with pytest.raises(RuntimeError, match="schema drop failed"):
            await service.delete_workspace(target_id)

        assert checked == [target_id]
        assert mutated == []
        assert external_active == {target_id: True}
        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is not None
        )
        survivor_name = await session.scalar(
            select(Workspace.name).where(Workspace.id == survivor_id)
        )
        assert survivor_name == "survivor-workspace"

    async def test_delete_workspace_preflight_refuses_before_teardown_or_hooks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, _, service = await self._create_two_workspaces(
            session, svc_organization
        )
        member_id = uuid.uuid4()
        member = User(
            id=member_id,
            email=f"preflight-member-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="hashed",
            role=UserRole.BASIC,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        session.add(member)
        await session.flush()
        await grant_workspace_membership(
            session,
            user_id=member_id,
            organization_id=svc_organization.id,
            workspace_id=target_id,
        )
        await session.commit()

        external_active: dict[uuid.UUID, bool] = {target_id: True}
        mutated: list[uuid.UUID] = []

        async def alpha_external(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            _ = tx_session
            mutated.append(workspace_id)
            external_active[workspace_id] = False

        async def beta_guard(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = (tx_session, workspace_id)
            if dry_run:
                raise TracecatValidationError("active external source")
            mutated.append(workspace_id)

        _install(
            monkeypatch,
            _entry("alpha_external", alpha_external),
            _entry("beta_guard", beta_guard),
        )
        schedule_list_mock = AsyncMock(return_value=[])
        drop_schema_mock = AsyncMock()
        monkeypatch.setattr(
            "tracecat.workspaces.service.WorkflowSchedulesService.list_schedules",
            schedule_list_mock,
        )
        monkeypatch.setattr(
            "tracecat.workspaces.service.CaseFieldsService.drop_workspace_schema",
            drop_schema_mock,
        )

        with pytest.raises(TracecatManagementError, match="active external source"):
            await service.delete_workspace(target_id)

        schedule_list_mock.assert_not_called()
        drop_schema_mock.assert_not_called()
        assert mutated == []
        assert external_active == {target_id: True}
        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is not None
        )
        assert (
            await session.scalar(
                select(Membership).where(
                    Membership.workspace_id == target_id,
                    Membership.user_id == member_id,
                )
            )
            is not None
        )

    async def test_raising_hook_aborts_delete_and_preserves_memberships(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, _, service = await self._create_two_workspaces(
            session, svc_organization
        )
        member_id = uuid.uuid4()
        member = User(
            id=member_id,
            email=f"member-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="hashed",
            role=UserRole.BASIC,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        session.add(member)
        await session.flush()
        await grant_workspace_membership(
            session,
            user_id=member_id,
            organization_id=svc_organization.id,
            workspace_id=target_id,
        )
        await session.commit()

        async def refuse(tx_session: AsyncSession, workspace_id: uuid.UUID) -> None:
            _ = (tx_session, workspace_id)
            raise RuntimeError("refused by extension")

        _install(monkeypatch, _entry("guard", refuse))

        with pytest.raises(RuntimeError, match="refused by extension"):
            await service.delete_workspace(target_id)

        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is not None
        )
        assert (
            await session.scalar(
                select(Membership).where(
                    Membership.workspace_id == target_id,
                    Membership.user_id == member_id,
                )
            )
            is not None
        )

    async def test_delete_organization_invokes_workspace_delete_hooks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Hooked org",
            slug=f"hooked-org-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws1 = Workspace(name="ws-1", organization_id=org.id)
        ws2 = Workspace(name="ws-2", organization_id=org.id)
        session.add_all([org, ws1, ws2])
        await session.commit()

        ws1_id = ws1.id
        ws2_id = ws2.id
        org_id = org.id
        external_active: dict[uuid.UUID, bool] = {ws1_id: True, ws2_id: True}
        steps: list[str] = []
        seen: list[uuid.UUID] = []

        orig_drop = CaseFieldsService.drop_workspace_schema

        async def traced_drop(svc: CaseFieldsService) -> None:
            steps.append("drop_schema")
            await orig_drop(svc)

        monkeypatch.setattr(
            "tracecat.organization.management.CaseFieldsService.drop_workspace_schema",
            traced_drop,
        )

        async def record(tx_session: AsyncSession, workspace_id: uuid.UUID) -> None:
            steps.append("run")
            # Both workspace and organization deletions are flushed before hooks run.
            assert (
                await tx_session.scalar(
                    select(Workspace.id).where(Workspace.id == workspace_id)
                )
                is None
            )
            assert (
                await tx_session.scalar(
                    select(Organization.id).where(Organization.id == org_id)
                )
                is None
            )
            seen.append(workspace_id)
            external_active[workspace_id] = False

        _install(monkeypatch, _entry("recorder", record))

        await delete_organization_with_cleanup(
            session, organization=org, operator_user_id=uuid.uuid4()
        )
        await session.commit()

        assert steps == ["drop_schema", "drop_schema", "run", "run"]
        assert set(seen) == {ws1_id, ws2_id}
        assert external_active == {ws1_id: False, ws2_id: False}
        assert (
            await session.scalar(select(Organization).where(Organization.id == org_id))
            is None
        )

    async def test_delete_organization_schema_drop_failure_skips_delete_hooks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Failing schema drop org",
            slug=f"failing-drop-org-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws_ids = sorted(uuid.uuid4() for _ in range(2))
        ws1 = Workspace(id=ws_ids[0], name="ws-1", organization_id=org.id)
        ws2 = Workspace(id=ws_ids[1], name="ws-2", organization_id=org.id)
        session.add_all([org, ws1, ws2])
        await session.commit()

        org_id = org.id
        ws1_id, ws2_id = ws_ids
        external_active: dict[uuid.UUID, bool] = {ws1_id: True, ws2_id: True}
        checked: list[uuid.UUID] = []
        mutated: list[uuid.UUID] = []

        orig_drop = CaseFieldsService.drop_workspace_schema
        drop_calls = 0

        async def fail_on_second_drop(svc: CaseFieldsService) -> None:
            nonlocal drop_calls
            drop_calls += 1
            if drop_calls == 2:
                raise RuntimeError("schema drop failed on second workspace")
            await orig_drop(svc)

        monkeypatch.setattr(
            "tracecat.organization.management.CaseFieldsService.drop_workspace_schema",
            fail_on_second_drop,
        )

        async def disable_external(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = tx_session
            if dry_run:
                checked.append(workspace_id)
                return
            mutated.append(workspace_id)
            external_active[workspace_id] = False

        _install(monkeypatch, _entry("external", disable_external))

        with pytest.raises(
            RuntimeError, match="schema drop failed on second workspace"
        ):
            await delete_organization_with_cleanup(
                session, organization=org, operator_user_id=uuid.uuid4()
            )

        assert checked == [ws1_id, ws2_id]
        assert mutated == []
        assert external_active == {ws1_id: True, ws2_id: True}

        await session.rollback()
        assert (
            await session.scalar(select(Organization).where(Organization.id == org_id))
            is not None
        )
        remaining_ws_ids = list(
            await session.scalars(
                select(Workspace.id).where(Workspace.organization_id == org_id)
            )
        )
        assert set(remaining_ws_ids) == {ws1_id, ws2_id}

    async def test_delete_organization_hook_failure_after_flush_rolls_back(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Hook fail after flush org",
            slug=f"hook-fail-org-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws1 = Workspace(name="ws-1", organization_id=org.id)
        ws2 = Workspace(name="ws-2", organization_id=org.id)
        session.add_all([org, ws1, ws2])
        await session.commit()

        org_id = org.id
        ws1_id = ws1.id
        ws2_id = ws2.id

        async def fail_hook(tx_session: AsyncSession, workspace_id: uuid.UUID) -> None:
            _ = (tx_session, workspace_id)
            raise RuntimeError("hook failed after flush")

        _install(monkeypatch, _entry("failing", fail_hook))

        with pytest.raises(RuntimeError, match="hook failed after flush"):
            await delete_organization_with_cleanup(
                session, organization=org, operator_user_id=uuid.uuid4()
            )

        await session.rollback()
        assert (
            await session.scalar(select(Organization).where(Organization.id == org_id))
            is not None
        )
        remaining_ws_ids = list(
            await session.scalars(
                select(Workspace.id).where(Workspace.organization_id == org_id)
            )
        )
        assert set(remaining_ws_ids) == {ws1_id, ws2_id}

    async def test_delete_organization_preflight_refuses_before_mutating_earlier_workspaces(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Preflight refused org",
            slug=f"preflight-refused-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws_ids = sorted(uuid.uuid4() for _ in range(3))
        ws1 = Workspace(id=ws_ids[0], name="ws-first", organization_id=org.id)
        ws2 = Workspace(id=ws_ids[1], name="ws-second", organization_id=org.id)
        ws3 = Workspace(id=ws_ids[2], name="ws-third", organization_id=org.id)
        member = User(
            id=uuid.uuid4(),
            email=f"org-member-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="hashed",
            role=UserRole.BASIC,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        )
        session.add_all([org, ws1, ws2, ws3, member])
        await session.flush()
        session.add(OrganizationMembership(organization_id=org.id, user_id=member.id))
        token = AccessToken(
            token=f"tok-{uuid.uuid4().hex}",
            user_id=member.id,
        )
        session.add(token)
        await session.commit()

        checked: list[uuid.UUID] = []
        mutated: list[uuid.UUID] = []
        legacy_calls: list[uuid.UUID] = []

        async def guarded_hook(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = tx_session
            if dry_run:
                checked.append(workspace_id)
                if workspace_id == ws3.id:
                    raise TracecatValidationError(
                        "Delete this workspace's S3 sources and wait for cleanup first"
                    )
                return
            mutated.append(workspace_id)

        async def legacy_hook(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            _ = tx_session
            legacy_calls.append(workspace_id)

        _install(
            monkeypatch,
            _entry("guarded", guarded_hook),
            _entry("legacy", legacy_hook),
        )
        schedule_list_mock = AsyncMock(return_value=[])
        drop_schema_mock = AsyncMock()
        monkeypatch.setattr(
            "tracecat.organization.management.WorkflowSchedulesService.list_schedules",
            schedule_list_mock,
        )
        monkeypatch.setattr(
            "tracecat.organization.management.CaseFieldsService.drop_workspace_schema",
            drop_schema_mock,
        )

        with pytest.raises(TracecatValidationError) as exc_info:
            await delete_organization_with_cleanup(
                session,
                organization=org,
                operator_user_id=uuid.uuid4(),
                include_workspace_details=True,
            )

        schedule_list_mock.assert_not_called()
        drop_schema_mock.assert_not_called()

        message = str(exc_info.value)
        assert f"ws-third ({ws3.id})" in message
        assert (
            "Delete this workspace's S3 sources and wait for cleanup first" in message
        )
        assert "ws-first" not in message
        assert "ws-second" not in message
        assert checked == [ws1.id, ws2.id, ws3.id]
        assert mutated == []
        assert legacy_calls == []
        # Nothing in the organization or its tokens was deleted before preflight refused.
        assert (
            await session.scalar(select(Organization).where(Organization.id == org.id))
            is not None
        )
        assert (
            await session.scalar(
                select(AccessToken).where(AccessToken.token == token.token)
            )
            is not None
        )
        remaining_ws_ids = list(
            await session.scalars(
                select(Workspace.id).where(Workspace.organization_id == org.id)
            )
        )
        assert set(remaining_ws_ids) == {ws1.id, ws2.id, ws3.id}

    async def test_delete_organization_preflight_lists_all_refusing_workspaces(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Multi-refusal org",
            slug=f"multi-refusal-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws_ids = sorted(uuid.uuid4() for _ in range(3))
        ws1 = Workspace(id=ws_ids[0], name="ws-clean", organization_id=org.id)
        ws2 = Workspace(id=ws_ids[1], name="ws-blocked-a", organization_id=org.id)
        ws3 = Workspace(id=ws_ids[2], name="ws-blocked-b", organization_id=org.id)
        session.add_all([org, ws1, ws2, ws3])
        await session.commit()

        mutated: list[uuid.UUID] = []

        async def guarded_hook(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = tx_session
            if dry_run:
                if workspace_id == ws2.id:
                    raise TracecatValidationError("active S3 source")
                if workspace_id == ws3.id:
                    raise TracecatManagementError("teardown still running")
                return
            mutated.append(workspace_id)

        _install(monkeypatch, _entry("guarded", guarded_hook))

        with pytest.raises(TracecatValidationError) as exc_info:
            await delete_organization_with_cleanup(
                session,
                organization=org,
                operator_user_id=uuid.uuid4(),
                include_workspace_details=True,
            )

        message = str(exc_info.value)
        assert f"ws-blocked-a ({ws2.id}): active S3 source" in message
        assert f"ws-blocked-b ({ws3.id}): teardown still running" in message
        assert "ws-clean" not in message
        assert mutated == []

    async def test_delete_organization_visibility_by_role_and_superuser(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Scoped visibility org",
            slug=f"scoped-visibility-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws_ids = sorted(uuid.uuid4() for _ in range(3))
        ws1 = Workspace(id=ws_ids[0], name="ws-open", organization_id=org.id)
        ws2 = Workspace(id=ws_ids[1], name="ws-secret-a", organization_id=org.id)
        ws3 = Workspace(id=ws_ids[2], name="ws-secret-b", organization_id=org.id)
        session.add_all([org, ws1, ws2, ws3])
        await session.commit()

        blocked_ids: set[uuid.UUID] = {ws2.id, ws3.id}

        async def guarded_hook(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = tx_session
            if dry_run and workspace_id in blocked_ids:
                raise TracecatValidationError("active S3 source")

        _install(monkeypatch, _entry("guarded", guarded_hook))
        warn_mock = Mock()
        monkeypatch.setattr(org_management.logger, "warning", warn_mock)

        expected_logged = [
            {"workspace_id": str(ws2.id), "hooks": ["guarded"]},
            {"workspace_id": str(ws3.id), "hooks": ["guarded"]},
        ]

        # 1. Role with org:delete only (no org:workspace:read): generic count only.
        delete_only_service = OrgService(
            session=session,
            role=Role(
                type="user",
                organization_id=org.id,
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"org:delete"}),
            ),
        )
        with pytest.raises(TracecatValidationError) as exc_delete_only:
            await delete_only_service.delete_organization(confirmation=org.name)

        delete_only_msg = str(exc_delete_only.value)
        assert (
            delete_only_msg
            == "2 workspaces can't be deleted yet. Ask someone who can see all workspaces."
        )
        for leaked in (
            "ws-secret-a",
            "ws-secret-b",
            str(ws2.id),
            str(ws3.id),
            "active S3 source",
        ):
            assert leaked not in delete_only_msg
        warn_mock.assert_called_once_with(
            "Organization deletion refused by workspace delete hooks",
            organization_id=str(org.id),
            blocked_workspaces=expected_logged,
        )
        warn_mock.reset_mock()

        # Singular phrasing when only one workspace refuses.
        blocked_ids.remove(ws3.id)
        with pytest.raises(TracecatValidationError) as exc_single:
            await delete_only_service.delete_organization(confirmation=org.name)
        assert (
            str(exc_single.value)
            == "1 workspace can't be deleted yet. Ask someone who can see all workspaces."
        )
        blocked_ids.add(ws3.id)
        warn_mock.reset_mock()

        # 2. Role with org:delete + org:workspace:read: full workspace names, IDs, and reasons.
        org_ws_reader_service = OrgService(
            session=session,
            role=Role(
                type="user",
                organization_id=org.id,
                user_id=uuid.uuid4(),
                service_id="tracecat-api",
                scopes=frozenset({"org:delete", "org:workspace:read"}),
            ),
        )
        with pytest.raises(TracecatValidationError) as exc_reader:
            await org_ws_reader_service.delete_organization(confirmation=org.name)

        reader_msg = str(exc_reader.value)
        assert f"ws-secret-a ({ws2.id}): active S3 source" in reader_msg
        assert f"ws-secret-b ({ws3.id}): active S3 source" in reader_msg
        assert "ws-open" not in reader_msg
        warn_mock.assert_called_once_with(
            "Organization deletion refused by workspace delete hooks",
            organization_id=str(org.id),
            blocked_workspaces=expected_logged,
        )
        warn_mock.reset_mock()

        # 3. Platform superuser (even without org:workspace:read in scopes): full details
        #    on both OrgService and AdminOrgService.
        superuser_role = Role(
            type="user",
            organization_id=org.id,
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            is_platform_superuser=True,
            scopes=frozenset({"org:delete"}),
        )
        platform_superuser_role = PlatformRole(
            type="user",
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
        )
        for call in (
            OrgService(session=session, role=superuser_role).delete_organization(
                confirmation=org.name
            ),
            AdminOrgService(
                session=session, role=platform_superuser_role
            ).delete_organization(org.id, confirmation=org.name),
        ):
            with pytest.raises(TracecatValidationError) as exc_su:
                await call
            su_msg = str(exc_su.value)
            assert f"ws-secret-a ({ws2.id}): active S3 source" in su_msg
            assert f"ws-secret-b ({ws3.id}): active S3 source" in su_msg
            warn_mock.assert_called_once_with(
                "Organization deletion refused by workspace delete hooks",
                organization_id=str(org.id),
                blocked_workspaces=expected_logged,
            )
            warn_mock.reset_mock()

    async def test_delete_organization_preflight_passes_and_runs_all_hooks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Preflight clear org",
            slug=f"preflight-clear-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws_ids = sorted(uuid.uuid4() for _ in range(3))
        ws1 = Workspace(id=ws_ids[0], name="ws-1", organization_id=org.id)
        ws2 = Workspace(id=ws_ids[1], name="ws-2", organization_id=org.id)
        ws3 = Workspace(id=ws_ids[2], name="ws-3", organization_id=org.id)
        session.add_all([org, ws1, ws2, ws3])
        await session.commit()

        events: list[tuple[str, str, uuid.UUID]] = []

        async def guarded_hook(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = tx_session
            events.append(("guarded", "check" if dry_run else "delete", workspace_id))

        async def legacy_hook(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            _ = tx_session
            events.append(("legacy", "delete", workspace_id))

        _install(
            monkeypatch,
            _entry("guarded", guarded_hook),
            _entry("legacy", legacy_hook),
        )

        await delete_organization_with_cleanup(
            session, organization=org, operator_user_id=uuid.uuid4()
        )
        await session.commit()

        assert events == [
            ("guarded", "check", ws1.id),
            ("guarded", "check", ws2.id),
            ("guarded", "check", ws3.id),
            ("guarded", "delete", ws1.id),
            ("legacy", "delete", ws1.id),
            ("guarded", "delete", ws2.id),
            ("legacy", "delete", ws2.id),
            ("guarded", "delete", ws3.id),
            ("legacy", "delete", ws3.id),
        ]
        assert (
            await session.scalar(select(Organization).where(Organization.id == org.id))
            is None
        )

    async def test_check_hook_committing_session_raises_and_aborts_org_delete(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
    ) -> None:
        org = Organization(
            id=uuid.uuid4(),
            name="Bad preflight commit org",
            slug=f"bad-preflight-commit-{uuid.uuid4().hex[:8]}",
            is_active=True,
        )
        ws = Workspace(name="ws-1", organization_id=org.id)
        session.add_all([org, ws])
        await session.commit()

        async def bad_preflight_hook(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = (workspace_id, dry_run)
            await tx_session.commit()

        _install(monkeypatch, _entry("bad_commit", bad_preflight_hook))

        with pytest.raises(RuntimeError, match="must not commit or roll back"):
            await delete_organization_with_cleanup(
                session, organization=org, operator_user_id=uuid.uuid4()
            )

        assert (
            await session.scalar(select(Organization).where(Organization.id == org.id))
            is not None
        )

    async def test_hook_committing_session_raises_and_aborts_delete(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, _, service = await self._create_two_workspaces(
            session, svc_organization
        )

        async def bad_committing_hook(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            _ = workspace_id
            await tx_session.commit()

        _install(monkeypatch, _entry("bad_commit", bad_committing_hook))

        with pytest.raises(RuntimeError, match="must not commit or roll back"):
            await service.delete_workspace(target_id)

        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is None
        )

    async def test_check_hook_committing_session_raises_and_aborts_workspace_delete(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, _, service = await self._create_two_workspaces(
            session, svc_organization
        )

        async def bad_preflight_hook(
            tx_session: AsyncSession,
            workspace_id: uuid.UUID,
            *,
            dry_run: bool = False,
        ) -> None:
            _ = (workspace_id, dry_run)
            await tx_session.commit()

        _install(monkeypatch, _entry("bad_commit", bad_preflight_hook))

        with pytest.raises(RuntimeError, match="must not commit or roll back"):
            await service.delete_workspace(target_id)

        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is not None
        )
