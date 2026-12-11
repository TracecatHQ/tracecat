"""Workspace-delete hook discovery, validation, and transaction atomicity."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.membership import grant_workspace_membership
from tracecat.auth.schemas import UserRole
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import Membership, Organization, User, Workspace
from tracecat.organization.management import delete_organization_with_cleanup
from tracecat.workspaces import delete_hooks
from tracecat.workspaces.service import WorkspaceService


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
        seen: list[uuid.UUID] = []

        async def record_tombstone(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            seen.append(workspace_id)
            # Mutate a surviving row in the same transaction to prove atomicity.
            await tx_session.execute(
                update(Workspace)
                .where(Workspace.id == survivor_id)
                .values(name=f"tombstone:{workspace_id}")
            )

        _install(monkeypatch, _entry("tombstone", record_tombstone))

        await service.delete_workspace(target_id)

        assert seen == [target_id]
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

    async def test_hook_write_rolls_back_when_workspace_drop_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session: AsyncSession,
        svc_organization: Organization,
    ) -> None:
        target_id, survivor_id, service = await self._create_two_workspaces(
            session, svc_organization
        )

        async def write_tombstone(
            tx_session: AsyncSession, workspace_id: uuid.UUID
        ) -> None:
            await tx_session.execute(
                update(Workspace)
                .where(Workspace.id == survivor_id)
                .values(name=f"tombstone:{workspace_id}")
            )

        _install(monkeypatch, _entry("tombstone", write_tombstone))
        monkeypatch.setattr(
            "tracecat.workspaces.service.CaseFieldsService.drop_workspace_schema",
            AsyncMock(side_effect=RuntimeError("schema drop failed")),
        )

        with pytest.raises(RuntimeError, match="schema drop failed"):
            await service.delete_workspace(target_id)

        assert (
            await session.scalar(select(Workspace).where(Workspace.id == target_id))
            is not None
        )
        survivor_name = await session.scalar(
            select(Workspace.name).where(Workspace.id == survivor_id)
        )
        assert survivor_name == "survivor-workspace"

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
        schedule_list_mock = AsyncMock(return_value=[])
        monkeypatch.setattr(
            "tracecat.workspaces.service.WorkflowSchedulesService.list_schedules",
            schedule_list_mock,
        )

        with pytest.raises(RuntimeError, match="refused by extension"):
            await service.delete_workspace(target_id)

        schedule_list_mock.assert_not_called()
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

        seen: list[uuid.UUID] = []

        async def record(tx_session: AsyncSession, workspace_id: uuid.UUID) -> None:
            _ = tx_session
            seen.append(workspace_id)

        _install(monkeypatch, _entry("recorder", record))

        await delete_organization_with_cleanup(
            session, organization=org, operator_user_id=uuid.uuid4()
        )
        await session.commit()

        assert set(seen) == {ws1.id, ws2.id}
        assert (
            await session.scalar(select(Organization).where(Organization.id == org.id))
            is None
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
            is not None
        )
