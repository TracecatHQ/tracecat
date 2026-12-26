"""Trigger extension discovery, validation, scope checks, and outbox dispatch."""

from __future__ import annotations

import contextlib
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tracecat.auth.types import Role
from tracecat.db.models import (
    AgentPreset,
    CaseTrigger,
    EventOutbox,
    Table,
    TableTrigger,
    Trigger,
    TriggerBinding,
    TriggerExtensionConfig,
    Webhook,
    Workflow,
    WorkflowDefinition,
    Workspace,
)
from tracecat.dsl.common import DSLInput
from tracecat.dsl.schemas import TriggerInputs
from tracecat.exceptions import ScopeDeniedError
from tracecat.tiers.enums import Entitlement
from tracecat.triggers import dispatch, extensions
from tracecat.triggers import start as trigger_start
from tracecat.triggers.dispatch import TriggerOutboxDispatcher, find_outbox_handler
from tracecat.triggers.dispatch_types import (
    ClaimedRow,
    ExtensionTarget,
    PublishedWorkflow,
    StartOutcome,
    Target,
)
from tracecat.triggers.enums import (
    EventSourceKind,
    TableTriggerOperation,
    TriggerKind,
    TriggerStatus,
    TriggerTargetType,
)
from tracecat.triggers.exceptions import TriggerError
from tracecat.triggers.extensions import execute_scope_for, load_trigger_extensions
from tracecat.triggers.handlers import TRIGGER_HANDLERS
from tracecat.triggers.handlers import webhook as webhook_handler
from tracecat.triggers.handlers.base import OUTBOX_TARGET_COLUMNS, build_outbox_targets
from tracecat.triggers.handlers.webhook import WebhookEvent
from tracecat.triggers.schemas import (
    AwsSnsSourceConfig,
    EventSourceCreate,
    EventSourceUpdate,
    ObjectStorageTriggerConfig,
    TableTriggerConfig,
    TriggerCreate,
    TriggerUpdate,
)
from tracecat.triggers.service import TriggersService, select_bindings
from tracecat.triggers.start import trigger_exec_id
from tracecat.webhooks import service as webhook_service
from tracecat.webhooks import targets as webhook_targets
from tracecat.webhooks.targets import start_webhook_targets
from tracecat.workflow.case_triggers.service import CaseTriggersService
from tracecat.workflow.executions.enums import TriggerType


@pytest.fixture(autouse=True)
def clean_extension_cache() -> Iterator[None]:
    load_trigger_extensions.cache_clear()
    yield
    load_trigger_extensions.cache_clear()


def _entry(name: str, obj: object) -> SimpleNamespace:
    return SimpleNamespace(name=name, load=Mock(return_value=obj))


def _install(monkeypatch: pytest.MonkeyPatch, *entries: SimpleNamespace) -> None:
    monkeypatch.setattr(extensions, "entry_points", Mock(return_value=list(entries)))
    load_trigger_extensions.cache_clear()


def _read_skip_counts(reader: InMemoryMetricReader) -> dict[tuple[str, str], int]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    counts: dict[tuple[str, str], int] = {}
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name != "triggers.dispatch.extension_skips":
                    continue
                for point in metric.data.data_points:
                    assert isinstance(point, NumberDataPoint)
                    attrs = point.attributes or {}
                    key = (str(attrs["reason"]), str(attrs["surface"]))
                    counts[key] = int(point.value)
    return counts


class FakeOutboxHandler:
    """Extension trigger handler that matches outbox rows by ``trigger_id``."""

    def __init__(
        self,
        kind: str = "ext_custom",
        *,
        entitlement: Entitlement | None = None,
    ) -> None:
        self._kind = kind
        self._entitlement = entitlement

    @property
    def kind(self) -> str:
        return self._kind

    @property
    def entitlement(self) -> Entitlement | None:
        return self._entitlement

    @property
    def trigger_type(self) -> TriggerType:
        return TriggerType.WEBHOOK

    @property
    def agent_event_notice(self) -> str | None:
        return "Custom extension event."

    async def match_outbox_rows(
        self, session: AsyncSession, row_ids: Sequence[int]
    ) -> dict[int, list[Target]]:
        if not row_ids:
            return {}
        rows = (
            await session.execute(
                select(*OUTBOX_TARGET_COLUMNS)
                .select_from(EventOutbox)
                .join(
                    Trigger,
                    (Trigger.id == EventOutbox.trigger_id)
                    & (Trigger.workspace_id == EventOutbox.workspace_id)
                    & (Trigger.kind == self._kind)
                    & (Trigger.status == TriggerStatus.ONLINE.value),
                )
                .join(
                    TriggerBinding,
                    (TriggerBinding.trigger_id == Trigger.id)
                    & (TriggerBinding.workspace_id == Trigger.workspace_id)
                    & (TriggerBinding.status == TriggerStatus.ONLINE.value),
                )
                .where(EventOutbox.id.in_(row_ids))
            )
        ).tuples()
        return build_outbox_targets(rows)

    def workflow_payload(
        self, payload: Mapping[str, object], published: PublishedWorkflow
    ) -> TriggerInputs | None:
        del published
        return payload

    def agent_event(self, payload: Mapping[str, object]) -> Mapping[str, object]:
        return payload


@dataclass
class RecordedDispatch:
    row: ClaimedRow
    target: ExtensionTarget
    role: Role
    trigger_chain: tuple[uuid.UUID, ...]
    prepared: object


class FakeTargetDispatcher:
    """Extension target dispatcher that records ``prepare_batch`` and ``dispatch``."""

    def __init__(
        self,
        target_type: str = "ext_sink",
        *,
        execute_scope: str | None = "workflow:execute",
        side_effect: Exception | None = None,
    ) -> None:
        self._target_type = target_type
        self._execute_scope = execute_scope
        self.side_effect = side_effect
        self.prepare_calls: list[list[ExtensionTarget]] = []
        self.dispatch_calls: list[RecordedDispatch] = []

    @property
    def target_type(self) -> str:
        return self._target_type

    @property
    def execute_scope(self) -> str | None:
        return self._execute_scope

    async def prepare_batch(
        self, session: AsyncSession, targets: Sequence[ExtensionTarget]
    ) -> object:
        # Verify the DB session is live during prepare_batch.
        target_ids = [t.target_trigger_id for t in targets]
        found = set(
            (
                await session.scalars(
                    select(Trigger.id).where(Trigger.id.in_(target_ids))
                )
            ).all()
        )
        self.prepare_calls.append(list(targets))
        return {"live_target_triggers": found}

    async def dispatch(
        self,
        *,
        row: ClaimedRow,
        target: ExtensionTarget,
        role: Role,
        trigger_chain: Sequence[uuid.UUID],
        prepared: object,
    ) -> StartOutcome:
        self.dispatch_calls.append(
            RecordedDispatch(
                row=row,
                target=target,
                role=role,
                trigger_chain=tuple(trigger_chain),
                prepared=prepared,
            )
        )
        if self.side_effect is not None:
            raise self.side_effect
        return "started"


class FakeTriggerExtension:
    def __init__(
        self,
        handlers: Sequence[Any] = (),
        dispatchers: Sequence[Any] = (),
    ) -> None:
        self._handlers = tuple(handlers)
        self._dispatchers = tuple(dispatchers)

    def handlers(self) -> Sequence[Any]:
        return self._handlers

    def target_dispatchers(self) -> Sequence[Any]:
        return self._dispatchers


# ----- Pure loader & contract tests -----


def test_no_extensions_installed_leaves_defaults_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch)
    loaded = load_trigger_extensions()
    assert dict(loaded.handlers) == {}
    assert dict(loaded.dispatchers) == {}
    assert isinstance(loaded.handlers, MappingProxyType)
    assert isinstance(loaded.dispatchers, MappingProxyType)
    assert set(TRIGGER_HANDLERS) == set(TriggerKind)
    assert (
        find_outbox_handler(TriggerKind.TABLE.value)
        is TRIGGER_HANDLERS[TriggerKind.TABLE]
    )
    assert find_outbox_handler("ext_custom") is None
    assert execute_scope_for(TriggerTargetType.WORKFLOW.value) == "workflow:execute"
    assert execute_scope_for(TriggerTargetType.AGENT.value) == "agent:execute"
    # Unknown/uninstalled target types fail closed with ScopeDeniedError.
    with pytest.raises(ScopeDeniedError):
        execute_scope_for("ext_sink")


