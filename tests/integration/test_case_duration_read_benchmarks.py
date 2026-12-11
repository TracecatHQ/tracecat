"""Opt-in benchmark for computing case durations when they are read.

Durations are computed from case history on every read. This measures what a
case list page and a case panel pay for that, in two workspaces:

- ``test_case_duration_read_latency``: definitions on status, priority and
  severity values, stored as event anchors, which read ``case_event`` rows.
- ``test_case_duration_change_anchor_read_latency``: a mix of definitions,
  read as event anchors, then again after the move to change anchors, which
  read ``case_event_change`` rows. Every event has the change lines the
  change line backfill writes for it.

Run with:

    TRACECAT_RUN_CASE_DURATION_BENCHMARKS=1 \
    uv run pytest tests/integration/test_case_duration_read_benchmarks.py -s

Tune the synthetic load with:

    TRACECAT_CASE_DURATION_READ_BENCHMARK_CASES  (at most the cursor page limit, 200)
    TRACECAT_CASE_DURATION_READ_BENCHMARK_DEFINITIONS
    TRACECAT_CASE_DURATION_READ_BENCHMARK_HISTORY_EVENTS
    TRACECAT_CASE_DURATION_READ_BENCHMARK_LOADS
    TRACECAT_CASE_DURATION_READ_BENCHMARK_OUTPUT  (a JSON file; each test
        writes its summary under its own key)
"""

from __future__ import annotations

import math
import os
import statistics
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import orjson
import pytest
from sqlalchemy import delete, exists, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tests.support.sql_capture import capture_statements
from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.change_line_backfill.backfill import CaseEventChangeBackfill
from tracecat.cases.durations.conversion import MOVE_DONE_SETTING_KEY
from tracecat.cases.durations.move_activities import move_definitions
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationChangeAnchor,
    CaseDurationDefinitionCreate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.cases.durations.storage import read_definition
from tracecat.cases.enums import CaseEventType, CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.event_schemas import (
    AssigneeChangedEvent,
    CaseEventVariant,
    ClosedEvent,
    CommentCreatedEvent,
    PriorityChangedEvent,
    ReopenedEvent,
    SeverityChangedEvent,
    StatusChangedEvent,
    TagAddedEvent,
    TagRemovedEvent,
)
from tracecat.cases.schemas import CaseCreate, CaseReadMinimal
from tracecat.cases.service import CasesService
from tracecat.db.models import (
    CaseDurationDefinition,
    CaseEvent,
    CaseEventChange,
    Organization,
    PlatformSetting,
    Workspace,
)
from tracecat.pagination import CursorPaginatedResponse, CursorPaginationParams

RUN_BENCHMARKS = os.environ.get("TRACECAT_RUN_CASE_DURATION_BENCHMARKS") == "1"
BENCHMARK_OUTPUT_PATH = os.environ.get("TRACECAT_CASE_DURATION_READ_BENCHMARK_OUTPUT")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.usefixtures("db"),
    pytest.mark.skipif(
        not RUN_BENCHMARKS,
        reason="Set TRACECAT_RUN_CASE_DURATION_BENCHMARKS=1 to run benchmarks",
    ),
]

type LatencyStats = dict[str, float | int | None]
"""One read's samples, p50, p95 and max in ms, and statements per read."""

type DurationMatch = tuple[
    uuid.UUID | None, uuid.UUID | None, datetime | None, datetime | None
]
"""A duration's start and end events and times."""


@dataclass(frozen=True, slots=True)
class ReadBenchmarkConfig:
    """Size of the synthetic workspace the reads run against.

    ``case_count`` is also the list page size, so it can't exceed the cursor
    pagination limit (``TRACECAT__LIMIT_CURSOR_MAX``, 200 by default).
    """

    case_count: int = int(
        os.environ.get("TRACECAT_CASE_DURATION_READ_BENCHMARK_CASES") or 50
    )
    definition_count: int = int(
        os.environ.get("TRACECAT_CASE_DURATION_READ_BENCHMARK_DEFINITIONS") or 40
    )
    history_events_per_case: int = int(
        os.environ.get("TRACECAT_CASE_DURATION_READ_BENCHMARK_HISTORY_EVENTS") or 300
    )
    loads: int = int(
        os.environ.get("TRACECAT_CASE_DURATION_READ_BENCHMARK_LOADS") or 20
    )

    def __post_init__(self) -> None:
        if self.case_count > config.TRACECAT__LIMIT_CURSOR_MAX:
            raise ValueError(
                "TRACECAT_CASE_DURATION_READ_BENCHMARK_CASES is the list page "
                f"size and can be at most {config.TRACECAT__LIMIT_CURSOR_MAX}, "
                f"got {self.case_count}"
            )

    def summary(self) -> dict[str, int]:
        return {
            "cases_per_page": self.case_count,
            "definitions": self.definition_count,
            "history_events_per_case": self.history_events_per_case,
            "loads": self.loads,
        }


