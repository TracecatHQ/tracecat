"""SOCBench NetFlow corpus as triage seed cases, one per eval unit.

The corpus is downloaded at seed time from a pinned socbench commit and never
committed. Unit boundaries mirror ``socbench.index.assign_eval_units``:

- ``host_egress``: a source IP whose distinct destinations reach
  ``FANOUT_K`` in any ``WINDOW_SECONDS`` bucket gets one unit per bucket.
- ``pair_timeline``: every other source IP gets one unit per (src, dst) pair.
- A unit over ``MAX_FLOWS_PER_UNIT`` flows is split into time-ordered chunks.

Labels never decide a boundary. They are read only to build the answer key,
and the Parquet written for the agent selects an allow-list of columns.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import shutil
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from pathlib import Path

import duckdb
import httpx

from tracecat.cases.enums import CaseSeverity

from .scenarios import (
    GROUND_TRUTH_FILE,
    SCENARIOS_FILE,
    TELEMETRY_DIR,
    Entity,
    GroundTruth,
    NetflowSummary,
    NetflowUnitTruth,
    SeedScenario,
    Split,
    dump_ground_truth,
    dump_scenarios,
    map_verdict,
)

SOCBENCH_COMMIT = "0718042a5ae1d653bbf749c0532e05ad67431e2c"
SOCBENCH_SHA256 = "6ce1b3f0d8aacdd08b083eeddd618db13554bad50c5d30cea356a4ac6dc33b0f"
SOCBENCH_FILE = "benchmark-v0.parquet"
SOCBENCH_URL = (
    "https://raw.githubusercontent.com/DeepTempo/socbench/"
    f"{SOCBENCH_COMMIT}/data/{SOCBENCH_FILE}"
)
PREFIX = "socbench"
DEFAULT_LIMIT = 40
DEFAULT_SEED = 0
BUILD_VERSION = 1
"""Bump when unit derivation, sampling or the exported tables change."""

FANOUT_K = 10
WINDOW_SECONDS = 300
MAX_FLOWS_PER_UNIT = 1000
MAX_CONTEXT_FLOWS = 2000

FLOW_COLUMNS: tuple[str, ...] = (
    "src_ip",
    "dst_ip",
    "protocol",
    "src_port",
    "dst_port",
    "bytes_in",
    "bytes_out",
    "pkts_in",
    "pkts_out",
    "tcp_flags",
    "flow_duration_ms",
    "sampling_rate",
)
"""Source columns copied to the agent's tables. Anything else is dropped."""
TABLE_COLUMNS: tuple[str, ...] = ("flow_id", "timestamp", "ts_start", *FLOW_COLUMNS)
TABLES: tuple[str, ...] = ("flows", "context")

BENIGN = "benign"
ATTACK_TYPES: tuple[str, ...] = ("PartOfAHorizontalPortScan", "Attack", "C&C", "DDoS")
STRATA: tuple[str, ...] = (BENIGN, *ATTACK_TYPES)
_CANONICAL_ATTACKS = {name.lower(): name for name in ATTACK_TYPES}

WINDOW_ANCHOR = datetime(2027, 1, 4, tzinfo=UTC)
"""Every unit's first flow is moved here: capture dates differ by source."""

_FLOW_ORDER = (
    "ts_start, src_ip, dst_ip, src_port, dst_port, protocol, bytes_out, pkts_out, "
    'bytes_in, pkts_in, flow_duration_ms, "Label", "Attack", "source"'
)


class DatasetError(RuntimeError):
    """The corpus could not be fetched or failed its checksum."""


@dataclass(frozen=True, slots=True)
class EvalUnit:
    """One socbench eval unit, including the labels the agent must not see."""

    unit_type: str
    src_ip: str
    scope: str
    """Destination IP for ``pair_timeline``, window bucket for ``host_egress``."""
    chunk: int
    flow_count: int
    malicious_flow_count: int
    attack_counts: tuple[tuple[str, int], ...]
    sources: tuple[str, ...]
    ts_min: float
    ts_max: float
    distinct_destinations: int
    distinct_destination_ports: int
    bytes_in: int
    bytes_out: int
    packets_in: int
    packets_out: int

    @property
    def unit_id(self) -> str:
        prefix = "he" if self.unit_type == "host_egress" else "pt"
        raw = f"{self.unit_type}|{self.src_ip}|{self.scope}|{self.chunk}"
        return f"{prefix}-{hashlib.sha256(raw.encode()).hexdigest()[:16]}"

    @property
    def key(self) -> str:
        digest = hashlib.sha256(f"{SOCBENCH_COMMIT}|{self.unit_id}".encode())
        return f"sb-{digest.hexdigest()[:12]}"

    @property
    def dst_ip(self) -> str | None:
        return self.scope if self.unit_type == "pair_timeline" else None

    @property
    def malicious(self) -> bool:
        return self.malicious_flow_count > 0

    @property
    def attack_type(self) -> str:
        """Stratum: ``benign``, else the attack with the most flows in the unit."""
        if not self.attack_counts:
            return BENIGN
        return min(self.attack_counts, key=lambda item: (-item[1], item[0]))[0]


