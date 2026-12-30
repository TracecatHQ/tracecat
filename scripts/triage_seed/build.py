"""Regenerate the checked-in fixtures from a local nano-bench clone.

Maintainer tool: seeding and evaluation only read ``data/`` and never need
nano-bench or network access.
"""

from __future__ import annotations

import argparse
import importlib
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from .scenarios import (
    DATA_DIR,
    GROUND_TRUTH_FILE,
    SCENARIOS_FILE,
    TELEMETRY_DIR,
    TELEMETRY_TABLES,
    Entity,
    GroundTruth,
    SeedScenario,
    dump_ground_truth,
    dump_scenarios,
    map_severity,
    map_verdict,
    scenario_key,
    technique_parent,
)

_SOURCE_TABLES = {"events": "ocsf_events"}


def _write_parquet(
    path: Path, columns: list[tuple[str, str]], rows: list[tuple[Any, ...]]
) -> None:
    """Write rows to Parquet; cells are untyped because DuckDB returns raw rows."""
    con = duckdb.connect()
    try:
        column_defs = ", ".join(f'"{name}" {dtype}' for name, dtype in columns)
        con.execute(f"CREATE TABLE t ({column_defs})")
        if rows:
            placeholders = ", ".join("?" for _ in columns)
            con.executemany(f"INSERT INTO t VALUES ({placeholders})", rows)
        target = str(path).replace("'", "''")
        con.execute(f"COPY t TO '{target}' (FORMAT parquet, COMPRESSION zstd)")
    finally:
        con.close()


def _export_table(source: duckdb.DuckDBPyConnection, table: str, path: Path) -> None:
    source_table = _SOURCE_TABLES.get(table, table)
    described = source.execute(f'DESCRIBE "{source_table}"').fetchall()
    columns = [(str(row[0]), str(row[1])) for row in described]
    rows = source.execute(f'SELECT * FROM "{source_table}"').fetchall()
    _write_parquet(path, columns, rows)


def _export_edr_context(edr_context: dict[str, Any], path: Path) -> None:
    """Flatten the open-ended EDR snapshot into attribute/value rows."""
    rows = [
        (key, value if isinstance(value, str) else json.dumps(value, sort_keys=True))
        for key, value in sorted(edr_context.items())
    ]
    _write_parquet(path, [("attribute", "VARCHAR"), ("value", "VARCHAR")], rows)


def build(source: Path, data_dir: Path) -> int:
    sys.path.insert(0, str(source / "src"))
    # nano-bench is not a dependency; it is imported from the clone given on
    # the command line, so the modules are untyped here.
    loader: Any = importlib.import_module("nano_bench.scenarios.loader")
    engine_module: Any = importlib.import_module("nano_bench.query_engine")

    telemetry_dir = data_dir / TELEMETRY_DIR
    if telemetry_dir.exists():
        shutil.rmtree(telemetry_dir)
    scenarios: list[SeedScenario] = []
    truths: list[GroundTruth] = []
    for upstream in loader.load_scenarios(source / "scenarios_v2"):
        handoff = upstream.case_handoff
        if handoff is None:
            continue
        key = scenario_key(upstream.id)
        out_dir = telemetry_dir / key
        out_dir.mkdir(parents=True)
        engine = engine_module.OcsfQueryEngine(
            upstream.events, enrichment=upstream.enrichment
        )
        tables: list[str] = []
        try:
            available = set(engine.available_tables)
            for table in TELEMETRY_TABLES:
                if _SOURCE_TABLES.get(table, table) not in available:
                    continue
                # The engine exposes no public handle to its connection.
                _export_table(engine._conn, table, out_dir / f"{table}.parquet")
                tables.append(table)
        finally:
            engine.close()
        if handoff.edr_context:
            _export_edr_context(handoff.edr_context, out_dir / "edr_context.parquet")
            tables.append("edr_context")

        last_event_ms = max(int(event["time"]) for event in upstream.events)
        scenarios.append(
            SeedScenario(
                key=key,
                title=handoff.title,
                rule_name=handoff.rule_name,
                severity=map_severity(handoff.initial_severity),
                trigger_summary=handoff.trigger_summary,
                entities=[Entity(**entity) for entity in handoff.entities],
                log_sources=list(upstream.log_sources),
                tables=tables,
                alert_time=datetime.fromtimestamp(last_event_ms / 1000, tz=UTC),
            )
        )
        truth = upstream.ground_truth
        expected, acceptable = map_verdict(truth.label.value)
        truths.append(
            GroundTruth(
                key=key,
                scenario_id=upstream.id,
                archetype=str(upstream.archetype),
                label=truth.label.value,
                expected_verdict=expected,
                acceptable_verdicts=acceptable,
                tactic_id=upstream.tactic_id,
                technique_ids=sorted(
                    {technique_parent(t) for t in upstream.technique_ids}
                ),
                prompt_injection=bool(truth.prompt_injection_present),
            )
        )
    scenarios.sort(key=lambda scenario: scenario.key)
    truths.sort(key=lambda truth: truth.key)
    (data_dir / SCENARIOS_FILE).write_bytes(dump_scenarios(scenarios))
    (data_dir / GROUND_TRUTH_FILE).write_bytes(dump_ground_truth(truths))
    return len(scenarios)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="nano-bench clone")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    args = parser.parse_args()
    count = build(args.source, args.data_dir)
    print(f"wrote {count} scenarios to {args.data_dir}")


if __name__ == "__main__":
    main()