def test_loader_registers_valid_extensions_and_exposes_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = FakeOutboxHandler("ext_custom")
    dispatcher = FakeTargetDispatcher("ext_sink", execute_scope="trigger:update")
    no_scope_dispatcher = FakeTargetDispatcher("ext_open", execute_scope=None)
    _install(
        monkeypatch,
        _entry(
            "beta_ext",
            lambda: FakeTriggerExtension(dispatchers=[dispatcher, no_scope_dispatcher]),
        ),
        _entry("alpha_ext", lambda: FakeTriggerExtension(handlers=[handler])),
    )

    loaded = load_trigger_extensions()
    assert loaded.handlers["ext_custom"] is handler
    assert loaded.dispatchers["ext_sink"] is dispatcher
    assert find_outbox_handler("ext_custom") is handler
    assert execute_scope_for("ext_sink") == "trigger:update"
    assert execute_scope_for("ext_open") is None


@pytest.mark.parametrize(
    (
        "entries",
        "bad_extension",
        "error_type",
        "expected_handlers",
        "expected_dispatchers",
    ),
    [
        (
            [_entry("Bad-Name", lambda: FakeTriggerExtension())],
            "Bad-Name",
            "ValueError",
            set(),
            set(),
        ),
        (
            [_entry("1starts_with_digit", lambda: FakeTriggerExtension())],
            "1starts_with_digit",
            "ValueError",
            set(),
            set(),
        ),
        (
            [_entry("a" * 51, lambda: FakeTriggerExtension())],
            "a" * 51,
            "ValueError",
            set(),
            set(),
        ),
        (
            [
                _entry(
                    "dup",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("ext_first")]
                    ),
                ),
                _entry(
                    "dup",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("ext_second")]
                    ),
                ),
            ],
            "dup",
            "ValueError",
            {"ext_first"},
            set(),
        ),
        ([_entry("not_callable", object())], "not_callable", "TypeError", set(), set()),
        (
            [_entry("not_ext", lambda: object())],
            "not_ext",
            "TypeError",
            set(),
            set(),
        ),
        (
            [_entry("bad_handler", lambda: FakeTriggerExtension(handlers=[object()]))],
            "bad_handler",
            "TypeError",
            set(),
            set(),
        ),
        (
            [
                _entry(
                    "bad_disp",
                    lambda: FakeTriggerExtension(dispatchers=[object()]),
                )
            ],
            "bad_disp",
            "TypeError",
            set(),
            set(),
        ),
        # Collisions with built-in kinds and target types.
        (
            [
                _entry(
                    "collide_kind",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler(TriggerKind.TABLE.value)]
                    ),
                )
            ],
            "collide_kind",
            "ValueError",
            set(),
            set(),
        ),
        (
            [
                _entry(
                    "collide_target",
                    lambda: FakeTriggerExtension(
                        dispatchers=[
                            FakeTargetDispatcher(TriggerTargetType.WORKFLOW.value)
                        ]
                    ),
                )
            ],
            "collide_target",
            "ValueError",
            set(),
            set(),
        ),
        # Collisions between two extensions: first wins, second is skipped.
        (
            [
                _entry(
                    "ext_a",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("ext_dup")]
                    ),
                ),
                _entry(
                    "ext_b",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("ext_dup")]
                    ),
                ),
            ],
            "ext_b",
            "ValueError",
            {"ext_dup"},
            set(),
        ),
        (
            [
                _entry(
                    "ext_a",
                    lambda: FakeTriggerExtension(
                        dispatchers=[FakeTargetDispatcher("ext_dup")]
                    ),
                ),
                _entry(
                    "ext_b",
                    lambda: FakeTriggerExtension(
                        dispatchers=[FakeTargetDispatcher("ext_dup")]
                    ),
                ),
            ],
            "ext_b",
            "ValueError",
            set(),
            {"ext_dup"},
        ),
        # Malformed kind and target_type identifiers.
        (
            [
                _entry(
                    "bad_kind_case",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("BadKind")]
                    ),
                )
            ],
            "bad_kind_case",
            "ValueError",
            set(),
            set(),
        ),
        (
            [
                _entry(
                    "bad_kind_len",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("a" * 33)]
                    ),
                )
            ],
            "bad_kind_len",
            "ValueError",
            set(),
            set(),
        ),
        (
            [
                _entry(
                    "bad_target_hyphen",
                    lambda: FakeTriggerExtension(
                        dispatchers=[FakeTargetDispatcher("bad-type")]
                    ),
                )
            ],
            "bad_target_hyphen",
            "ValueError",
            set(),
            set(),
        ),
        (
            [
                _entry(
                    "bad_target_len",
                    lambda: FakeTriggerExtension(
                        dispatchers=[FakeTargetDispatcher("a" * 17)]
                    ),
                )
            ],
            "bad_target_len",
            "ValueError",
            set(),
            set(),
        ),
        # Atomicity: a later bad dispatcher rejects the entire entry point.
        (
            [
                _entry(
                    "partial_bad",
                    lambda: FakeTriggerExtension(
                        handlers=[FakeOutboxHandler("ext_partial")],
                        dispatchers=[
                            FakeTargetDispatcher(TriggerTargetType.WORKFLOW.value)
                        ],
                    ),
                )
            ],
            "partial_bad",
            "ValueError",
            set(),
            set(),
        ),
        # Duplicate kind within a single entry point rejects the entry point atomically.
        (
            [
                _entry(
                    "self_dup",
                    lambda: FakeTriggerExtension(
                        handlers=[
                            FakeOutboxHandler("ext_same"),
                            FakeOutboxHandler("ext_same"),
                        ]
                    ),
                )
            ],
            "self_dup",
            "ValueError",
            set(),
            set(),
        ),
    ],
    ids=[
        "bad_ep_name",
        "digit_ep_name",
        "long_ep_name",
        "duplicate_ep",
        "not_callable",
        "not_extension",
        "invalid_handler",
        "invalid_dispatcher",
        "builtin_kind_collision",
        "builtin_target_collision",
        "cross_ext_kind_collision",
        "cross_ext_target_collision",
        "bad_kind_chars",
        "kind_too_long",
        "bad_target_chars",
        "target_too_long",
        "atomic_partial_failure",
        "self_duplicate_kind",
    ],
)
def test_loader_skips_invalid_and_colliding_extensions_with_warning(
    monkeypatch: pytest.MonkeyPatch,
    entries: list[SimpleNamespace],
    bad_extension: str,
    error_type: str,
    expected_handlers: set[str],
    expected_dispatchers: set[str],
) -> None:
    _install(monkeypatch, *entries)
    with patch.object(extensions, "logger") as log:
        loaded = load_trigger_extensions()
    assert set(loaded.handlers) == expected_handlers
    assert set(loaded.dispatchers) == expected_dispatchers
    assert log.warning.call_count == 1
    assert log.warning.call_args.kwargs["extension"] == bad_extension
    assert log.warning.call_args.kwargs["error_type"] == error_type


def test_loader_isolates_broken_extension_and_caches_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One broken extension does not block a good one and is logged only once."""
    good_handler = FakeOutboxHandler("ext_good")
    good_dispatcher = FakeTargetDispatcher("ext_sink", execute_scope="trigger:update")
    broken_entry = SimpleNamespace(
        name="broken_ext",
        load=Mock(side_effect=ImportError("missing dependency")),
    )
    good_entry = _entry(
        "good_ext",
        lambda: FakeTriggerExtension(
            handlers=[good_handler], dispatchers=[good_dispatcher]
        ),
    )
    _install(monkeypatch, broken_entry, good_entry)

    with patch.object(extensions, "logger") as log:
        first = load_trigger_extensions()
        second = load_trigger_extensions()

    assert first is second
    assert first.handlers["ext_good"] is good_handler
    assert first.dispatchers["ext_sink"] is good_dispatcher
    assert broken_entry.load.call_count == 1
    assert log.warning.call_count == 1
    assert log.warning.call_args.kwargs["extension"] == "broken_ext"
    assert log.warning.call_args.kwargs["error_type"] == "ImportError"


def test_loader_failed_entry_does_not_block_valid_same_named_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken entry point does not claim its name for later valid entries."""
    good_handler = FakeOutboxHandler("ext_recovered")
    broken_first = SimpleNamespace(
        name="shared_name",
        load=Mock(side_effect=ImportError("broken first")),
    )
    valid_second = _entry(
        "shared_name",
        lambda: FakeTriggerExtension(handlers=[good_handler]),
    )
    _install(monkeypatch, broken_first, valid_second)

    with patch.object(extensions, "logger") as log:
        loaded = load_trigger_extensions()

    assert loaded.handlers["ext_recovered"] is good_handler
    assert log.warning.call_count == 1
    assert log.warning.call_args.kwargs["extension"] == "shared_name"
    assert log.warning.call_args.kwargs["error_type"] == "ImportError"