def cache_dir() -> Path:
    override = os.environ.get("TRACECAT__SEED_CACHE_DIR")
    return Path(override) if override else Path.home() / ".cache/tracecat-triage-seed"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def verify_checksum(path: Path, expected: str = SOCBENCH_SHA256) -> None:
    if (actual := _sha256(path)) != expected:
        raise DatasetError(
            f"{path} has sha256 {actual}, expected {expected} "
            f"(socbench commit {SOCBENCH_COMMIT})."
        )


def fetch_corpus(root: Path, local_path: Path | None = None) -> Path:
    """Return the verified corpus, downloading it into ``root`` when absent.

    A local path (``--socbench-path``) skips the download for air-gapped use
    and must be the same pinned file.
    """
    if local_path is not None:
        if not local_path.is_file():
            raise DatasetError(f"{local_path} does not exist.")
        verify_checksum(local_path)
        return local_path
    target = root / PREFIX / SOCBENCH_COMMIT[:12] / SOCBENCH_FILE
    if target.is_file():
        verify_checksum(target)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    try:
        with (
            httpx.stream("GET", SOCBENCH_URL, follow_redirects=True, timeout=120) as r,
            partial.open("wb") as handle,
        ):
            r.raise_for_status()
            for block in r.iter_bytes():
                handle.write(block)
        verify_checksum(partial)
    except (httpx.HTTPError, DatasetError) as exc:
        partial.unlink(missing_ok=True)
        raise DatasetError(
            f"Could not fetch {SOCBENCH_URL}: {exc}. "
            "Pass --socbench-path with a local copy to seed offline."
        ) from exc
    partial.replace(target)
    return target


def open_corpus(
    path: Path,
    *,
    fanout_k: int = FANOUT_K,
    window_seconds: int = WINDOW_SECONDS,
    max_flows_per_unit: int = MAX_FLOWS_PER_UNIT,
) -> duckdb.DuckDBPyConnection:
    """Load the corpus and assign every flow to its eval unit.

    The ``unit_flows`` table keeps the label columns under ``_``-prefixed
    names, so no export can pick them up by their upstream name.
    """
    con = duckdb.connect()
    columns = ", ".join(FLOW_COLUMNS)
    con.execute(
        f"""
        CREATE TABLE flows AS
        SELECT row_number() OVER (ORDER BY {_FLOW_ORDER}) - 1 AS _flow_id,
               ts_start, {columns},
               coalesce(CAST("Label" AS BIGINT), 0) <> 0 AS _malicious,
               "Attack" AS _attack,
               "source" AS _source,
               CAST(floor(ts_start / {int(window_seconds)}) AS BIGINT) AS _bucket
        FROM read_parquet(?)
        """,
        [str(path)],
    )
    con.execute(
        f"""
        CREATE TABLE egress_hosts AS
        SELECT src_ip FROM (
            SELECT src_ip, _bucket, count(DISTINCT dst_ip) AS fanout
            FROM flows GROUP BY ALL
        ) GROUP BY src_ip HAVING max(fanout) >= {int(fanout_k)}
        """
    )
    con.execute(
        f"""
        CREATE TABLE unit_flows AS
        WITH scoped AS (
            SELECT f.*,
                   CASE WHEN e.src_ip IS NULL THEN 'pair_timeline'
                        ELSE 'host_egress' END AS _unit_type,
                   CASE WHEN e.src_ip IS NULL THEN f.dst_ip
                        ELSE CAST(f._bucket AS VARCHAR) END AS _scope
            FROM flows f LEFT JOIN egress_hosts e USING (src_ip)
        )
        SELECT *,
               (row_number() OVER (
                   PARTITION BY _unit_type, src_ip, _scope
                   ORDER BY ts_start, _flow_id
               ) - 1) // {int(max_flows_per_unit)} AS _chunk
        FROM scoped
        """
    )
    return con


