"""Trigger source labeling in ``AgentSessionSearchService``."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.agent.common.stream_types import HarnessType
from tracecat.agent.session.search import AgentSessionSearchService
from tracecat.agent.session.search_schemas import TriggerSummary
from tracecat.agent.session.types import AgentSessionEntity
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.db.models import (
    AgentPreset,
    AgentSession,
    Organization,
    Trigger,
    User,
    Workflow,
    Workspace,
)
from tracecat.dsl.schemas import TriggerInputs
from tracecat.identifiers.workflow import WorkflowUUID, generate_exec_id
from tracecat.tiers.enums import Entitlement
from tracecat.triggers.dispatch_types import PublishedWorkflow, Target
from tracecat.triggers.enums import TriggerKind, TriggerStatus
from tracecat.triggers.extensions import load_trigger_extensions
from tracecat.workflow.executions.enums import TriggerType

pytestmark = [pytest.mark.usefixtures("db"), pytest.mark.anyio]


@contextmanager
def _capture_sql(session: AsyncSession) -> Iterator[list[str]]:
    """Record SQL statements executed through ``session``'s engine."""
    sync_bind = session.sync_session.get_bind()
    statements: list[str] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(sync_bind, "before_cursor_execute", _before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(sync_bind, "before_cursor_execute", _before_cursor_execute)


async def _make_preset(session: AsyncSession, workspace_id: uuid.UUID) -> AgentPreset:
    suffix = uuid.uuid4().hex[:6]
    preset = AgentPreset(
        workspace_id=workspace_id,
        name=f"preset-{suffix}",
        slug=f"preset-{suffix}",
        instructions="Help triage alerts.",
        model_name="claude-sonnet-4-5",
        model_provider="anthropic",
    )
    session.add(preset)
    await session.flush()
    return preset


async def _make_trigger(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    name: str,
    kind: TriggerKind | str,
    status: TriggerStatus = TriggerStatus.ONLINE,
) -> Trigger:
    trigger = Trigger(
        workspace_id=workspace_id,
        name=name,
        kind=kind.value if isinstance(kind, TriggerKind) else kind,
        status=status.value,
    )
    session.add(trigger)
    await session.flush()
    return trigger


async def _make_session(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    title: str,
    entity_type: AgentSessionEntity = AgentSessionEntity.AGENT_PRESET,
    entity_id: uuid.UUID | None = None,
    agent_preset_id: uuid.UUID | None = None,
    created_by: uuid.UUID | None = None,
    trigger_chain: list[uuid.UUID] | None = None,
    source_wf_exec_id: str | None = None,
) -> AgentSession:
    agent_session = AgentSession(
        workspace_id=workspace_id,
        title=title,
        entity_type=entity_type.value,
        entity_id=entity_id,
        agent_preset_id=agent_preset_id,
        created_by=created_by,
        harness_type=HarnessType.CLAUDE_CODE.value,
        trigger_chain=list(trigger_chain or []),
        source_wf_exec_id=source_wf_exec_id,
    )
    session.add(agent_session)
    await session.flush()
    return agent_session


def _role_with_scopes(svc_role: Role, scopes: frozenset[str]) -> Role:
    return svc_role.model_copy(update={"scopes": scopes})


async def test_list_items_labels_trigger_started_sessions_and_leaves_test_chat_null(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    user = User(
        id=uuid.uuid4(),
        email=f"tester-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="synthetic",
        settings={},
    )
    workflow = Workflow(
        workspace_id=workspace_id,
        title="Triage workflow",
        description="",
        alias="triage-wf",
    )
    session.add_all([user, workflow])
    await session.flush()

    online_schedule = await _make_trigger(
        session, workspace_id, name="hourly-triage", kind=TriggerKind.SCHEDULE
    )
    offline_webhook = await _make_trigger(
        session,
        workspace_id,
        name="alert-intake",
        kind=TriggerKind.WEBHOOK,
        status=TriggerStatus.OFFLINE,
    )

    schedule_session = await _make_session(
        session,
        workspace_id,
        title="Triage alert 4412",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[online_schedule.id],
    )
    offline_session = await _make_session(
        session,
        workspace_id,
        title="Webhook triage",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[offline_webhook.id],
    )
    test_chat = await _make_session(
        session,
        workspace_id,
        title="trying a new prompt",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        created_by=user.id,
        trigger_chain=[],
    )
    workflow_session = await _make_session(
        session,
        workspace_id,
        title="Workflow agent run",
        entity_type=AgentSessionEntity.WORKFLOW,
        entity_id=workflow.id,
        trigger_chain=[online_schedule.id],
        source_wf_exec_id=generate_exec_id(WorkflowUUID.new(workflow.id)),
    )
    await session.commit()

    role = _role_with_scopes(svc_role, ADMIN_SCOPES)
    page = await AgentSessionSearchService(session, role).list_items(limit=20)
    by_id = {item.id: item for item in page.items}

    assert by_id[schedule_session.id].trigger == TriggerSummary(
        id=online_schedule.id, name="hourly-triage", kind=TriggerKind.SCHEDULE
    )
    assert by_id[offline_session.id].trigger == TriggerSummary(
        id=offline_webhook.id, name="alert-intake", kind=TriggerKind.WEBHOOK
    )
    assert by_id[test_chat.id].trigger is None
    assert by_id[workflow_session.id].trigger is None


async def test_list_items_uses_last_trigger_in_chain(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _always_entitled(
        _session: Any, _org_id: uuid.UUID, _entitlement: Entitlement
    ) -> bool:
        return True

    monkeypatch.setattr(
        "tracecat.agent.session.search.is_org_entitled", _always_entitled
    )
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    upstream = await _make_trigger(
        session, workspace_id, name="upstream-webhook", kind=TriggerKind.WEBHOOK
    )
    firing = await _make_trigger(
        session, workspace_id, name="high-severity-rows", kind=TriggerKind.TABLE
    )
    chained_session = await _make_session(
        session,
        workspace_id,
        title="Chained table run",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[upstream.id, firing.id],
    )
    await session.commit()

    role = _role_with_scopes(svc_role, ADMIN_SCOPES)
    page = await AgentSessionSearchService(session, role).list_items(limit=20)
    by_id = {item.id: item for item in page.items}

    assert by_id[chained_session.id].trigger == TriggerSummary(
        id=firing.id, name="high-severity-rows", kind=TriggerKind.TABLE
    )


async def test_list_items_deleted_trigger_returns_unnamed_summary(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    deleted_trigger_id = uuid.uuid4()
    deleted_session = await _make_session(
        session,
        workspace_id,
        title="From deleted trigger",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[deleted_trigger_id],
    )
    await session.commit()

    role = _role_with_scopes(svc_role, ADMIN_SCOPES)
    page = await AgentSessionSearchService(session, role).list_items(limit=20)
    by_id = {item.id: item for item in page.items}

    assert by_id[deleted_session.id].trigger == TriggerSummary(
        id=None, name=None, kind=None
    )


async def test_list_items_without_trigger_read_scope_returns_null_and_skips_trigger_query(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    schedule = await _make_trigger(
        session, workspace_id, name="hourly-triage", kind=TriggerKind.SCHEDULE
    )
    deleted_trigger_id = uuid.uuid4()
    live_session = await _make_session(
        session,
        workspace_id,
        title="Live trigger run",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[schedule.id],
    )
    deleted_session = await _make_session(
        session,
        workspace_id,
        title="Deleted trigger run",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[deleted_trigger_id],
    )
    await session.commit()

    role = _role_with_scopes(
        svc_role,
        frozenset({"agent:read", "schedule:read", "workflow:read"}),
    )
    with _capture_sql(session) as statements:
        page = await AgentSessionSearchService(session, role).list_items(limit=20)

    by_id = {item.id: item for item in page.items}
    assert by_id[live_session.id].trigger is None
    assert by_id[deleted_session.id].trigger is None
    assert not any("FROM trigger" in stmt for stmt in statements)


async def test_list_items_respects_trigger_kind_read_scope_and_entitlement(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    schedule = await _make_trigger(
        session, workspace_id, name="hourly-triage", kind=TriggerKind.SCHEDULE
    )
    webhook = await _make_trigger(
        session, workspace_id, name="alert-intake", kind=TriggerKind.WEBHOOK
    )
    table_trigger = await _make_trigger(
        session, workspace_id, name="row-watch", kind=TriggerKind.TABLE
    )
    schedule_session = await _make_session(
        session,
        workspace_id,
        title="Schedule run",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[schedule.id],
    )
    webhook_session = await _make_session(
        session,
        workspace_id,
        title="Webhook run",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[webhook.id],
    )
    table_session = await _make_session(
        session,
        workspace_id,
        title="Table run",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[table_trigger.id],
    )
    await session.commit()

    # Has trigger:read + workflow:read + table:read, but NOT schedule:read,
    # and the org lacks the TABLE_TRIGGERS entitlement.
    async def _fake_entitled(
        _session: Any, _org_id: uuid.UUID, entitlement: Entitlement
    ) -> bool:
        return entitlement is not Entitlement.TABLE_TRIGGERS

    monkeypatch.setattr("tracecat.agent.session.search.is_org_entitled", _fake_entitled)
    role = _role_with_scopes(
        svc_role,
        frozenset({"agent:read", "trigger:read", "workflow:read", "table:read"}),
    )
    page = await AgentSessionSearchService(session, role).list_items(limit=20)
    by_id = {item.id: item for item in page.items}

    assert by_id[schedule_session.id].trigger == TriggerSummary(
        id=None, name=None, kind=None
    )
    assert by_id[table_session.id].trigger == TriggerSummary(
        id=None, name=None, kind=None
    )
    assert by_id[webhook_session.id].trigger == TriggerSummary(
        id=webhook.id, name="alert-intake", kind=TriggerKind.WEBHOOK
    )


async def test_list_items_does_not_n_plus_one_trigger_lookups(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    role = _role_with_scopes(svc_role, ADMIN_SCOPES)

    first_trigger = await _make_trigger(
        session, workspace_id, name="trigger-0", kind=TriggerKind.SCHEDULE
    )
    await _make_session(
        session,
        workspace_id,
        title="Run 0",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[first_trigger.id],
    )
    await session.commit()

    with _capture_sql(session) as one_row_sql:
        first_page = await AgentSessionSearchService(session, role).list_items(limit=20)
    assert len(first_page.items) == 1

    for idx in range(1, 7):
        trigger = await _make_trigger(
            session,
            workspace_id,
            name=f"trigger-{idx}",
            kind=TriggerKind.SCHEDULE if idx % 2 == 0 else TriggerKind.WEBHOOK,
        )
        await _make_session(
            session,
            workspace_id,
            title=f"Run {idx}",
            entity_id=preset.id,
            agent_preset_id=preset.id,
            trigger_chain=[trigger.id],
        )
    await session.commit()

    with _capture_sql(session) as seven_row_sql:
        seven_page = await AgentSessionSearchService(session, role).list_items(limit=20)
    assert len(seven_page.items) == 7
    assert all(
        item.trigger is not None and item.trigger.name for item in seven_page.items
    )

    # Constant query count for 1 row vs 7 rows, and exactly one query on trigger.
    assert len(seven_row_sql) == len(one_row_sql)
    trigger_queries = [stmt for stmt in seven_row_sql if "FROM trigger" in stmt]
    assert len(trigger_queries) == 1


async def test_list_items_other_workspace_trigger_never_leaks_name(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    other_org = Organization(name="Other Org", slug=f"other-{uuid.uuid4().hex[:8]}")
    session.add(other_org)
    await session.flush()
    other_workspace = Workspace(
        name="Other Workspace",
        organization_id=other_org.id,
    )
    session.add(other_workspace)
    await session.flush()

    foreign_trigger = await _make_trigger(
        session,
        other_workspace.id,
        name="secret-foreign-trigger",
        kind=TriggerKind.SCHEDULE,
    )
    preset = await _make_preset(session, workspace_id)
    local_session = await _make_session(
        session,
        workspace_id,
        title="Cross-workspace chain test",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[foreign_trigger.id],
    )
    await session.commit()

    role = _role_with_scopes(svc_role, ADMIN_SCOPES)
    page = await AgentSessionSearchService(session, role).list_items(limit=20)
    by_id = {item.id: item for item in page.items}

    assert by_id[local_session.id].trigger == TriggerSummary(
        id=None, name=None, kind=None
    )


async def test_list_items_preserves_trigger_after_workflow_continuation(
    session: AsyncSession, svc_role: Role
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    user = User(
        id=uuid.uuid4(),
        email=f"cont-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="synthetic",
        settings={},
    )
    workflow = Workflow(
        workspace_id=workspace_id,
        title="Follow-up workflow",
        description="",
        alias="follow-up-wf",
    )
    session.add_all([user, workflow])
    await session.flush()

    schedule = await _make_trigger(
        session, workspace_id, name="hourly-triage", kind=TriggerKind.SCHEDULE
    )
    wf_exec_id = generate_exec_id(WorkflowUUID.new(workflow.id))

    # Trigger-started preset session later continued by a workflow (sets
    # source_wf_exec_id while keeping entity_type="agent_preset", created_by=None).
    continued_trigger_session = await _make_session(
        session,
        workspace_id,
        title="Triage alert 4412",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        created_by=None,
        trigger_chain=[schedule.id],
        source_wf_exec_id=wf_exec_id,
    )
    # User test chat later continued by a triggered workflow must stay "Test".
    continued_test_chat = await _make_session(
        session,
        workspace_id,
        title="trying a new prompt",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        created_by=user.id,
        trigger_chain=[schedule.id],
        source_wf_exec_id=wf_exec_id,
    )
    await session.commit()

    role = _role_with_scopes(svc_role, ADMIN_SCOPES)
    page = await AgentSessionSearchService(session, role).list_items(limit=20)
    by_id = {item.id: item for item in page.items}

    assert by_id[continued_trigger_session.id].trigger == TriggerSummary(
        id=schedule.id, name="hourly-triage", kind=TriggerKind.SCHEDULE
    )
    assert by_id[continued_test_chat.id].trigger is None


class _FakeEqHandler:
    def __init__(
        self,
        *,
        entitlement: Entitlement | None = Entitlement.TRIGGER_TARGETS,
        read_scope: str | None = None,
    ) -> None:
        self._entitlement = entitlement
        self._read_scope = read_scope

    @property
    def kind(self) -> str:
        return "event_queue"

    @property
    def entitlement(self) -> Entitlement | None:
        return self._entitlement

    @property
    def read_scope(self) -> str | None:
        return self._read_scope

    @property
    def trigger_type(self) -> TriggerType:
        return TriggerType.WEBHOOK

    @property
    def agent_event_notice(self) -> str | None:
        return None

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]:
        del session, row_ids
        return {}

    def workflow_payload(
        self, payload: Mapping[str, object], published: PublishedWorkflow
    ) -> TriggerInputs | None:
        del published
        return payload

    def agent_event(self, payload: Mapping[str, object]) -> Mapping[str, object]:
        return payload


class _FakeEqExtension:
    def __init__(self, handler: _FakeEqHandler) -> None:
        self._handler = handler

    def handlers(self) -> Sequence[_FakeEqHandler]:
        return (self._handler,)

    def target_dispatchers(self) -> Sequence[Any]:
        return ()


async def test_list_items_resolves_extension_event_queue_trigger(
    session: AsyncSession, svc_role: Role, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_id = svc_role.workspace_id
    assert workspace_id is not None
    preset = await _make_preset(session, workspace_id)
    eq_trigger = await _make_trigger(
        session, workspace_id, name="firewall-queue", kind="event_queue"
    )
    eq_session = await _make_session(
        session,
        workspace_id,
        title="Queued alert",
        entity_id=preset.id,
        agent_preset_id=preset.id,
        trigger_chain=[eq_trigger.id],
    )
    await session.commit()

    def _register(handler: _FakeEqHandler | None) -> None:
        if handler is None:
            entries: list[Any] = []
        else:
            entry = Mock()
            entry.name = "event_queue_ext"
            entry.load.return_value = lambda: _FakeEqExtension(handler)
            entries = [entry]
        monkeypatch.setattr(
            "tracecat.triggers.extensions.entry_points",
            lambda *, group: entries if group == "tracecat.trigger_handlers" else [],
        )
        load_trigger_extensions.cache_clear()

    role = _role_with_scopes(svc_role, ADMIN_SCOPES)
    try:
        # Uninstalled extension fails closed to an unnamed TriggerSummary.
        _register(None)
        uninstalled = await AgentSessionSearchService(session, role).list_items(
            limit=20
        )
        assert {i.id: i for i in uninstalled.items}[
            eq_session.id
        ].trigger == TriggerSummary()

        # Installed + entitled resolves id, name, and kind.
        _register(_FakeEqHandler(entitlement=Entitlement.TRIGGER_TARGETS))
        monkeypatch.setattr(
            "tracecat.agent.session.search.is_org_entitled",
            lambda _s, _org, _ent: _async_bool(True),
        )
        entitled = await AgentSessionSearchService(session, role).list_items(limit=20)
        assert {i.id: i for i in entitled.items}[eq_session.id].trigger == (
            TriggerSummary(id=eq_trigger.id, name="firewall-queue", kind="event_queue")
        )

        # Unentitled org hides id, name, and kind.
        monkeypatch.setattr(
            "tracecat.agent.session.search.is_org_entitled",
            lambda _s, _org, _ent: _async_bool(False),
        )
        unentitled = await AgentSessionSearchService(session, role).list_items(limit=20)
        assert {i.id: i for i in unentitled.items}[
            eq_session.id
        ].trigger == TriggerSummary()

        # Optional extension read_scope is enforced when declared.
        _register(
            _FakeEqHandler(
                entitlement=Entitlement.TRIGGER_TARGETS,
                read_scope="event_queue:read",
            )
        )
        monkeypatch.setattr(
            "tracecat.agent.session.search.is_org_entitled",
            lambda _s, _org, _ent: _async_bool(True),
        )
        limited = await AgentSessionSearchService(
            session,
            _role_with_scopes(svc_role, frozenset({"trigger:read", "agent:read"})),
        ).list_items(limit=20)
        assert {i.id: i for i in limited.items}[
            eq_session.id
        ].trigger == TriggerSummary()
    finally:
        load_trigger_extensions.cache_clear()


async def _async_bool(value: bool) -> bool:
    return value