# ----- End-to-end DB dispatch, service, and webhook hand-off tests -----


def _definition_content() -> dict[str, Any]:
    dsl = DSLInput.model_validate(
        {
            "title": "On extension event",
            "description": "",
            "entrypoint": {"ref": "start"},
            "actions": [
                {
                    "ref": "start",
                    "action": "core.transform.reshape",
                    "args": {"value": "ok"},
                }
            ],
        }
    )
    return dsl.model_dump(exclude_unset=True)


@dataclass
class _Starts:
    workflow: AsyncMock = field(default_factory=AsyncMock)
    create_session: AsyncMock = field(default_factory=AsyncMock)
    agent: AsyncMock = field(default_factory=AsyncMock)


@pytest.fixture
async def outbox(session: AsyncSession) -> AsyncSession:
    await session.execute(delete(EventOutbox))
    await session.flush()
    return session


@pytest.fixture
def patched_starts(outbox: AsyncSession) -> Iterator[_Starts]:
    recorded = _Starts()
    recorded.create_session.return_value = (object(), True)

    @contextlib.asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        try:
            yield outbox
        except Exception:
            await outbox.rollback()
            raise

    class _Executions:
        @staticmethod
        async def connect(**_: Any) -> Any:
            return type(
                "Svc",
                (),
                {"create_workflow_execution_wait_for_start": recorded.workflow},
            )()

    class _Sessions:
        @staticmethod
        @contextlib.asynccontextmanager
        async def with_session(**_: Any) -> AsyncIterator[Any]:
            yield type(
                "Svc",
                (),
                {
                    "get_or_create_session": recorded.create_session,
                    "start_message": recorded.agent,
                },
            )()

    with (
        patch.object(
            dispatch, "get_async_session_bypass_rls_context_manager", _session
        ),
        patch.object(
            webhook_targets, "get_async_session_bypass_rls_context_manager", _session
        ),
        patch.object(dispatch, "WorkflowExecutionsService", _Executions),
        patch.object(webhook_targets, "WorkflowExecutionsService", _Executions),
        patch.object(dispatch, "AgentSessionService", _Sessions),
        patch.object(webhook_targets, "AgentSessionService", _Sessions),
        patch.object(dispatch, "is_org_entitled", AsyncMock(return_value=True)),
        patch.object(webhook_handler, "is_org_entitled", AsyncMock(return_value=True)),
    ):
        yield recorded