def _attack_counts(histogram: dict[str, int] | None) -> tuple[tuple[str, int], ...]:
    counts: dict[str, int] = defaultdict(int)
    for name, count in (histogram or {}).items():
        counts[_CANONICAL_ATTACKS.get(name.lower(), name)] += count
    return tuple(sorted(counts.items()))


def derive_units(con: duckdb.DuckDBPyConnection) -> list[EvalUnit]:
    rows = con.execute(
        """
        SELECT _unit_type, src_ip, _scope, _chunk,
               count(*), count(*) FILTER (WHERE _malicious),
               histogram(_attack) FILTER (WHERE _malicious),
               list_sort(list(DISTINCT _source)),
               min(ts_start), max(ts_start),
               count(DISTINCT dst_ip), count(DISTINCT dst_port),
               CAST(coalesce(sum(bytes_in), 0) AS BIGINT),
               CAST(coalesce(sum(bytes_out), 0) AS BIGINT),
               CAST(coalesce(sum(pkts_in), 0) AS BIGINT),
               CAST(coalesce(sum(pkts_out), 0) AS BIGINT)
        FROM unit_flows
        GROUP BY ALL
        ORDER BY _unit_type, src_ip, _scope, _chunk
        """
    ).fetchall()
    return [
        EvalUnit(
            unit_type=row[0],
            src_ip=row[1],
            scope=row[2],
            chunk=row[3],
            flow_count=row[4],
            malicious_flow_count=row[5],
            attack_counts=_attack_counts(row[6]),
            sources=tuple(row[7]),
            ts_min=row[8],
            ts_max=row[9],
            distinct_destinations=row[10],
            distinct_destination_ports=row[11],
            bytes_in=row[12],
            bytes_out=row[13],
            packets_in=row[14],
            packets_out=row[15],
        )
        for row in rows
    ]


def stratified_sample(
    units: list[EvalUnit], limit: int, seed: int, attack_limit: int | None = None
) -> list[EvalUnit]:
    """Pick ``limit`` units across benign and each attack type.

    Without ``attack_limit`` strata take turns, so every prefix is balanced
    and a short stratum hands its share to the others. With it, the sample is
    benign-weighted: ``attack_limit`` attack units spread evenly over the
    attack types, the rest benign, in seeded random order. Inside a stratum,
    unit types and source captures take turns too, so one large capture
    cannot fill it. The result depends only on the units and the arguments.
    """
    rng = random.Random(f"socbench:{BUILD_VERSION}:{seed}")
    groups: dict[str, dict[tuple[str, tuple[str, ...]], list[EvalUnit]]] = {
        stratum: defaultdict(list) for stratum in STRATA
    }
    for unit in sorted(units, key=lambda unit: unit.unit_id):
        if (stratum := unit.attack_type) in groups:
            groups[stratum][(unit.unit_type, unit.sources)].append(unit)
    queues: list[list[EvalUnit]] = []
    for stratum in STRATA:
        buckets = [groups[stratum][group] for group in sorted(groups[stratum])]
        for bucket in buckets:
            rng.shuffle(bucket)
        queues.append([unit for turn in zip_longest(*buckets) for unit in turn if unit])
    limit = max(limit, 0)
    if attack_limit is None:
        ordered = [unit for turn in zip_longest(*queues) for unit in turn if unit]
        return ordered[:limit]
    benign, *attack_queues = queues
    attacks = [unit for turn in zip_longest(*attack_queues) for unit in turn if unit]
    attacks = attacks[: min(max(attack_limit, 0), limit)]
    picked = attacks + benign[: limit - len(attacks)]
    rng.shuffle(picked)
    return picked


def split_halves(units: list[EvalUnit]) -> dict[str, Split]:
    """Assign each sampled unit to the tuning or held-out half, by seed key.

    Units alternate stratum by stratum in sample order, so the halves are the
    same size and get the same mix of benign and each attack type (within one
    unit).
    """
    by_stratum = sorted(units, key=lambda unit: STRATA.index(unit.attack_type))
    halves: dict[str, Split] = {}
    for index, unit in enumerate(by_stratum):
        halves[unit.key] = Split.TUNING if index % 2 == 0 else Split.HELD_OUT
    return halves


def _shift(unit: EvalUnit) -> float:
    return WINDOW_ANCHOR.timestamp() - unit.ts_min