def _latency_stats(values: list[float]) -> LatencyStats:
    if not values:
        return {"samples": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    ordered = sorted(values)
    p95 = ordered[max(0, math.ceil(len(ordered) * 0.95) - 1)]
    return {
        "samples": len(values),
        "p50_ms": round(statistics.median(values) * 1000, 1),
        "p95_ms": round(p95 * 1000, 1),
        "max_ms": round(max(values) * 1000, 1),
    }


# The value-change event types the benchmark anchors on, with their values.
_VALUE_CHANGES: list[tuple[CaseEventType, list[str]]] = [
    (CaseEventType.STATUS_CHANGED, [s.value for s in CaseStatus]),
    (CaseEventType.PRIORITY_CHANGED, [p.value for p in CasePriority]),
    (CaseEventType.SEVERITY_CHANGED, [s.value for s in CaseSeverity]),
]


def _value_ends(
    value_changes: list[tuple[CaseEventType, list[str]]],
) -> list[CaseDurationEventAnchor]:
    """An end anchor on each value of each event type, first and last seen."""
    return [
        CaseDurationEventAnchor(
            event_type=event_type,
            filters=CaseDurationEventFilters(new_values=[value]),
            selection=selection,
        )
        for event_type, values in value_changes
        for value in values
        for selection in CaseDurationAnchorSelection
    ]


def _distinct_anchors(
    count: int,
) -> Iterator[tuple[CaseDurationEventAnchor, CaseDurationEventAnchor]]:
    """Yield ``count`` start and end anchor pairs with distinct end anchors.

    Definitions with the same anchors share a probe, so distinct end anchors
    make each definition cost what a varied workspace would. There are 42
    distinct ends (21 status, priority and severity values, first and last).

    Raises:
        ValueError: ``count`` is more than the distinct ends available.
    """
    starts = [
        CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        CaseDurationEventAnchor(
            event_type=CaseEventType.STATUS_CHANGED,
            filters=CaseDurationEventFilters(new_values=[CaseStatus.IN_PROGRESS]),
        ),
    ]
    ends = _value_ends(_VALUE_CHANGES)
    if count > len(ends):
        raise ValueError(f"At most {len(ends)} distinct definitions, got {count}")
    for index, end in enumerate(ends[:count]):
        yield starts[index % len(starts)], end


_BENCHMARK_TAG_REF = "benchmark-tag"


def _mixed_anchors(
    count: int,
) -> Iterator[tuple[CaseDurationEventAnchor, CaseDurationEventAnchor]]:
    """Yield ``count`` distinct start and end anchor pairs, as a workspace
    after the move to change anchors would have them.

    Most anchors are on status, priority, severity and assignee changes,
    which the move converts to change anchors. The rest stay event anchors:
    case created, comments and tags. Every fifth end and half the starts
    stay event anchors. There are 4 starts and 30 ends, so 60 distinct pairs.

    Raises:
        ValueError: ``count`` is more than the distinct pairs available.
    """
    selections = list(CaseDurationAnchorSelection)
    starts = [
        CaseDurationEventAnchor(event_type=CaseEventType.CASE_CREATED),
        CaseDurationEventAnchor(
            event_type=CaseEventType.STATUS_CHANGED,
            filters=CaseDurationEventFilters(new_values=[CaseStatus.IN_PROGRESS]),
        ),
        CaseDurationEventAnchor(event_type=CaseEventType.ASSIGNEE_CHANGED),
        CaseDurationEventAnchor(event_type=CaseEventType.COMMENT_CREATED),
    ]
    value_ends: list[tuple[CaseEventType, list[str]]] = [
        (
            CaseEventType.STATUS_CHANGED,
            [CaseStatus.IN_PROGRESS, CaseStatus.ON_HOLD, CaseStatus.RESOLVED],
        ),
        (
            CaseEventType.PRIORITY_CHANGED,
            [CasePriority.LOW, CasePriority.HIGH, CasePriority.CRITICAL],
        ),
        (
            CaseEventType.SEVERITY_CHANGED,
            [CaseSeverity.LOW, CaseSeverity.HIGH, CaseSeverity.CRITICAL],
        ),
    ]
    converted_ends = [
        *_value_ends(value_ends),
        *(
            CaseDurationEventAnchor(event_type=event_type, selection=selection)
            for event_type in (
                CaseEventType.CASE_CLOSED,
                CaseEventType.CASE_REOPENED,
                CaseEventType.ASSIGNEE_CHANGED,
            )
            for selection in selections
        ),
    ]
    event_ends = [
        *(
            CaseDurationEventAnchor(
                event_type=CaseEventType.COMMENT_CREATED, selection=selection
            )
            for selection in selections
        ),
        *(
            CaseDurationEventAnchor(
                event_type=event_type,
                filters=CaseDurationEventFilters(tag_refs=[_BENCHMARK_TAG_REF]),
                selection=selection,
            )
            for event_type in (CaseEventType.TAG_ADDED, CaseEventType.TAG_REMOVED)
            for selection in selections
        ),
    ]
    per_event_end = len(converted_ends) // len(event_ends)
    ends: list[CaseDurationEventAnchor] = []
    for index, event_end in enumerate(event_ends):
        ends.extend(converted_ends[index * per_event_end : (index + 1) * per_event_end])
        ends.append(event_end)
    distinct = math.lcm(len(starts), len(ends))
    if count > distinct:
        raise ValueError(f"At most {distinct} distinct definitions, got {count}")
    for index in range(count):
        yield starts[index % len(starts)], ends[index % len(ends)]


def _value_change_history(count: int) -> list[CaseEventVariant]:
    """``count`` status, priority and severity changes, in turn, each
    cycling through its field's values."""
    statuses = list(CaseStatus)
    priorities = list(CasePriority)
    severities = list(CaseSeverity)
    events: list[CaseEventVariant] = []
    for index in range(count):
        match index % 3:
            case 0:
                events.append(
                    StatusChangedEvent(
                        old=statuses[(index - 1) % len(statuses)],
                        new=statuses[index % len(statuses)],
                    )
                )
            case 1:
                events.append(
                    PriorityChangedEvent(
                        old=priorities[(index - 1) % len(priorities)],
                        new=priorities[index % len(priorities)],
                    )
                )
            case _:
                events.append(
                    SeverityChangedEvent(
                        old=severities[(index - 1) % len(severities)],
                        new=severities[index % len(severities)],
                    )
                )
    return events


def _next_value[T](values: list[T], current: T) -> T:
    return values[(values.index(current) + 1) % len(values)]


def _mixed_history(
    count: int, *, tag_id: uuid.UUID, assignees: list[uuid.UUID | None]
) -> list[CaseEventVariant]:
    """A case's history after it was created new, with medium priority and
    severity: ``count`` events in a repeating pattern of ten.

    Per ten events: three status changes, a close and a reopen (five status
    lines), one priority, severity and assignee change, a tag added or
    removed, and a comment. Reopens go back to ``new``, a status no
    definition ends on, so converted anchors pick the same events the event
    anchors picked, and the two reads can be compared.
    """
    statuses = [s for s in CaseStatus if s is not CaseStatus.CLOSED]
    priorities = list(CasePriority)
    severities = list(CaseSeverity)
    status = CaseStatus.NEW
    priority = CasePriority.MEDIUM
    severity = CaseSeverity.MEDIUM
    assignee: uuid.UUID | None = None
    tagged = False
    events: list[CaseEventVariant] = []
    for index in range(count):
        match index % 10:
            case 0 | 2 | 7:
                new_status = _next_value(statuses, status)
                events.append(StatusChangedEvent(old=status, new=new_status))
                status = new_status
            case 1:
                new_priority = _next_value(priorities, priority)
                events.append(PriorityChangedEvent(old=priority, new=new_priority))
                priority = new_priority
            case 3:
                new_severity = _next_value(severities, severity)
                events.append(SeverityChangedEvent(old=severity, new=new_severity))
                severity = new_severity
            case 4:
                new_assignee = _next_value(assignees, assignee)
                events.append(AssigneeChangedEvent(old=assignee, new=new_assignee))
                assignee = new_assignee
            case 5:
                comment_id = uuid.uuid4()
                events.append(
                    CommentCreatedEvent(
                        comment_id=comment_id,
                        thread_root_id=comment_id,
                        content="Benchmark comment",
                    )
                )
            case 6:
                tag_event = TagRemovedEvent if tagged else TagAddedEvent
                events.append(
                    tag_event(
                        tag_id=tag_id,
                        tag_ref=_BENCHMARK_TAG_REF,
                        tag_name="Benchmark tag",
                    )
                )
                tagged = not tagged
            case 8:
                events.append(ClosedEvent(old=status, new=CaseStatus.CLOSED))
                status = CaseStatus.CLOSED
            case _:
                events.append(ReopenedEvent(old=status, new=CaseStatus.NEW))
                status = CaseStatus.NEW
    return events


async def _create_workspace(engine: AsyncEngine) -> Role:
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(
            Organization(
                id=organization_id,
                name="Case Duration Read Benchmark Org",
                slug=f"case-duration-read-benchmark-{organization_id.hex[:8]}",
                is_active=True,
            )
        )
        session.add(
            Workspace(
                id=workspace_id,
                organization_id=organization_id,
                name="Case Duration Read Benchmark Workspace",
                last_case_number=0,
            )
        )
        await session.commit()

    return Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )


async def _create_cases_and_definitions(
    session: AsyncSession,
    role: Role,
    cfg: ReadBenchmarkConfig,
    anchors: Iterator[tuple[CaseDurationEventAnchor, CaseDurationEventAnchor]],
) -> list[uuid.UUID]:
    """Create the cases, new with medium priority and severity, and the
    definitions; return the case IDs."""
    cases_service = CasesService(session=session, role=role)
    case_ids = [
        (
            await cases_service.create_case(
                CaseCreate(
                    summary=f"Duration read benchmark case {index}",
                    description="Synthetic benchmark case",
                    status=CaseStatus.NEW,
                    priority=CasePriority.MEDIUM,
                    severity=CaseSeverity.MEDIUM,
                )
            )
        ).id
        for index in range(cfg.case_count)
    ]
    definitions = CaseDurationDefinitionService(session=session, role=role)
    for index, (start, end) in enumerate(anchors):
        await definitions.create_definition(
            CaseDurationDefinitionCreate(
                name=f"Read benchmark duration {index}",
                start_anchor=start,
                end_anchor=end,
            )
        )
    return case_ids


async def _seed(
    engine: AsyncEngine,
    cfg: ReadBenchmarkConfig,
    anchors: Iterator[tuple[CaseDurationEventAnchor, CaseDurationEventAnchor]],
    history: Callable[[], list[CaseEventVariant]],
) -> Role:
    """A workspace with definitions still stored as event anchors, and each
    case's ``history`` recorded after it was created, before change lines
    existed, as the change line backfill finds it."""
    role = await _create_workspace(engine)
    assert role.workspace_id is not None
    async with AsyncSession(engine, expire_on_commit=False) as session:
        case_ids = await _create_cases_and_definitions(session, role, cfg, anchors)
        created_at = await session.scalar(select(func.now()))
        assert created_at is not None
        for case_id in case_ids:
            for event_index, history_event in enumerate(history()):
                session.add(
                    CaseEvent(
                        workspace_id=role.workspace_id,
                        case_id=case_id,
                        type=history_event.type,
                        # As ``CaseEventsService`` stores an event's data.
                        data=history_event.model_dump(exclude={"type"}, mode="json"),
                        user_id=role.user_id,
                        created_at=created_at
                        + timedelta(seconds=1, milliseconds=10 * event_index),
                    )
                )
        await session.commit()
    return role