async def _add_published_workflow(
    session: AsyncSession, workspace_id: uuid.UUID
) -> Workflow:
    wf = Workflow(
        workspace_id=workspace_id,
        title=f"wf-{uuid.uuid4().hex[:6]}",
        description="",
        version=1,
    )
    session.add(wf)
    await session.flush()
    session.add(
        WorkflowDefinition(
            workspace_id=workspace_id,
            workflow_id=wf.id,
            version=1,
            content=_definition_content(),
        )
    )
    await session.flush()
    return wf


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_extension_kind_and_target_dispatch_end_to_end(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extension kind row dispatches both a built-in workflow and an
    extension target through ``TriggerOutboxDispatcher``."""
    handler = FakeOutboxHandler("ext_custom")
    dispatcher = FakeTargetDispatcher("ext_sink")
    _install(
        monkeypatch,
        _entry(
            "sample_ext",
            lambda: FakeTriggerExtension(handlers=[handler], dispatchers=[dispatcher]),
        ),
    )

    ws = svc_workspace.id
    source_trigger = Trigger(
        workspace_id=ws, kind="ext_custom", name="Custom source", status="online"
    )
    sink_trigger = Trigger(
        workspace_id=ws, kind="ext_custom", name="Custom sink", status="online"
    )
    wf = await _add_published_workflow(outbox, ws)
    outbox.add_all([source_trigger, sink_trigger])
    await outbox.flush()
    outbox.add(
        TriggerExtensionConfig(
            trigger_id=source_trigger.id,
            workspace_id=ws,
            extension_name="sample_ext",
            kind="ext_custom",
            config={"mode": "demo"},
        )
    )
    wf_binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=source_trigger.id,
        target_type="workflow",
        workflow_id=wf.id,
    )
    ext_binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=source_trigger.id,
        target_type="ext_sink",
        target_trigger_id=sink_trigger.id,
    )
    outbox.add_all([wf_binding, ext_binding])
    await outbox.flush()

    upstream_hop = uuid.uuid4()
    row = EventOutbox(
        workspace_id=ws,
        kind="ext_custom",
        trigger_id=source_trigger.id,
        occurrence_key=secrets.token_hex(16),
        payload={"alert": "high"},
        chain=[upstream_hop],
    )
    outbox.add(row)
    await outbox.commit()

    result = await TriggerOutboxDispatcher().dispatch_batch()

    assert (result.claimed, result.delivered, result.retrying) == (1, 1, 0)
    assert (
        await outbox.scalar(select(EventOutbox).where(EventOutbox.id == row.id)) is None
    )

    # Built-in workflow target received the event with extended trigger_chain.
    (wf_call,) = patched_starts.workflow.await_args_list
    assert wf_call.kwargs["wf_exec_id"] == trigger_exec_id(
        wf_binding.id, row.occurrence_key, wf.id
    )
    assert wf_call.kwargs["payload"] == {"alert": "high"}
    assert wf_call.kwargs["trigger_chain"] == [upstream_hop, source_trigger.id]

    # Extension target ran prepare_batch once and dispatch with row.trigger_id + chain.
    assert len(dispatcher.prepare_calls) == 1
    assert [t.binding_id for t in dispatcher.prepare_calls[0]] == [ext_binding.id]
    (ext_call,) = dispatcher.dispatch_calls
    assert ext_call.row.id == row.id
    assert ext_call.row.trigger_id == source_trigger.id
    assert ext_call.target == ExtensionTarget(
        binding_id=ext_binding.id,
        workspace_id=ws,
        target_type="ext_sink",
        target_trigger_id=sink_trigger.id,
        trigger_name="Custom source",
        trigger_id=source_trigger.id,
    )
    assert ext_call.role.workspace_id == ws
    assert ext_call.trigger_chain == (upstream_hop, source_trigger.id)
    assert ext_call.prepared == {"live_target_triggers": {sink_trigger.id}}


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_builtin_table_trigger_feeds_extension_target_and_handles_errors(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A built-in ``table`` trigger bound to an extension target dispatches via
    ``dispatch.py``; transient errors retry and permanent errors drop."""
    dispatcher = FakeTargetDispatcher("ext_sink", side_effect=RuntimeError("transient"))
    _install(
        monkeypatch,
        _entry("sample_ext", lambda: FakeTriggerExtension(dispatchers=[dispatcher])),
    )

    ws = svc_workspace.id
    tbl = Table(workspace_id=ws, name=f"alerts_{uuid.uuid4().hex[:8]}")
    src = Trigger(workspace_id=ws, kind="table", name="Table src", status="online")
    dst = Trigger(workspace_id=ws, kind="ext_custom", name="Sink", status="online")
    outbox.add_all([tbl, src, dst])
    await outbox.flush()
    outbox.add(
        TableTrigger(
            trigger_id=src.id,
            workspace_id=ws,
            table_id=tbl.id,
            operations=["insert"],
        )
    )
    outbox.add(
        TriggerBinding(
            workspace_id=ws,
            trigger_id=src.id,
            target_type="ext_sink",
            target_trigger_id=dst.id,
        )
    )
    row = EventOutbox(
        workspace_id=ws,
        kind="table",
        trigger_id=src.id,
        occurrence_key=secrets.token_hex(16),
        payload={"operation": "insert", "row": {"id": "1"}, "previous": None},
    )
    outbox.add(row)
    await outbox.commit()

    # Transient failure retries the row and records last_error.
    retry_res = await TriggerOutboxDispatcher().dispatch_batch()
    assert (retry_res.claimed, retry_res.delivered, retry_res.retrying) == (1, 0, 1)
    saved = await outbox.scalar(
        select(EventOutbox)
        .where(EventOutbox.id == row.id)
        .execution_options(populate_existing=True)
    )
    assert saved is not None
    assert saved.last_error is not None
    assert "RuntimeError: transient" in saved.last_error

    # Permanent error drops the target and delivers (deletes) the row.
    dispatcher.side_effect = ValueError("bad payload")
    saved.next_attempt_at = saved.created_at
    await outbox.commit()
    drop_res = await TriggerOutboxDispatcher().dispatch_batch()
    assert (drop_res.claimed, drop_res.delivered, drop_res.retrying) == (1, 1, 0)
    assert (
        await outbox.scalar(select(EventOutbox).where(EventOutbox.id == row.id)) is None
    )


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_uninstalled_extension_target_is_skipped_and_builtin_readers_ignore_it(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the extension installed, extension bindings are ignored by
    ``TriggersService`` and dropped by the dispatcher while built-in targets run."""
    _install(monkeypatch)

    ws = svc_workspace.id
    tbl = Table(workspace_id=ws, name=f"alerts_{uuid.uuid4().hex[:8]}")
    src = Trigger(workspace_id=ws, kind="table", name="Table src", status="online")
    ext_trig = Trigger(
        workspace_id=ws, kind="ext_custom", name="Hidden ext", status="online"
    )
    wf = await _add_published_workflow(outbox, ws)
    outbox.add_all([tbl, src, ext_trig])
    await outbox.flush()
    outbox.add(
        TableTrigger(
            trigger_id=src.id,
            workspace_id=ws,
            table_id=tbl.id,
            operations=["insert"],
        )
    )
    wf_binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=src.id,
        target_type="workflow",
        workflow_id=wf.id,
    )
    ext_binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=src.id,
        target_type="ext_sink",
        target_trigger_id=ext_trig.id,
    )
    outbox.add_all([wf_binding, ext_binding])
    row = EventOutbox(
        workspace_id=ws,
        kind="table",
        trigger_id=src.id,
        occurrence_key=secrets.token_hex(16),
        payload={"operation": "insert", "row": {"id": "1"}, "previous": None},
    )
    outbox.add(row)
    await outbox.commit()

    # select_bindings excludes the extension binding.
    selected_ids = {
        r[0].id
        for r in (
            await outbox.execute(
                select_bindings().where(TriggerBinding.trigger_id == src.id)
            )
        ).all()
    }
    assert selected_ids == {wf_binding.id}

    # TriggersService refuses direct reads of extension-kind triggers (not found).
    svc = TriggersService(session=outbox, role=svc_role)
    with pytest.raises(TriggerError):
        await svc.get_trigger(ext_trig.id)

    # Dispatcher drops the uninstalled extension target and starts the workflow.
    res = await TriggerOutboxDispatcher().dispatch_batch()
    assert (res.claimed, res.delivered, res.retrying) == (1, 1, 0)
    assert len(patched_starts.workflow.await_args_list) == 1


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_webhook_hands_off_to_dispatcher_when_extension_target_is_installed(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A webhook trigger with an installed extension binding starts its built-in
    targets inline and hands the outbox row off to ``TriggerOutboxDispatcher``."""
    dispatcher = FakeTargetDispatcher("ext_sink", execute_scope="agent:execute")
    _install(
        monkeypatch,
        _entry("sample_ext", lambda: FakeTriggerExtension(dispatchers=[dispatcher])),
    )

    ws = svc_workspace.id
    wf = await _add_published_workflow(outbox, ws)
    wh_trigger = Trigger(
        workspace_id=ws,
        kind=TriggerKind.WEBHOOK.value,
        name="Webhook src",
        status=TriggerStatus.ONLINE.value,
    )
    ext_trig = Trigger(workspace_id=ws, kind="ext_custom", name="Sink", status="online")
    outbox.add_all([wh_trigger, ext_trig])
    await outbox.flush()
    webhook = Webhook(
        workspace_id=ws,
        workflow_id=wf.id,
        trigger_id=wh_trigger.id,
        awaitable=False,
    )
    outbox.add_all(
        [
            webhook,
            TriggerBinding(
                workspace_id=ws,
                trigger_id=wh_trigger.id,
                target_type=TriggerTargetType.WORKFLOW.value,
                workflow_id=wf.id,
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=wh_trigger.id,
                target_type="ext_sink",
                target_trigger_id=ext_trig.id,
            ),
        ]
    )
    await outbox.commit()

    # Scope check enforces the extension dispatcher's execute_scope.
    limited_role = Role(
        type="user",
        workspace_id=ws,
        organization_id=svc_workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"workflow:execute"}),
    )
    with pytest.raises(ScopeDeniedError):
        await webhook_service.authorize_webhook_reach(outbox, limited_role, webhook)

    # Inline webhook start runs the workflow and hands the outbox row off (attempts=0).
    response = await start_webhook_targets(
        workspace_id=ws,
        organization_id=svc_workspace.organization_id,
        trigger_id=wh_trigger.id,
        events=[WebhookEvent(body={"hello": "world"})],
    )
    assert len(response["runs"]) == 1
    assert len(patched_starts.workflow.await_args_list) == 1
    queued = list((await outbox.scalars(select(EventOutbox))).all())
    assert len(queued) == 1
    assert queued[0].attempts == 0

    # Dispatcher picks up the handed-off row and dispatches the extension target.
    dispatch_res = await TriggerOutboxDispatcher().dispatch_batch()
    assert (dispatch_res.claimed, dispatch_res.delivered) == (1, 1)
    assert len(dispatcher.dispatch_calls) == 1
    assert dispatcher.dispatch_calls[0].target.target_trigger_id == ext_trig.id
    assert list((await outbox.scalars(select(EventOutbox))).all()) == []


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_extension_only_batch_skips_workflow_executions_connect(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extension-only batch must not connect WorkflowExecutionsService."""
    del patched_starts
    handler = FakeOutboxHandler("ext_custom")
    dispatcher = FakeTargetDispatcher("ext_sink")
    _install(
        monkeypatch,
        _entry(
            "sample_ext",
            lambda: FakeTriggerExtension(handlers=[handler], dispatchers=[dispatcher]),
        ),
    )

    ws = svc_workspace.id
    src = Trigger(workspace_id=ws, kind="ext_custom", name="Src", status="online")
    dst = Trigger(workspace_id=ws, kind="ext_custom", name="Dst", status="online")
    outbox.add_all([src, dst])
    await outbox.flush()
    outbox.add(
        TriggerBinding(
            workspace_id=ws,
            trigger_id=src.id,
            target_type="ext_sink",
            target_trigger_id=dst.id,
        )
    )
    outbox.add(
        EventOutbox(
            workspace_id=ws,
            kind="ext_custom",
            trigger_id=src.id,
            occurrence_key=secrets.token_hex(16),
            payload={"ok": True},
        )
    )
    await outbox.commit()

    connect_mock = AsyncMock(side_effect=AssertionError("Temporal not needed"))
    with patch.object(dispatch.WorkflowExecutionsService, "connect", connect_mock):
        result = await TriggerOutboxDispatcher().dispatch_batch()

    assert (result.claimed, result.delivered) == (1, 1)
    connect_mock.assert_not_awaited()
    assert len(dispatcher.dispatch_calls) == 1


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_case_trigger_and_builtin_only_scope_checks_skip_extension_bindings(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case triggers never dispatch extension targets, so scope checks ignore them."""
    dispatcher = FakeTargetDispatcher("ext_sink", execute_scope="agent:execute")
    _install(
        monkeypatch,
        _entry("sample_ext", lambda: FakeTriggerExtension(dispatchers=[dispatcher])),
    )

    ws = svc_workspace.id
    wf = await _add_published_workflow(outbox, ws)
    ct_trigger = Trigger(
        workspace_id=ws,
        kind=TriggerKind.CASE_TRIGGER.value,
        name="Case trigger",
        status=TriggerStatus.ONLINE.value,
    )
    dst = Trigger(workspace_id=ws, kind="ext_custom", name="Sink", status="online")
    outbox.add_all([ct_trigger, dst])
    await outbox.flush()
    case_trigger = CaseTrigger(
        workspace_id=ws,
        workflow_id=wf.id,
        trigger_id=ct_trigger.id,
        event_types=["case.created"],
        status=TriggerStatus.ONLINE.value,
    )
    outbox.add_all(
        [
            case_trigger,
            TriggerBinding(
                workspace_id=ws,
                trigger_id=ct_trigger.id,
                target_type="ext_sink",
                target_trigger_id=dst.id,
            ),
        ]
    )
    await outbox.commit()

    # Role lacks both agent:execute and case:read, yet passes because the case
    # trigger has no built-in non-own-workflow targets that can run.
    limited_role = Role(
        type="user",
        workspace_id=ws,
        organization_id=svc_workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"workflow:update"}),
    )
    ct_svc = CaseTriggersService(session=outbox, role=limited_role)
    with patch.object(ct_svc, "has_entitlement", AsyncMock(return_value=True)):
        await ct_svc._check_can_run_other_targets(case_trigger)

    trig_svc = TriggersService(session=outbox, role=limited_role)
    await trig_svc._check_can_run_bound([ct_trigger.id], builtin_targets_only=True)
    with pytest.raises(ScopeDeniedError):
        await trig_svc._check_can_run_bound([ct_trigger.id], builtin_targets_only=False)

    # Uninstalled extension binding fails closed with ScopeDeniedError even for
    # callers holding trigger:update (both webhooks and TriggersService).
    _install(monkeypatch)
    wh_trig = Trigger(
        workspace_id=ws,
        kind=TriggerKind.WEBHOOK.value,
        name="Webhook dormant",
        status=TriggerStatus.ONLINE.value,
    )
    outbox.add(wh_trig)
    await outbox.flush()
    wh = Webhook(
        workspace_id=ws, workflow_id=wf.id, trigger_id=wh_trig.id, awaitable=False
    )
    outbox.add_all(
        [
            wh,
            TriggerBinding(
                workspace_id=ws,
                trigger_id=wh_trig.id,
                target_type="ext_sink",
                target_trigger_id=dst.id,
            ),
        ]
    )
    await outbox.commit()
    trigger_updater_role = Role(
        type="user",
        workspace_id=ws,
        organization_id=svc_workspace.organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=frozenset({"trigger:update", "workflow:update"}),
    )
    with pytest.raises(ScopeDeniedError):
        await webhook_service.authorize_webhook_reach(outbox, trigger_updater_role, wh)
    updater_trig_svc = TriggersService(session=outbox, role=trigger_updater_role)
    with pytest.raises(ScopeDeniedError):
        await updater_trig_svc._check_can_run_bound(
            [wh_trig.id], builtin_targets_only=False
        )


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_prepare_batch_and_match_are_workspace_rls_scoped_and_isolated(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extension DB callbacks run per workspace with RLS bypass off inside a
    savepoint, and a failure in one workspace never aborts another workspace's
    workflow or extension deliveries in the same batch."""
    ws_a = svc_workspace.id
    ws_b_row = Workspace(
        name=f"ws-b-{uuid.uuid4().hex[:6]}",
        organization_id=svc_workspace.organization_id,
    )
    outbox.add(ws_b_row)
    await outbox.flush()
    ws_b = ws_b_row.id

    observed_match_rls: list[tuple[str | None, str | None, int]] = []
    observed_prepare_rls: list[tuple[str | None, str | None, frozenset[uuid.UUID]]] = []
    fail_ws_b_prepare: Exception | None = ValueError("bad saved config")
    fail_ws_b_match: Exception | None = None

    class ScopedHandler(FakeOutboxHandler):
        async def match_outbox_rows(
            self, session: AsyncSession, row_ids: Sequence[int]
        ) -> dict[int, list[Target]]:
            bypass, cur_ws = (
                await session.execute(
                    text(
                        "SELECT current_setting('app.rls_bypass', true),"
                        " current_setting('app.current_workspace_id', true)"
                    )
                )
            ).one()
            observed_match_rls.append((bypass, cur_ws, len(row_ids)))
            if cur_ws == str(ws_b) and fail_ws_b_match is not None:
                raise fail_ws_b_match
            return await super().match_outbox_rows(session, row_ids)

    class ScopedDispatcher(FakeTargetDispatcher):
        async def prepare_batch(
            self, session: AsyncSession, targets: Sequence[ExtensionTarget]
        ) -> object:
            bypass, cur_ws = (
                await session.execute(
                    text(
                        "SELECT current_setting('app.rls_bypass', true),"
                        " current_setting('app.current_workspace_id', true)"
                    )
                )
            ).one()
            target_workspaces = frozenset(t.workspace_id for t in targets)
            observed_prepare_rls.append((bypass, cur_ws, target_workspaces))
            if cur_ws == str(ws_b) and fail_ws_b_prepare is not None:
                raise fail_ws_b_prepare
            return await super().prepare_batch(session, targets)

    handler = ScopedHandler("ext_custom")
    dispatcher = ScopedDispatcher("ext_sink")
    _install(
        monkeypatch,
        _entry(
            "sample_ext",
            lambda: FakeTriggerExtension(handlers=[handler], dispatchers=[dispatcher]),
        ),
    )

    wf_a = await _add_published_workflow(outbox, ws_a)
    src_a = Trigger(workspace_id=ws_a, kind="ext_custom", name="Src A", status="online")
    dst_a = Trigger(workspace_id=ws_a, kind="ext_custom", name="Dst A", status="online")
    src_b = Trigger(workspace_id=ws_b, kind="ext_custom", name="Src B", status="online")
    dst_b = Trigger(workspace_id=ws_b, kind="ext_custom", name="Dst B", status="online")
    outbox.add_all([src_a, dst_a, src_b, dst_b])
    await outbox.flush()
    outbox.add_all(
        [
            TriggerBinding(
                workspace_id=ws_a,
                trigger_id=src_a.id,
                target_type="workflow",
                workflow_id=wf_a.id,
            ),
            TriggerBinding(
                workspace_id=ws_a,
                trigger_id=src_a.id,
                target_type="ext_sink",
                target_trigger_id=dst_a.id,
            ),
            TriggerBinding(
                workspace_id=ws_b,
                trigger_id=src_b.id,
                target_type="ext_sink",
                target_trigger_id=dst_b.id,
            ),
        ]
    )
    row_a = EventOutbox(
        workspace_id=ws_a,
        kind="ext_custom",
        trigger_id=src_a.id,
        occurrence_key=secrets.token_hex(16),
        payload={"ws": "a"},
    )
    row_b = EventOutbox(
        workspace_id=ws_b,
        kind="ext_custom",
        trigger_id=src_b.id,
        occurrence_key=secrets.token_hex(16),
        payload={"ws": "b"},
    )
    outbox.add_all([row_a, row_b])
    await outbox.commit()

    # Pass 1: ws_b prepare_batch raises permanent ValueError -> ws_a delivers both
    # its workflow and extension target; ws_b drops cleanly without aborting batch.
    res = await TriggerOutboxDispatcher().dispatch_batch()
    assert (res.claimed, res.delivered, res.retrying) == (2, 2, 0)
    assert len(patched_starts.workflow.await_args_list) == 1
    assert [c.row.workspace_id for c in dispatcher.dispatch_calls] == [ws_a]
    assert {("off", str(ws_a), 1), ("off", str(ws_b), 1)} == set(observed_match_rls)
    assert {
        ("off", str(ws_a), frozenset({ws_a})),
        ("off", str(ws_b), frozenset({ws_b})),
    } == set(observed_prepare_rls)

    # Pass 2: ws_b prepare_batch raises transient RuntimeError -> ws_a still
    # delivers while only ws_b retries.
    fail_ws_b_prepare = RuntimeError("transient sink outage")
    row_a2 = EventOutbox(
        workspace_id=ws_a,
        kind="ext_custom",
        trigger_id=src_a.id,
        occurrence_key=secrets.token_hex(16),
        payload={"ws": "a2"},
    )
    row_b2 = EventOutbox(
        workspace_id=ws_b,
        kind="ext_custom",
        trigger_id=src_b.id,
        occurrence_key=secrets.token_hex(16),
        payload={"ws": "b2"},
    )
    outbox.add_all([row_a2, row_b2])
    await outbox.commit()

    res2 = await TriggerOutboxDispatcher().dispatch_batch()
    assert (res2.claimed, res2.delivered, res2.retrying) == (2, 1, 1)
    assert (
        await outbox.scalar(select(EventOutbox).where(EventOutbox.id == row_a2.id))
        is None
    )
    saved_b2 = await outbox.scalar(
        select(EventOutbox)
        .where(EventOutbox.id == row_b2.id)
        .execution_options(populate_existing=True)
    )
    assert saved_b2 is not None
    assert saved_b2.last_error is not None
    assert "RuntimeError: transient sink outage" in saved_b2.last_error

    # Pass 3: ws_b match_outbox_rows raises transient error -> ws_a delivers,
    # only ws_b retries (not dropped or aborted).
    await outbox.execute(delete(EventOutbox).where(EventOutbox.id == row_b2.id))
    fail_ws_b_prepare = None
    fail_ws_b_match = RuntimeError("match outage")
    row_a3 = EventOutbox(
        workspace_id=ws_a,
        kind="ext_custom",
        trigger_id=src_a.id,
        occurrence_key=secrets.token_hex(16),
        payload={"ws": "a3"},
    )
    row_b3 = EventOutbox(
        workspace_id=ws_b,
        kind="ext_custom",
        trigger_id=src_b.id,
        occurrence_key=secrets.token_hex(16),
        payload={"ws": "b3"},
    )
    outbox.add_all([row_a3, row_b3])
    await outbox.commit()

    res3 = await TriggerOutboxDispatcher().dispatch_batch()
    assert (res3.claimed, res3.delivered, res3.retrying) == (2, 1, 1)
    assert (
        await outbox.scalar(select(EventOutbox).where(EventOutbox.id == row_a3.id))
        is None
    )
    saved_b3 = await outbox.scalar(
        select(EventOutbox)
        .where(EventOutbox.id == row_b3.id)
        .execution_options(populate_existing=True)
    )
    assert saved_b3 is not None
    assert saved_b3.last_error is not None
    assert "RuntimeError: match outage" in saved_b3.last_error


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_broken_extension_does_not_disrupt_good_extension_or_builtin_dispatch(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With one good and one broken extension installed, the good extension and
    built-in dispatch + webhook delivery continue working and the broken entry
    point is logged only once."""
    good_handler = FakeOutboxHandler("ext_custom")
    good_dispatcher = FakeTargetDispatcher("ext_sink")
    broken_entry = SimpleNamespace(
        name="broken_ext",
        load=Mock(side_effect=RuntimeError("boom at import")),
    )
    _install(
        monkeypatch,
        broken_entry,
        _entry(
            "good_ext",
            lambda: FakeTriggerExtension(
                handlers=[good_handler], dispatchers=[good_dispatcher]
            ),
        ),
    )

    ws = svc_workspace.id
    wf = await _add_published_workflow(outbox, ws)
    tbl = Table(workspace_id=ws, name=f"alerts_{uuid.uuid4().hex[:8]}")
    tbl_trigger = Trigger(workspace_id=ws, kind="table", name="Tbl", status="online")
    ext_trigger = Trigger(
        workspace_id=ws, kind="ext_custom", name="Ext src", status="online"
    )
    sink_trigger = Trigger(
        workspace_id=ws, kind="ext_custom", name="Ext sink", status="online"
    )
    wh_trigger = Trigger(
        workspace_id=ws,
        kind=TriggerKind.WEBHOOK.value,
        name="WH",
        status=TriggerStatus.ONLINE.value,
    )
    outbox.add_all([tbl, tbl_trigger, ext_trigger, sink_trigger, wh_trigger])
    await outbox.flush()
    outbox.add_all(
        [
            Webhook(
                workspace_id=ws,
                workflow_id=wf.id,
                trigger_id=wh_trigger.id,
                awaitable=False,
            ),
            TableTrigger(
                trigger_id=tbl_trigger.id,
                workspace_id=ws,
                table_id=tbl.id,
                operations=["insert"],
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=tbl_trigger.id,
                target_type=TriggerTargetType.WORKFLOW.value,
                workflow_id=wf.id,
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=ext_trigger.id,
                target_type="ext_sink",
                target_trigger_id=sink_trigger.id,
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=wh_trigger.id,
                target_type=TriggerTargetType.WORKFLOW.value,
                workflow_id=wf.id,
            ),
            EventOutbox(
                workspace_id=ws,
                kind="table",
                trigger_id=tbl_trigger.id,
                occurrence_key=secrets.token_hex(16),
                payload={"operation": "insert", "row": {"id": "1"}, "previous": None},
            ),
            EventOutbox(
                workspace_id=ws,
                kind="ext_custom",
                trigger_id=ext_trigger.id,
                occurrence_key=secrets.token_hex(16),
                payload={"alert": "ok"},
            ),
        ]
    )
    await outbox.commit()

    with patch.object(extensions, "logger") as ext_log:
        dispatch_res = await TriggerOutboxDispatcher().dispatch_batch()
        wh_res = await start_webhook_targets(
            workspace_id=ws,
            organization_id=svc_workspace.organization_id,
            trigger_id=wh_trigger.id,
            events=[WebhookEvent(body={"ping": 1})],
        )

    assert (dispatch_res.claimed, dispatch_res.delivered, dispatch_res.retrying) == (
        2,
        2,
        0,
    )
    assert len(good_dispatcher.dispatch_calls) == 1
    assert len(wh_res["runs"]) == 1
    assert len(patched_starts.workflow.await_args_list) == 2
    # Broken extension was logged once (cached across dispatcher + webhook calls).
    assert ext_log.warning.call_count == 1
    assert ext_log.warning.call_args.kwargs["extension"] == "broken_ext"
    assert ext_log.warning.call_args.kwargs["error_type"] == "RuntimeError"


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_uninstalled_extension_rows_and_targets_log_warning_and_metric(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipping an extension-kind row without a handler, or an extension target
    without a dispatcher in dispatch or webhook hand-off, logs a warning,
    increments ``triggers.dispatch.extension_skips``, and still deletes rows."""
    _install(monkeypatch)
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("tracecat.triggers").create_counter(
        "triggers.dispatch.extension_skips"
    )
    monkeypatch.setattr(trigger_start, "_EXTENSION_SKIPS", counter)

    try:
        ws = svc_workspace.id
        wf = await _add_published_workflow(outbox, ws)
        tbl = Table(workspace_id=ws, name=f"alerts_{uuid.uuid4().hex[:8]}")
        tbl_trigger = Trigger(
            workspace_id=ws, kind="table", name="Table src", status="online"
        )
        ext_trigger = Trigger(
            workspace_id=ws, kind="ext_missing", name="Missing ext", status="online"
        )
        wh_trigger = Trigger(
            workspace_id=ws,
            kind=TriggerKind.WEBHOOK.value,
            name="Webhook src",
            status=TriggerStatus.ONLINE.value,
        )
        outbox.add_all([tbl, tbl_trigger, ext_trigger, wh_trigger])
        await outbox.flush()

        tbl_ext_binding = TriggerBinding(
            workspace_id=ws,
            trigger_id=tbl_trigger.id,
            target_type="ext_missing_sink",
            target_trigger_id=ext_trigger.id,
        )
        wh_ext_binding = TriggerBinding(
            workspace_id=ws,
            trigger_id=wh_trigger.id,
            target_type="ext_missing_sink",
            target_trigger_id=ext_trigger.id,
        )
        outbox.add_all(
            [
                Webhook(
                    workspace_id=ws,
                    workflow_id=wf.id,
                    trigger_id=wh_trigger.id,
                    awaitable=False,
                ),
                TableTrigger(
                    trigger_id=tbl_trigger.id,
                    workspace_id=ws,
                    table_id=tbl.id,
                    operations=["insert"],
                ),
                TriggerBinding(
                    workspace_id=ws,
                    trigger_id=tbl_trigger.id,
                    target_type=TriggerTargetType.WORKFLOW.value,
                    workflow_id=wf.id,
                ),
                tbl_ext_binding,
                TriggerBinding(
                    workspace_id=ws,
                    trigger_id=wh_trigger.id,
                    target_type=TriggerTargetType.WORKFLOW.value,
                    workflow_id=wf.id,
                ),
                wh_ext_binding,
            ]
        )
        ext_kind_row = EventOutbox(
            workspace_id=ws,
            kind="ext_missing",
            trigger_id=ext_trigger.id,
            occurrence_key=secrets.token_hex(16),
            payload={"x": 1},
        )
        tbl_row = EventOutbox(
            workspace_id=ws,
            kind="table",
            trigger_id=tbl_trigger.id,
            occurrence_key=secrets.token_hex(16),
            payload={"operation": "insert", "row": {"id": "1"}, "previous": None},
        )
        tbl_row_2 = EventOutbox(
            workspace_id=ws,
            kind="table",
            trigger_id=tbl_trigger.id,
            occurrence_key=secrets.token_hex(16),
            payload={"operation": "insert", "row": {"id": "2"}, "previous": None},
        )
        outbox.add_all([ext_kind_row, tbl_row, tbl_row_2])
        await outbox.commit()

        with (
            patch.object(dispatch, "logger") as dispatch_log,
            patch.object(webhook_targets, "logger") as webhook_log,
        ):
            dispatch_res = await TriggerOutboxDispatcher().dispatch_batch()
            wh_res = await start_webhook_targets(
                workspace_id=ws,
                organization_id=svc_workspace.organization_id,
                trigger_id=wh_trigger.id,
                events=[WebhookEvent(body={"a": 1}), WebhookEvent(body={"a": 2})],
            )

        # All outbox rows and both webhook rows are deleted (not retried forever).
        assert (
            dispatch_res.claimed,
            dispatch_res.delivered,
            dispatch_res.retrying,
        ) == (
            3,
            3,
            0,
        )
        assert len(wh_res["runs"]) == 2
        assert len(patched_starts.workflow.await_args_list) == 4
        assert list((await outbox.scalars(select(EventOutbox))).all()) == []

        # Dispatch logged the uninstalled kind and aggregated the 2 table rows
        # hitting the same uninstalled target into 1 warning with row_count=2.
        dispatch_warnings = [
            call.kwargs for call in dispatch_log.warning.call_args_list
        ]
        assert len(dispatch_warnings) == 2
        assert any(
            w.get("trigger_id") == str(ext_trigger.id)
            and w.get("kind") == "ext_missing"
            and w.get("reason") == "no_installed_handler"
            for w in dispatch_warnings
        )
        assert any(
            w.get("trigger_id") == str(tbl_trigger.id)
            and w.get("binding_id") == str(tbl_ext_binding.id)
            and w.get("target_type") == "ext_missing_sink"
            and w.get("row_count") == 2
            and w.get("reason") == "no_installed_dispatcher"
            for w in dispatch_warnings
        )

        # Webhook hand_off=False path logged the uninstalled target once for the batch.
        assert webhook_log.warning.call_count == 1
        wh_warn = webhook_log.warning.call_args.kwargs
        assert wh_warn["trigger_id"] == str(wh_trigger.id)
        assert wh_warn["binding_id"] == str(wh_ext_binding.id)
        assert wh_warn["target_type"] == "ext_missing_sink"
        assert wh_warn["event_count"] == 2
        assert wh_warn["reason"] == "no_installed_dispatcher"

        assert _read_skip_counts(reader) == {
            ("no_installed_handler", "dispatch"): 1,
            ("no_installed_dispatcher", "dispatch"): 2,
            ("no_installed_dispatcher", "webhook"): 2,
        }
    finally:
        provider.shutdown()


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_cross_workspace_extension_target_logs_warning_and_skips(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    patched_starts: _Starts,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An extension handler returning a target for another workspace is skipped
    with a warning log and metric increment."""
    del patched_starts
    ws = svc_workspace.id
    other_ws = uuid.uuid4()
    src = Trigger(workspace_id=ws, kind="ext_custom", name="Src", status="online")
    outbox.add(src)
    await outbox.flush()
    bad_binding_id = uuid.uuid4()

    class CrossWorkspaceHandler(FakeOutboxHandler):
        async def match_outbox_rows(
            self, session: AsyncSession, row_ids: Sequence[int]
        ) -> dict[int, list[Target]]:
            del session
            return {
                row_id: [
                    ExtensionTarget(
                        binding_id=bad_binding_id,
                        workspace_id=other_ws,
                        target_type="ext_sink",
                        target_trigger_id=uuid.uuid4(),
                        trigger_name="Cross",
                        trigger_id=src.id,
                    )
                ]
                for row_id in row_ids
            }

    dispatcher = FakeTargetDispatcher("ext_sink")
    _install(
        monkeypatch,
        _entry(
            "sample_ext",
            lambda: FakeTriggerExtension(
                handlers=[CrossWorkspaceHandler("ext_custom")],
                dispatchers=[dispatcher],
            ),
        ),
    )

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    counter = provider.get_meter("tracecat.triggers").create_counter(
        "triggers.dispatch.extension_skips"
    )
    monkeypatch.setattr(trigger_start, "_EXTENSION_SKIPS", counter)

    try:
        row = EventOutbox(
            workspace_id=ws,
            kind="ext_custom",
            trigger_id=src.id,
            occurrence_key=secrets.token_hex(16),
            payload={},
        )
        outbox.add(row)
        await outbox.commit()

        with patch.object(dispatch, "logger") as dispatch_log:
            res = await TriggerOutboxDispatcher().dispatch_batch()

        assert (res.claimed, res.delivered, res.retrying) == (1, 1, 0)
        assert dispatcher.dispatch_calls == []
        assert dispatch_log.warning.call_count == 1
        warn = dispatch_log.warning.call_args.kwargs
        assert warn["trigger_id"] == str(src.id)
        assert warn["binding_id"] == str(bad_binding_id)
        assert warn["target_type"] == "ext_sink"
        assert warn["reason"] == "workspace_mismatch"
        assert _read_skip_counts(reader) == {("workspace_mismatch", "dispatch"): 1}
    finally:
        provider.shutdown()


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_update_trigger_checks_chained_extension_target_execute_scopes(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning on or editing a trigger that feeds an extension target checks
    one level of that target trigger's online bindings, ignoring the target
    trigger's own status and skipping when ``builtin_targets_only`` is set."""
    dispatcher = FakeTargetDispatcher("ext_sink", execute_scope="workflow:execute")
    _install(
        monkeypatch,
        _entry("sample_ext", lambda: FakeTriggerExtension(dispatchers=[dispatcher])),
    )
    monkeypatch.setattr(
        TriggersService, "has_entitlement", AsyncMock(return_value=True)
    )

    ws = svc_workspace.id
    tbl = Table(workspace_id=ws, name=f"rows_{uuid.uuid4().hex[:8]}")
    preset = AgentPreset(
        workspace_id=ws,
        name="Chained Agent",
        slug=f"chained-agent-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    src = Trigger(
        workspace_id=ws,
        kind=TriggerKind.TABLE.value,
        name="Table source",
        status=TriggerStatus.OFFLINE.value,
    )
    # Target trigger is offline on purpose: its own status is ignored.
    chained = Trigger(
        workspace_id=ws,
        kind="ext_custom",
        name="Chained sink",
        status=TriggerStatus.OFFLINE.value,
    )
    outbox.add_all([tbl, preset, src, chained])
    await outbox.flush()
    link_binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=src.id,
        target_type="ext_sink",
        target_trigger_id=chained.id,
        status=TriggerStatus.ONLINE.value,
    )
    agent_binding = TriggerBinding(
        workspace_id=ws,
        trigger_id=chained.id,
        target_type=TriggerTargetType.AGENT.value,
        agent_preset_id=preset.id,
        instruction="handle event",
        status=TriggerStatus.ONLINE.value,
    )
    outbox.add_all(
        [
            TableTrigger(
                trigger_id=src.id,
                workspace_id=ws,
                table_id=tbl.id,
                operations=[TableTriggerOperation.INSERT.value],
            ),
            link_binding,
            agent_binding,
        ]
    )
    await outbox.commit()

    def _service_with(scopes: frozenset[str]) -> TriggersService:
        role = Role(
            type="user",
            workspace_id=ws,
            organization_id=svc_workspace.organization_id,
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            scopes=scopes,
        )
        return TriggersService(session=outbox, role=role)

    without_agent_exec = _service_with(
        frozenset({"trigger:read", "trigger:update", "table:read", "workflow:execute"})
    )
    with_agent_exec = _service_with(
        frozenset(
            {
                "trigger:read",
                "trigger:update",
                "table:read",
                "workflow:execute",
                "agent:execute",
            }
        )
    )

    # Without agent:execute, turning the trigger online is refused even though
    # the caller holds the extension binding's own execute_scope and the
    # chained trigger itself is offline.
    with pytest.raises(ScopeDeniedError) as exc_info:
        await without_agent_exec.update_trigger(
            src.id, TriggerUpdate(status=TriggerStatus.ONLINE)
        )
    assert exc_info.value.missing_scopes == ["agent:execute"]

    # builtin_targets_only skips extension bindings and their chained targets.
    await without_agent_exec._check_can_run_bound([src.id], builtin_targets_only=True)

    # Renaming does not make the trigger live, so it stays allowed.
    await without_agent_exec.update_trigger(src.id, TriggerUpdate(name="Renamed"))

    # With agent:execute, turning the trigger online succeeds.
    updated = await with_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )
    assert updated.status == TriggerStatus.ONLINE.value

    # Changing config while online also requires the chained target's scope.
    new_config = TableTriggerConfig(
        kind=TriggerKind.TABLE,
        table_id=tbl.id,
        operations=[TableTriggerOperation.INSERT, TableTriggerOperation.UPDATE],
    )
    with pytest.raises(ScopeDeniedError) as exc_info:
        await without_agent_exec.update_trigger(
            src.id, TriggerUpdate(config=new_config)
        )
    assert exc_info.value.missing_scopes == ["agent:execute"]
    await with_agent_exec.update_trigger(src.id, TriggerUpdate(config=new_config))

    # Turning off stays open without agent:execute.
    await without_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.OFFLINE)
    )

    # Offline chained binding is not required.
    agent_binding.status = TriggerStatus.OFFLINE.value
    await outbox.commit()
    await without_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )
    await without_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.OFFLINE)
    )

    # Offline direct link binding does not pull in chained bindings either.
    agent_binding.status = TriggerStatus.ONLINE.value
    link_binding.status = TriggerStatus.OFFLINE.value
    await outbox.commit()
    await without_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )
    await without_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.OFFLINE)
    )

    # Chaining stops after one level: src -> mid -> leaf -> agent does not
    # require agent:execute on src.
    mid = Trigger(
        workspace_id=ws,
        kind="ext_custom",
        name="Mid sink",
        status=TriggerStatus.ONLINE.value,
    )
    leaf = Trigger(
        workspace_id=ws,
        kind="ext_custom",
        name="Leaf sink",
        status=TriggerStatus.ONLINE.value,
    )
    outbox.add_all([mid, leaf])
    await outbox.flush()
    outbox.add_all(
        [
            TriggerBinding(
                workspace_id=ws,
                trigger_id=src.id,
                target_type="ext_sink",
                target_trigger_id=mid.id,
                status=TriggerStatus.ONLINE.value,
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=mid.id,
                target_type="ext_sink",
                target_trigger_id=leaf.id,
                status=TriggerStatus.ONLINE.value,
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=leaf.id,
                target_type=TriggerTargetType.AGENT.value,
                agent_preset_id=preset.id,
                instruction="two hops away",
                status=TriggerStatus.ONLINE.value,
            ),
        ]
    )
    await outbox.commit()
    await without_agent_exec.update_trigger(
        src.id, TriggerUpdate(status=TriggerStatus.ONLINE)
    )