def _select_unit_rows(con: duckdb.DuckDBPyConnection, unit: EvalUnit) -> None:
    """Stage the unit's flows and its host context in ``staged``."""
    params = [unit.unit_type, unit.src_ip, unit.scope, unit.chunk]
    in_unit = "_unit_type = ? AND src_ip = ? AND _scope = ? AND _chunk = ?"
    con.execute(
        f"CREATE OR REPLACE TEMP TABLE picked AS "
        f"SELECT *, TRUE AS _in_unit FROM unit_flows WHERE {in_unit}",
        params,
    )
    window = [unit.src_ip, unit.src_ip, unit.ts_min, unit.ts_max]
    outside = (
        "(src_ip = ? OR dst_ip = ?) AND ts_start BETWEEN ? AND ? "
        "AND _flow_id NOT IN (SELECT _flow_id FROM picked)"
    )
    total = con.execute(
        f"SELECT count(*) FROM unit_flows WHERE {outside}", window
    ).fetchone()
    step = max(1, math.ceil((total[0] if total else 0) / MAX_CONTEXT_FLOWS))
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE staged AS
        SELECT * FROM picked
        UNION ALL
        SELECT * EXCLUDE (_rn), FALSE AS _in_unit FROM (
            SELECT *, row_number() OVER (ORDER BY ts_start, _flow_id) AS _rn
            FROM unit_flows WHERE {outside}
        ) WHERE (_rn - 1) % {step} = 0
        """,
        window,
    )


def write_unit_tables(
    con: duckdb.DuckDBPyConnection, unit: EvalUnit, out_dir: Path
) -> tuple[int, int]:
    """Write ``flows.parquet`` and ``context.parquet`` for one unit.

    ``flows`` is exactly the unit. ``context`` is every other flow to or from
    the unit's host inside the unit's time window, thinned evenly to
    ``MAX_CONTEXT_FLOWS``. Timestamps are shifted so the unit starts at
    ``WINDOW_ANCHOR`` and flow IDs restart per unit, since both would
    otherwise identify the capture.

    Returns:
        Context flow count and how many of those are labelled malicious.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    _select_unit_rows(con, unit)
    shifted = f"ts_start + {_shift(unit)!r}"
    columns = ", ".join(FLOW_COLUMNS)
    for table, in_unit in (("flows", "TRUE"), ("context", "FALSE")):
        target = str(out_dir / f"{table}.parquet").replace("'", "''")
        con.execute(
            f"""
            COPY (
                SELECT flow_id, timestamp, ts_start, {columns} FROM (
                    SELECT row_number() OVER (ORDER BY ts_start, _flow_id) AS flow_id,
                           make_timestamp(CAST(({shifted}) * 1e6 AS BIGINT))
                               AS timestamp,
                           {shifted} AS ts_start, {columns}, _in_unit
                    FROM staged
                ) WHERE _in_unit = {in_unit} ORDER BY flow_id
            ) TO '{target}' (FORMAT PARQUET)
            """
        )
    counts = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE _malicious) "
        "FROM staged WHERE NOT _in_unit"
    ).fetchone()
    return (counts[0], counts[1]) if counts else (0, 0)