async def _backfill_change_lines(engine: AsyncEngine, role: Role) -> None:
    """Write the seeded events' change lines with the change line backfill.

    Comments get none: the backfill leaves old comments out by design.
    """
    async with AsyncSession(engine, expire_on_commit=False) as session:
        report = await CaseEventChangeBackfill(session).run()
        assert report.parse_failures == 0
        missing = await session.scalar(
            select(func.count())
            .select_from(CaseEvent)
            .where(
                CaseEvent.workspace_id == role.workspace_id,
                CaseEvent.type != CaseEventType.COMMENT_CREATED,
                ~exists().where(
                    CaseEventChange.case_id == CaseEvent.case_id,
                    CaseEventChange.event_id == CaseEvent.id,
                ),
            )
        )
        assert missing == 0


async def _move_to_change_anchors(engine: AsyncEngine, role: Role) -> dict[str, int]:
    """Run the move of stored definitions; return how many anchor sides
    the workspace now computes as change and as event anchors."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await move_definitions(session, skip_event_types=frozenset())
    async with AsyncSession(engine, expire_on_commit=False) as session:
        entities = await session.scalars(
            select(CaseDurationDefinition).where(
                CaseDurationDefinition.workspace_id == role.workspace_id
            )
        )
        computed = [read_definition(entity).computed for entity in entities]
    sides = [
        anchor
        for definition in computed
        for anchor in (definition.start_anchor, definition.end_anchor)
    ]
    change_sides = sum(isinstance(a, CaseDurationChangeAnchor) for a in sides)
    return {
        "change_anchor_sides": change_sides,
        "event_anchor_sides": len(sides) - change_sides,
    }


async def _analyze(engine: AsyncEngine) -> None:
    """Refresh planner statistics on the seeded history, as autovacuum keeps
    them in production.

    Without them the planner can read a change anchor's lines through
    ``ix_case_event_change_workspace_field_created``, every line of the field
    in the workspace, instead of the case's lines, about 20 times slower;
    autovacuum would fix that partway through the loads.
    """
    async with engine.connect() as conn:
        await conn.exec_driver_sql("ANALYZE case_event, case_event_change")
        await conn.commit()


async def _time_loads(
    engine: AsyncEngine,
    loads: int,
    load: Callable[[AsyncSession], Awaitable[object]],
) -> tuple[list[float], int]:
    """Run ``load`` in a fresh session ``loads`` times; return latencies and
    the statements one load runs."""
    latencies: list[float] = []
    statements_per_load = 0
    for index in range(loads):
        async with AsyncSession(engine, expire_on_commit=False) as session:
            with capture_statements(engine.sync_engine) as statements:
                started = time.perf_counter()
                await load(session)
                latencies.append(time.perf_counter() - started)
            if index == 0:
                statements_per_load = len(statements)
    return latencies, statements_per_load


@dataclass(frozen=True, slots=True)
class ReadMeasurement:
    """Latencies of the reads, and the list page they read."""

    stats: dict[str, LatencyStats]
    first_page: list[CaseReadMinimal]


async def _measure_reads(
    engine: AsyncEngine, role: Role, cfg: ReadBenchmarkConfig
) -> ReadMeasurement:
    """Time the list page with and without durations, and a case panel."""
    page = CursorPaginationParams(limit=cfg.case_count)

    def list_page(
        include_durations: bool,
    ) -> Callable[[AsyncSession], Awaitable[CursorPaginatedResponse[CaseReadMinimal]]]:
        return lambda session: CasesService(session=session, role=role).search_cases(
            page, include_durations=include_durations
        )

    async with AsyncSession(engine, expire_on_commit=False) as session:
        first_page = await list_page(include_durations=True)(session)
    assert len(first_page.items) == cfg.case_count
    assert all(
        len(item.durations or []) == cfg.definition_count for item in first_page.items
    )

    without_durations, statements_without = await _time_loads(
        engine, cfg.loads, list_page(include_durations=False)
    )
    with_durations, statements_with = await _time_loads(
        engine, cfg.loads, list_page(include_durations=True)
    )
    panel_case_id = first_page.items[0].id
    panel, statements_panel = await _time_loads(
        engine,
        cfg.loads,
        lambda session: CaseDurationService(session=session, role=role).list_durations(
            panel_case_id
        ),
    )
    return ReadMeasurement(
        stats={
            "list_page_without_durations": {
                **_latency_stats(without_durations),
                "statements": statements_without,
            },
            "list_page_with_durations": {
                **_latency_stats(with_durations),
                "statements": statements_with,
            },
            "case_panel_durations": {
                **_latency_stats(panel),
                "statements": statements_panel,
            },
        },
        first_page=first_page.items,
    )


def _matches(
    items: list[CaseReadMinimal],
) -> dict[tuple[uuid.UUID, uuid.UUID], DurationMatch]:
    """Each case's duration per definition: its matched events and times."""
    return {
        (item.id, duration.definition_id): (
            duration.start_event_id,
            duration.end_event_id,
            duration.started_at,
            duration.ended_at,
        )
        for item in items
        for duration in item.durations or []
    }


