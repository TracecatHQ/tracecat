"""Opt-in benchmark for computing case durations when they are read.

Durations are computed from case events on every read. This measures what a
case list page and a case panel pay for that.

Run with:

    TRACECAT_RUN_CASE_DURATION_BENCHMARKS=1 \
    uv run pytest tests/integration/test_case_duration_read_benchmarks.py -s

Tune the synthetic load with:

    TRACECAT_CASE_DURATION_READ_BENCHMARK_CASES  (at most the cursor page limit, 200)
    TRACECAT_CASE_DURATION_READ_BENCHMARK_DEFINITIONS
    TRACECAT_CASE_DURATION_READ_BENCHMARK_HISTORY_EVENTS
    TRACECAT_CASE_DURATION_READ_BENCHMARK_LOADS
    TRACECAT_CASE_DURATION_READ_BENCHMARK_OUTPUT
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
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import meteorjson as orjson
import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from tests.database import TEST_DB_CONFIG
from tracecat import config
from tracecat.auth.types import Role
from tracecat.authz.scopes import ADMIN_SCOPES
from tracecat.cases.durations.schemas import (
    CaseDurationAnchorSelection,
    CaseDurationDefinitionCreate,
    CaseDurationEventAnchor,
    CaseDurationEventFilters,
)
from tracecat.cases.durations.service import (
    CaseDurationDefinitionService,
    CaseDurationService,
)
from tracecat.cases.enums import CaseEventType, CasePriority, CaseSeverity, CaseStatus
from tracecat.cases.schemas import CaseCreate, CaseReadMinimal
from tracecat.cases.service import CasesService
from tracecat.db.models import CaseEvent, Organization, Workspace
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


def _latency_stats(values: list[float]) -> dict[str, float | int | None]:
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


# Each event type the benchmark seeds, with the values it cycles through.
_VALUE_CHANGES: list[tuple[CaseEventType, list[str]]] = [
    (CaseEventType.STATUS_CHANGED, [s.value for s in CaseStatus]),
    (CaseEventType.PRIORITY_CHANGED, [p.value for p in CasePriority]),
    (CaseEventType.SEVERITY_CHANGED, [s.value for s in CaseSeverity]),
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
    ends = [
        CaseDurationEventAnchor(
            event_type=event_type,
            filters=CaseDurationEventFilters(new_values=[value]),
            selection=selection,
        )
        for event_type, values in _VALUE_CHANGES
        for value in values
        for selection in CaseDurationAnchorSelection
    ]
    if count > len(ends):
        raise ValueError(f"At most {len(ends)} distinct definitions, got {count}")
    for index, end in enumerate(ends[:count]):
        yield starts[index % len(starts)], end


async def _seed(engine: AsyncEngine, cfg: ReadBenchmarkConfig) -> Role:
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

    role = Role(
        type="user",
        workspace_id=workspace_id,
        organization_id=organization_id,
        user_id=uuid.uuid4(),
        service_id="tracecat-api",
        scopes=ADMIN_SCOPES,
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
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
        for index, (start, end) in enumerate(_distinct_anchors(cfg.definition_count)):
            await definitions.create_definition(
                CaseDurationDefinitionCreate(
                    name=f"Read benchmark duration {index}",
                    start_anchor=start,
                    end_anchor=end,
                )
            )

        base_time = datetime.now(UTC) - timedelta(hours=1)
        for case_index, case_id in enumerate(case_ids):
            for event_index in range(cfg.history_events_per_case):
                event_type, values = _VALUE_CHANGES[event_index % len(_VALUE_CHANGES)]
                session.add(
                    CaseEvent(
                        workspace_id=workspace_id,
                        case_id=case_id,
                        type=event_type,
                        data={
                            "old": values[(event_index - 1) % len(values)],
                            "new": values[event_index % len(values)],
                        },
                        user_id=role.user_id,
                        created_at=base_time
                        + timedelta(
                            milliseconds=case_index * cfg.history_events_per_case
                            + event_index
                        ),
                    )
                )
        await session.commit()
    return role


@contextmanager
def _count_statements(engine: AsyncEngine) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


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
            with _count_statements(engine) as statements:
                started = time.perf_counter()
                await load(session)
                latencies.append(time.perf_counter() - started)
            if index == 0:
                statements_per_load = len(statements)
    return latencies, statements_per_load


@pytest.mark.anyio
async def test_case_duration_read_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    """Measure a case list page and a case panel that compute durations."""

    cfg = ReadBenchmarkConfig()
    monkeypatch.setattr(config, "TRACECAT__CASE_TRIGGERS_ENABLED", False)
    engine = create_async_engine(TEST_DB_CONFIG.test_url, poolclass=NullPool)
    try:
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
            patch.object(
                CasesService, "has_entitlement", new=AsyncMock(return_value=True)
            ),
        ):
            role = await _seed(engine, cfg)
            page = CursorPaginationParams(limit=cfg.case_count)

            def list_page(
                include_durations: bool,
            ) -> Callable[
                [AsyncSession], Awaitable[CursorPaginatedResponse[CaseReadMinimal]]
            ]:
                return lambda session: CasesService(
                    session=session, role=role
                ).search_cases(page, include_durations=include_durations)

            async with AsyncSession(engine, expire_on_commit=False) as session:
                first_page = await list_page(include_durations=True)(session)
            assert len(first_page.items) == cfg.case_count
            assert all(
                len(item.durations or []) == cfg.definition_count
                for item in first_page.items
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
                lambda session: CaseDurationService(
                    session=session, role=role
                ).list_durations(panel_case_id),
            )

        summary = {
            "config": {
                "cases_per_page": cfg.case_count,
                "definitions": cfg.definition_count,
                "history_events_per_case": cfg.history_events_per_case,
                "loads": cfg.loads,
            },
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
        }
        rendered = orjson.dumps(
            summary, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS
        )
        if BENCHMARK_OUTPUT_PATH:
            with open(BENCHMARK_OUTPUT_PATH, "wb") as handle:
                handle.write(rendered)
        print("\nCase duration read benchmark:")
        print(rendered.decode())
    finally:
        await engine.dispose()
