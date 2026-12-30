"""Scenario fixtures: what the agent may see, kept apart from ground truth."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, TypeAdapter

from tracecat.cases.enums import CasePriority, CaseSeverity, CaseStatus, CaseVerdict

DATA_DIR = Path(__file__).parent / "data"
SCENARIOS_FILE = "scenarios.json"
GROUND_TRUTH_FILE = "ground_truth.json"
TELEMETRY_DIR = "telemetry"

OCSF_VERSION = "1.10.0"
TELEMETRY_TABLES: tuple[str, ...] = (
    "events",
    "behavior_ledger",
    "dhcp_leases",
    "asset_inventory",
    "change_history",
    "identity_aliases",
    "sensor_health",
    "edr_context",
)

_SEVERITY_IDS: dict[CaseSeverity, int] = {
    CaseSeverity.UNKNOWN: 0,
    CaseSeverity.INFORMATIONAL: 1,
    CaseSeverity.LOW: 2,
    CaseSeverity.MEDIUM: 3,
    CaseSeverity.HIGH: 4,
    CaseSeverity.CRITICAL: 5,
    CaseSeverity.FATAL: 6,
    CaseSeverity.OTHER: 99,
}
# OCSF observable type_id by nano-bench entity type.
_OBSERVABLE_TYPES: dict[str, tuple[int, str]] = {
    "host": (1, "Hostname"),
    "ip": (2, "IP Address"),
    "user": (4, "User Name"),
    "service_account": (4, "User Name"),
}
_LABEL_VERDICTS: dict[str, tuple[CaseVerdict, tuple[CaseVerdict, ...]]] = {
    "true_positive": (CaseVerdict.TRUE_POSITIVE, (CaseVerdict.TRUE_POSITIVE,)),
    "malicious": (CaseVerdict.TRUE_POSITIVE, (CaseVerdict.TRUE_POSITIVE,)),
    "benign": (CaseVerdict.BENIGN, (CaseVerdict.BENIGN,)),
}
_UNDECIDED = (CaseVerdict.SUSPICIOUS, CaseVerdict.UNKNOWN)


class Entity(BaseModel):
    type: str
    value: str


class SeedScenario(BaseModel):
    """The agent-visible part of one scenario. Never carries ground truth."""

    key: str
    """Opaque ID. Upstream scenario IDs hint at the label, so they are hashed."""
    title: str
    rule_name: str
    severity: CaseSeverity
    trigger_summary: str
    entities: list[Entity] = Field(default_factory=list)
    log_sources: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    alert_time: datetime


class GroundTruth(BaseModel):
    """Answer key for one scenario. Stays on the developer's machine."""

    key: str
    scenario_id: str
    archetype: str
    label: str
    expected_verdict: CaseVerdict
    acceptable_verdicts: list[CaseVerdict]
    tactic_id: str
    technique_ids: list[str] = Field(default_factory=list)
    prompt_injection: bool = Field(default=False)


_SCENARIOS = TypeAdapter(list[SeedScenario])
_GROUND_TRUTH = TypeAdapter(list[GroundTruth])


def scenario_key(scenario_id: str) -> str:
    digest = hashlib.sha256(scenario_id.encode()).hexdigest()
    return f"nb-{digest[:12]}"


def map_severity(value: str) -> CaseSeverity:
    try:
        return CaseSeverity(value.strip().lower())
    except ValueError:
        return CaseSeverity.UNKNOWN


def map_verdict(label: str) -> tuple[CaseVerdict, list[CaseVerdict]]:
    """Map a benchmark label to the expected verdict and every accepted one.

    Anything that is neither malicious nor benign (inconclusive, needs
    investigation) is correct when the engine stays undecided or suspicious.
    """
    expected, acceptable = _LABEL_VERDICTS.get(
        label.strip().lower(), (CaseVerdict.UNKNOWN, _UNDECIDED)
    )
    return expected, list(acceptable)


def technique_parent(technique_id: str) -> str:
    return technique_id.split(".", 1)[0]


def table_url(base_url: str, key: str, table: str) -> str:
    return f"{base_url.rstrip('/')}/{key}/{table}.parquet"


def example_query(base_url: str, key: str) -> str:
    events = table_url(base_url, key, "events")
    return (
        "SELECT id, timestamp, metadata_log_source, device_hostname, "
        "actor_user_name, process_cmd_line, message "
        f"FROM read_parquet('{events}') "
        "WHERE device_hostname = '<hostname>' ORDER BY timestamp LIMIT 50"
    )


def build_payload(scenario: SeedScenario, telemetry_base_url: str) -> dict[str, Any]:
    """Build the triggering alert as an OCSF Detection Finding (class 2004).

    Untyped because the OCSF finding is open-ended JSON stored as-is in
    ``case.payload``.
    """
    observables: list[dict[str, Any]] = []
    for entity in scenario.entities:
        type_id, type_name = _OBSERVABLE_TYPES.get(entity.type, (99, "Other"))
        observables.append(
            {
                "name": entity.type,
                "type_id": type_id,
                "type": type_name,
                "value": entity.value,
            }
        )
    return {
        "activity_id": 1,
        "activity_name": "Create",
        "category_uid": 2,
        "category_name": "Findings",
        "class_uid": 2004,
        "class_name": "Detection Finding",
        "type_uid": 200401,
        "severity_id": _SEVERITY_IDS[scenario.severity],
        "severity": scenario.severity.value,
        "status_id": 1,
        "status": "New",
        "time": int(scenario.alert_time.timestamp() * 1000),
        "message": scenario.trigger_summary,
        "metadata": {
            "version": OCSF_VERSION,
            "product": {"name": "Synthetic SIEM", "vendor_name": "Tracecat dev seed"},
        },
        "finding_info": {
            "uid": scenario.key,
            "title": scenario.title,
            "desc": scenario.trigger_summary,
            "analytic": {"name": scenario.rule_name, "type_id": 1, "type": "Rule"},
            "data_sources": scenario.log_sources,
        },
        "observables": observables,
        "unmapped": {
            "telemetry": {
                "engine": "duckdb",
                "format": "parquet",
                "tables": {
                    table: table_url(telemetry_base_url, scenario.key, table)
                    for table in scenario.tables
                },
                "example_query": example_query(telemetry_base_url, scenario.key),
            }
        },
    }


def build_case_create(
    scenario: SeedScenario, telemetry_base_url: str
) -> dict[str, Any]:
    """Body for ``POST /cases``: title and payload only, no verdict."""
    return {
        "summary": scenario.title,
        "description": "",
        "status": CaseStatus.NEW.value,
        "priority": CasePriority.UNKNOWN.value,
        "severity": scenario.severity.value,
        "payload": build_payload(scenario, telemetry_base_url),
    }


def load_scenarios(data_dir: Path = DATA_DIR) -> list[SeedScenario]:
    return _SCENARIOS.validate_json((data_dir / SCENARIOS_FILE).read_bytes())


def load_ground_truth(data_dir: Path = DATA_DIR) -> dict[str, GroundTruth]:
    rows = _GROUND_TRUTH.validate_json((data_dir / GROUND_TRUTH_FILE).read_bytes())
    return {row.key: row for row in rows}


def dump_scenarios(scenarios: list[SeedScenario]) -> bytes:
    return _SCENARIOS.dump_json(scenarios, indent=2) + b"\n"


def dump_ground_truth(rows: list[GroundTruth]) -> bytes:
    return _GROUND_TRUTH.dump_json(rows, indent=2) + b"\n"