@contextmanager
def _entitled() -> Iterator[None]:
    with (
        patch.object(
            CaseDurationDefinitionService,
            "has_entitlement",
            new=AsyncMock(return_value=True),
        ),
        patch.object(
            CaseDurationService,
            "has_entitlement",
            new=AsyncMock(return_value=True),
        ),
        patch.object(CasesService, "has_entitlement", new=AsyncMock(return_value=True)),
    ):
        yield


def _report(name: str, summary: dict[str, Any]) -> None:
    """Print a summary and write it under ``name`` in the output file.

    ``summary`` is free-form JSON for people to read, not a typed contract.
    """
    rendered = orjson.dumps(summary, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS)
    if BENCHMARK_OUTPUT_PATH:
        path = Path(BENCHMARK_OUTPUT_PATH)
        written = orjson.loads(path.read_bytes()) if path.exists() else {}
        written[name] = summary
        path.write_bytes(
            orjson.dumps(written, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS)
        )
    print(f"\nCase duration read benchmark ({name}):")
    print(rendered.decode())


@pytest.mark.anyio
async def test_case_duration_read_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    """Measure a case list page and a case panel that compute durations."""

    cfg = ReadBenchmarkConfig()
    monkeypatch.setattr(config, "TRACECAT__CASE_TRIGGERS_ENABLED", False)
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
        with _entitled():
            role = await _seed(
                engine,
                cfg,
                _distinct_anchors(cfg.definition_count),
                lambda: _value_change_history(cfg.history_events_per_case),
            )
            await _analyze(engine)
            measured = await _measure_reads(engine, role, cfg)
        _report("event_anchors", {"config": cfg.summary(), **measured.stats})
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_case_duration_change_anchor_read_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measure the same reads before and after the move to change anchors.

    The definitions are stored as event anchors, then moved with the real
    move, which stores convertible sides as change anchors next to their
    event anchors. Both reads must compute the same durations.
    """

    cfg = ReadBenchmarkConfig()
    monkeypatch.setattr(config, "TRACECAT__CASE_TRIGGERS_ENABLED", False)
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
        with _entitled():
            tag_id = uuid.uuid4()
            assignees: list[uuid.UUID | None] = [uuid.uuid4(), uuid.uuid4(), None]
            role = await _seed(
                engine,
                cfg,
                _mixed_anchors(cfg.definition_count),
                lambda: _mixed_history(
                    cfg.history_events_per_case, tag_id=tag_id, assignees=assignees
                ),
            )
            await _backfill_change_lines(engine, role)
            await _analyze(engine)
            before = await _measure_reads(engine, role, cfg)
            anchor_sides = await _move_to_change_anchors(engine, role)
            assert anchor_sides["change_anchor_sides"] > 0
            after = await _measure_reads(engine, role, cfg)
        assert _matches(after.first_page) == _matches(before.first_page)
        _report(
            "mixed_anchors",
            {
                "config": {**cfg.summary(), **anchor_sides},
                "before_move_event_anchors": before.stats,
                "after_move_change_anchors": after.stats,
            },
        )
    finally:
        # Other tests in the session expect the move not done.
        async with AsyncSession(engine) as session:
            await session.execute(
                delete(PlatformSetting).where(
                    PlatformSetting.key == MOVE_DONE_SETTING_KEY
                )
            )
            await session.commit()
        await engine.dispose()