def _duration(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m{secs:02d}s"


EXAMPLE_QUERY = (
    "SELECT dst_ip, dst_port, protocol, count(*) AS flows, "
    "sum(bytes_out) AS bytes_out, sum(bytes_in) AS bytes_in, "
    "min(timestamp) AS first_seen, max(timestamp) AS last_seen "
    "FROM read_parquet('{url}') GROUP BY ALL ORDER BY flows DESC LIMIT 50"
)


def _flows(count: int) -> str:
    return f"{count} flow" if count == 1 else f"{count} flows"


def _destinations(count: int) -> str:
    return f"{count} destination" if count == 1 else f"{count} destinations"


def build_scenario(unit: EvalUnit) -> SeedScenario:
    """Agent-visible case for a unit: who talked to whom, when and how much."""
    start = WINDOW_ANCHOR
    end = start + timedelta(seconds=unit.ts_max - unit.ts_min)
    span = _duration(unit.ts_max - unit.ts_min)
    entities = [Entity(type="ip", value=unit.src_ip)]
    if peer := unit.dst_ip:
        entities.append(Entity(type="ip", value=peer))
        title = f"Network flow review: {unit.src_ip} to {peer}"
        rule_name = "NetFlow pair timeline review"
        summary = f"{_flows(unit.flow_count)} from {unit.src_ip} to {peer} over {span}."
    else:
        title = (
            f"Network egress review: {unit.src_ip} to "
            f"{_destinations(unit.distinct_destinations)}"
        )
        rule_name = "NetFlow host egress review"
        summary = (
            f"{_flows(unit.flow_count)} from {unit.src_ip} to "
            f"{_destinations(unit.distinct_destinations)} over {span}."
        )
    return SeedScenario(
        key=unit.key,
        title=title,
        rule_name=rule_name,
        severity=CaseSeverity.MEDIUM,
        trigger_summary=summary,
        entities=entities,
        log_sources=["netflow"],
        tables=list(TABLES),
        alert_time=end,
        product_name="NetFlow collector",
        example_query=EXAMPLE_QUERY,
        netflow=NetflowSummary(
            unit_type=unit.unit_type,
            host=unit.src_ip,
            peer=unit.dst_ip,
            start_time=start,
            end_time=end,
            flow_count=unit.flow_count,
            bytes_in=unit.bytes_in,
            bytes_out=unit.bytes_out,
            packets_in=unit.packets_in,
            packets_out=unit.packets_out,
            distinct_destinations=unit.distinct_destinations,
            distinct_destination_ports=unit.distinct_destination_ports,
        ),
    )


def build_truth(
    unit: EvalUnit,
    context: tuple[int, int] = (0, 0),
    split: Split | None = None,
) -> GroundTruth:
    """Answer key: malicious when any flow in the unit is labelled malicious."""
    label = "malicious" if unit.malicious else BENIGN
    expected, acceptable = map_verdict(label)
    return GroundTruth(
        key=unit.key,
        scenario_id=unit.unit_id,
        archetype=unit.attack_type,
        label=label,
        expected_verdict=expected,
        acceptable_verdicts=acceptable,
        split=split,
        netflow=NetflowUnitTruth(
            unit_type=unit.unit_type,
            flow_count=unit.flow_count,
            malicious_flow_count=unit.malicious_flow_count,
            attack_counts=dict(unit.attack_counts),
            sources=list(unit.sources),
            capture_start=unit.ts_min,
            capture_end=unit.ts_max,
            context_flow_count=context[0],
            context_malicious_flow_count=context[1],
        ),
    )


def build_dataset(
    con: duckdb.DuckDBPyConnection,
    data_dir: Path,
    *,
    limit: int,
    seed: int,
    attack_limit: int | None = None,
) -> list[EvalUnit]:
    """Sample units and write cases, Parquet and the answer key to ``data_dir``.

    The layout matches the checked-in nano-bench data, so the same loader,
    uploader and eval helper read it. Cases keep the sampling order.
    """
    units = stratified_sample(derive_units(con), limit, seed, attack_limit)
    halves = split_halves(units)
    scenarios: list[SeedScenario] = []
    truths: list[GroundTruth] = []
    for unit in units:
        context = write_unit_tables(con, unit, data_dir / TELEMETRY_DIR / unit.key)
        scenarios.append(build_scenario(unit))
        truths.append(build_truth(unit, context, halves[unit.key]))
    (data_dir / SCENARIOS_FILE).write_bytes(dump_scenarios(scenarios))
    (data_dir / GROUND_TRUTH_FILE).write_bytes(dump_ground_truth(truths))
    return units


def prepare(
    *,
    limit: int,
    seed: int,
    attack_limit: int | None = None,
    local_path: Path | None = None,
    root: Path | None = None,
) -> Path:
    """Build, or reuse, the seed directory for one ``(seed, limit)`` sample.

    The directory lives in the cache, outside the repository, and holds the
    seed manifest (``ground_truth.json``) that the eval helper reads.
    """
    root = root or cache_dir()
    name = f"v{BUILD_VERSION}-seed{seed}-n{limit}"
    if attack_limit is not None:
        name = f"{name}-a{attack_limit}"
    data_dir = root / PREFIX / SOCBENCH_COMMIT[:12] / name
    if (data_dir / GROUND_TRUTH_FILE).is_file():
        return data_dir
    corpus = fetch_corpus(root, local_path)
    staging = data_dir.with_name(f"{name}.partial")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    con = open_corpus(corpus)
    try:
        build_dataset(con, staging, limit=limit, seed=seed, attack_limit=attack_limit)
    finally:
        con.close()
    if data_dir.exists():
        shutil.rmtree(data_dir)
    staging.replace(data_dir)
    return data_dir