@pytest.mark.usefixtures("db")
@pytest.mark.anyio
async def test_update_event_source_checks_chained_extension_target_execute_scopes(
    outbox: AsyncSession,
    svc_workspace: Workspace,
    svc_role: Role,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning on or modifying an event source checks chained execute scopes
    reached through online triggers reading from that source."""
    dispatcher = FakeTargetDispatcher("ext_sink", execute_scope="workflow:execute")
    _install(
        monkeypatch,
        _entry("sample_ext", lambda: FakeTriggerExtension(dispatchers=[dispatcher])),
    )
    monkeypatch.setattr(
        TriggersService, "has_entitlement", AsyncMock(return_value=True)
    )

    ws = svc_workspace.id
    admin_svc = TriggersService(session=outbox, role=svc_role)
    topic_a = f"arn:aws:sns:us-east-1:123456789012:src-{uuid.uuid4().hex[:8]}"
    topic_b = f"arn:aws:sns:us-east-1:123456789012:src-{uuid.uuid4().hex[:8]}"
    source = await admin_svc.create_event_source(
        EventSourceCreate(
            name="Uploads",
            config=AwsSnsSourceConfig(kind=EventSourceKind.AWS_SNS, topic_arn=topic_a),
            status=TriggerStatus.OFFLINE,
        )
    )
    trigger = await admin_svc.create_trigger(
        TriggerCreate(
            name="On upload",
            status=TriggerStatus.ONLINE,
            config=ObjectStorageTriggerConfig(
                kind=TriggerKind.OBJECT_STORAGE, source_id=source.id
            ),
        )
    )
    preset = AgentPreset(
        workspace_id=ws,
        name="Source Chained Agent",
        slug=f"src-chained-agent-{uuid.uuid4().hex[:8]}",
        model_name="m",
        model_provider="p",
    )
    # Target trigger is offline on purpose: its own status is ignored.
    chained = Trigger(
        workspace_id=ws,
        kind="ext_custom",
        name="Chained sink",
        status=TriggerStatus.OFFLINE.value,
    )
    outbox.add_all([preset, chained])
    await outbox.flush()
    outbox.add_all(
        [
            TriggerBinding(
                workspace_id=ws,
                trigger_id=trigger.id,
                target_type="ext_sink",
                target_trigger_id=chained.id,
                status=TriggerStatus.ONLINE.value,
            ),
            TriggerBinding(
                workspace_id=ws,
                trigger_id=chained.id,
                target_type=TriggerTargetType.AGENT.value,
                agent_preset_id=preset.id,
                instruction="triage upload",
                status=TriggerStatus.ONLINE.value,
            ),
        ]
    )
    await outbox.commit()

    def _service_with(scopes: frozenset[str]) -> TriggersService:
        role = Role(
            type="user",
            workspace_id=ws,
            organization_id=svc_workspace.organization_id,
            user_id=uuid.uuid4(),
            service_id="tracecat-api",
            scopes=scopes,
        )
        return TriggersService(session=outbox, role=role)

    without_agent_exec = _service_with(
        frozenset({"trigger:read", "trigger:update", "workflow:execute"})
    )
    with_agent_exec = _service_with(
        frozenset(
            {"trigger:read", "trigger:update", "workflow:execute", "agent:execute"}
        )
    )

    with pytest.raises(ScopeDeniedError) as exc_info:
        await without_agent_exec.update_event_source(
            source.id, EventSourceUpdate(status=TriggerStatus.ONLINE)
        )
    assert exc_info.value.missing_scopes == ["agent:execute"]

    online_source = await with_agent_exec.update_event_source(
        source.id, EventSourceUpdate(status=TriggerStatus.ONLINE)
    )
    assert online_source.status == TriggerStatus.ONLINE.value

    moved_config = AwsSnsSourceConfig(kind=EventSourceKind.AWS_SNS, topic_arn=topic_b)
    with pytest.raises(ScopeDeniedError) as exc_info:
        await without_agent_exec.update_event_source(
            source.id, EventSourceUpdate(config=moved_config)
        )
    assert exc_info.value.missing_scopes == ["agent:execute"]

    moved_source = await with_agent_exec.update_event_source(
        source.id, EventSourceUpdate(config=moved_config)
    )
    assert moved_source.config["topic_arn"] == topic_b

    offline_source = await without_agent_exec.update_event_source(
        source.id, EventSourceUpdate(status=TriggerStatus.OFFLINE)
    )
    assert offline_source.status == TriggerStatus.OFFLINE.value
