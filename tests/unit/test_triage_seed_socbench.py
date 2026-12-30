"""SOCBench seed: unit derivation, label stripping, sampling and calibration."""

from pathlib import Path

import duckdb
import orjson
import pytest

from scripts.triage_seed import socbench
from scripts.triage_seed.metrics import (
    CaseResult,
    calibration,
    evaluate,
    format_calibration,
    format_thresholds,
    verdict_at,
)
from scripts.triage_seed.scenarios import (
    GROUND_TRUTH_FILE,
    SCENARIOS_FILE,
    TELEMETRY_DIR,
    GroundTruth,
    build_case_create,
    load_ground_truth,
    load_scenarios,
    map_verdict,
)
from scripts.triage_seed.socbench import (
    DatasetError,
    EvalUnit,
    build_dataset,
    derive_units,
    fetch_corpus,
    open_corpus,
    stratified_sample,
)
from tracecat.cases.enums import CaseVerdict
from tracecat.triage.constants import BENIGN_THRESHOLD_BPS
from tracecat.triage.engine import confidence_for, verdict_for
from tracecat.triage.enums import TriageStatus

BASE_URL = "http://minio:9000/tracecat-triage-seed/socbench"
T0 = 1_500_000_000.0
SOURCES = ("malware_1_1", "malware_3_1", "normal-xdsl-linux")
ATTACKS = ("PartOfAHorizontalPortScan", "Attack", "C&C", "DDoS")

type Flow = tuple[str, str, float, int, int, str, str]
"""src_ip, dst_ip, ts_start, dst_port, Label, Attack, source."""


def _corpus_rows() -> list[Flow]:
    rows: list[Flow] = []
    # Scanner: 12 destinations in one 5-minute bucket, then 3 flows in the next.
    for i in range(12):
        rows.append(
            (
                "10.0.0.1",
                f"198.51.100.{i}",
                T0 + i,
                23,
                1,
                "PartOfAHorizontalPortScan",
                "malware_1_1",
            )
        )
    for i in range(3):
        rows.append(
            ("10.0.0.1", "198.51.100.200", T0 + 300 + i, 80, 0, "benign", "malware_1_1")
        )
    # Beaconing pair: mostly C&C with one benign flow.
    for i in range(6):
        label = 0 if i == 0 else 1
        rows.append(
            (
                "10.0.0.2",
                "203.0.113.5",
                T0 + 10 * i,
                443,
                label,
                "C&C" if label else "benign",
                "malware_3_1",
            )
        )
    # Same host, another peer, inside the beacon window: context only.
    rows.append(("10.0.0.2", "203.0.113.9", T0 + 20, 53, 0, "benign", "malware_3_1"))
    # Long benign pair: 7 flows, split when the unit cap is 3.
    for i in range(7):
        rows.append(
            ("10.0.0.3", "192.0.2.7", T0 + i, 443, 0, "benign", "normal-xdsl-linux")
        )
    for index, attack in enumerate(("Attack", "DDoS", "ddos")):
        rows.append(
            ("10.0.1.1", f"192.0.2.{50 + index}", T0 + index, 80, 1, attack, SOURCES[0])
        )
    return rows


def _write_corpus(path: Path, rows: list[Flow]) -> Path:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE t (src_ip VARCHAR, dst_ip VARCHAR, ts_start DOUBLE, "
        "protocol INTEGER, src_port INTEGER, dst_port INTEGER, bytes_in BIGINT, "
        "bytes_out BIGINT, pkts_in BIGINT, pkts_out BIGINT, tcp_flags VARCHAR, "
        'flow_duration_ms BIGINT, sampling_rate INTEGER, "Label" INTEGER, '
        '"Attack" VARCHAR, "source" VARCHAR)'
    )
    con.executemany(
        "INSERT INTO t VALUES (?, ?, ?, 6, 40000, ?, 10, 100, 1, 2, 'S', 5, 1, ?, ?, ?)",
        [list(row) for row in rows],
    )
    target = str(path).replace("'", "''")
    con.execute(f"COPY t TO '{target}' (FORMAT PARQUET)")
    con.close()
    return path


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    return _write_corpus(tmp_path / "corpus.parquet", _corpus_rows())


@pytest.fixture
def units(corpus: Path) -> list[EvalUnit]:
    con = open_corpus(corpus, max_flows_per_unit=3)
    try:
        return derive_units(con)
    finally:
        con.close()


def _unit(units: list[EvalUnit], src_ip: str, scope: str, chunk: int = 0) -> EvalUnit:
    [unit] = [
        unit
        for unit in units
        if (unit.src_ip, unit.scope, unit.chunk) == (src_ip, scope, chunk)
    ]
    return unit


def test_fanout_host_becomes_host_egress_per_window(corpus: Path) -> None:
    con = open_corpus(corpus)
    try:
        units = derive_units(con)
    finally:
        con.close()
    scanner = [unit for unit in units if unit.src_ip == "10.0.0.1"]
    assert [unit.unit_type for unit in scanner] == ["host_egress", "host_egress"]
    assert sorted(unit.flow_count for unit in scanner) == [3, 12]
    # The quiet window is still a host_egress unit: promotion is per host.
    quiet = min(scanner, key=lambda unit: unit.flow_count)
    assert quiet.distinct_destinations == 1
    assert not quiet.malicious


def test_other_hosts_become_pair_timelines(units: list[EvalUnit]) -> None:
    beacon = _unit(units, "10.0.0.2", "203.0.113.5")
    assert beacon.unit_type == "pair_timeline"
    assert beacon.dst_ip == "203.0.113.5"
    # Six flows, capped at three per unit in this fixture.
    assert beacon.flow_count == 3
    assert beacon.bytes_out == 300
    assert beacon.packets_in == 3
    assert _unit(units, "10.0.0.2", "203.0.113.5", 1).flow_count == 3
    assert _unit(units, "10.0.0.2", "203.0.113.9").flow_count == 1


def test_oversized_unit_is_split_in_time_order(units: list[EvalUnit]) -> None:
    chunks = sorted(
        (unit for unit in units if unit.src_ip == "10.0.0.3"),
        key=lambda unit: unit.chunk,
    )
    assert [unit.flow_count for unit in chunks] == [3, 3, 1]
    assert [unit.ts_min for unit in chunks] == [T0, T0 + 3, T0 + 6]
    assert len({unit.unit_id for unit in chunks}) == 3


def test_every_flow_belongs_to_exactly_one_unit(units: list[EvalUnit]) -> None:
    assert sum(unit.flow_count for unit in units) == len(_corpus_rows())
    assert len({unit.unit_id for unit in units}) == len(units)


def test_unit_boundaries_do_not_depend_on_labels(tmp_path: Path) -> None:
    rows = _corpus_rows()
    relabelled = [(*row[:4], 0, "benign", "one-capture") for row in rows]

    def boundaries(path: Path) -> list[tuple[str, str, str, int, int]]:
        con = open_corpus(path, max_flows_per_unit=3)
        try:
            return [
                (u.unit_type, u.src_ip, u.scope, u.chunk, u.flow_count)
                for u in derive_units(con)
            ]
        finally:
            con.close()

    assert boundaries(_write_corpus(tmp_path / "a.parquet", rows)) == boundaries(
        _write_corpus(tmp_path / "b.parquet", relabelled)
    )


def test_ground_truth_is_malicious_when_any_flow_is(units: list[EvalUnit]) -> None:
    beacon = _unit(units, "10.0.0.2", "203.0.113.5", 0)
    assert beacon.malicious_flow_count == 2
    truth = socbench.build_truth(beacon)
    assert truth.label == "malicious"
    assert truth.expected_verdict == CaseVerdict.TRUE_POSITIVE
    assert truth.archetype == "C&C"
    assert truth.netflow is not None
    assert truth.netflow.attack_counts == {"C&C": 2}
    assert truth.netflow.sources == ["malware_3_1"]

    benign = socbench.build_truth(_unit(units, "10.0.0.3", "192.0.2.7"))
    assert benign.label == benign.archetype == "benign"
    assert benign.expected_verdict == CaseVerdict.BENIGN
    assert benign.acceptable_verdicts == [CaseVerdict.BENIGN]


def test_attack_names_are_canonicalized(units: list[EvalUnit]) -> None:
    assert _unit(units, "10.0.1.1", "192.0.2.52").attack_type == "DDoS"


def test_keys_are_opaque_and_stable(units: list[EvalUnit]) -> None:
    unit = _unit(units, "10.0.0.2", "203.0.113.5")
    assert unit.key == _unit(units, "10.0.0.2", "203.0.113.5").key
    assert unit.key.startswith("sb-")
    for hint in ("10.0.0.2", "malware", "pair", "C&C"):
        assert hint not in unit.key


@pytest.fixture
def seeded(corpus: Path, tmp_path: Path) -> Path:
    data_dir = tmp_path / "seed"
    con = open_corpus(corpus, max_flows_per_unit=3)
    try:
        build_dataset(con, data_dir, limit=100, seed=0)
    finally:
        con.close()
    return data_dir


FORBIDDEN_NAMES = ("label", "attack", "source", "_malicious", "_unit_type")
FORBIDDEN_VALUES = (*SOURCES, *ATTACKS, "malware", "benign", "malicious", "ddos")


def test_parquet_has_only_allow_listed_columns(seeded: Path) -> None:
    files = sorted((seeded / TELEMETRY_DIR).rglob("*.parquet"))
    assert len(files) == 2 * len(load_scenarios(seeded))
    con = duckdb.connect()
    for file in files:
        columns = [
            row[0]
            for row in con.execute(
                "DESCRIBE SELECT * FROM read_parquet(?)", [str(file)]
            ).fetchall()
        ]
        assert columns == list(socbench.TABLE_COLUMNS)
        for column in columns:
            assert not any(name in column.lower() for name in FORBIDDEN_NAMES)
        # Neither the footer metadata nor any string value names a label.
        raw = file.read_bytes().lower()
        for value in FORBIDDEN_VALUES:
            assert value.lower().encode() not in raw


def test_case_payloads_carry_no_labels(seeded: Path) -> None:
    truths = load_ground_truth(seeded)
    for scenario in load_scenarios(seeded):
        body = orjson.dumps(build_case_create(scenario, BASE_URL)).decode().lower()
        truth = truths[scenario.key]
        for value in (*FORBIDDEN_VALUES, truth.scenario_id, "label"):
            assert value.lower() not in body
    stored = (seeded / SCENARIOS_FILE).read_bytes().decode().lower()
    for value in FORBIDDEN_VALUES:
        assert value.lower() not in stored


def test_payload_describes_the_unit(seeded: Path) -> None:
    truths = load_ground_truth(seeded)

    def first_beacon_chunk(key: str) -> bool:
        detail = truths[key].netflow
        return detail is not None and detail.capture_start == T0

    [scenario] = [
        s
        for s in load_scenarios(seeded)
        if s.netflow and s.netflow.peer == "203.0.113.5" and first_beacon_chunk(s.key)
    ]
    body = build_case_create(scenario, BASE_URL)
    assert body["summary"] == "Network flow review: 10.0.0.2 to 203.0.113.5"
    payload = body["payload"]
    telemetry = payload["unmapped"]["telemetry"]
    flows_url = f"{BASE_URL}/{scenario.key}/flows.parquet"
    assert telemetry["tables"] == {
        "flows": flows_url,
        "context": f"{BASE_URL}/{scenario.key}/context.parquet",
    }
    assert f"read_parquet('{flows_url}')" in telemetry["example_query"]
    netflow = payload["unmapped"]["netflow"]
    assert netflow["host"] == "10.0.0.2"
    assert netflow["peer"] == "203.0.113.5"
    assert netflow["flow_count"] == 3
    assert netflow["bytes_out"] == 300
    assert payload["end_time"] - payload["start_time"] == 20_000
    assert payload["finding_info"]["uid"] == scenario.key


def test_tables_hold_the_unit_and_its_host_context(seeded: Path) -> None:
    truths = load_ground_truth(seeded)
    [key] = [
        key
        for key, truth in truths.items()
        if truth.netflow
        and truth.netflow.flow_count == 3
        and truth.netflow.capture_start == T0
        and truth.archetype == "C&C"
    ]
    folder = seeded / TELEMETRY_DIR / key
    con = duckdb.connect()
    flows = con.execute(
        "SELECT src_ip, dst_ip, ts_start, flow_id FROM read_parquet(?) ORDER BY 3",
        [str(folder / "flows.parquet")],
    ).fetchall()
    assert [(row[0], row[1]) for row in flows] == [("10.0.0.2", "203.0.113.5")] * 3
    anchor = socbench.WINDOW_ANCHOR.timestamp()
    # Shifted to the anchor, spacing kept, capture time gone.
    assert [row[2] - anchor for row in flows] == [0.0, 10.0, 20.0]
    context = con.execute(
        "SELECT dst_ip, ts_start FROM read_parquet(?)",
        [str(folder / "context.parquet")],
    ).fetchall()
    assert context == [("203.0.113.9", anchor + 20)]
    truth = truths[key].netflow
    assert truth is not None
    assert (truth.context_flow_count, truth.context_malicious_flow_count) == (1, 0)


def test_build_is_reproducible(corpus: Path, seeded: Path, tmp_path: Path) -> None:
    again = tmp_path / "again"
    con = open_corpus(corpus, max_flows_per_unit=3)
    try:
        build_dataset(con, again, limit=100, seed=0)
    finally:
        con.close()
    for name in (SCENARIOS_FILE, GROUND_TRUTH_FILE):
        assert (again / name).read_bytes() == (seeded / name).read_bytes()


def _synthetic_units() -> list[EvalUnit]:
    units: list[EvalUnit] = []
    sizes = {"benign": 200, "PartOfAHorizontalPortScan": 50, "Attack": 20, "C&C": 9}
    sizes["DDoS"] = 2
    for stratum, size in sizes.items():
        for index in range(size):
            malicious = stratum != "benign"
            units.append(
                EvalUnit(
                    unit_type="host_egress" if index % 2 else "pair_timeline",
                    src_ip=f"10.{len(units) // 250}.{len(units) % 250}.1",
                    scope=str(index),
                    chunk=0,
                    flow_count=5,
                    malicious_flow_count=3 if malicious else 0,
                    attack_counts=((stratum, 3),) if malicious else (),
                    sources=(f"capture-{index % 3}",),
                    ts_min=T0,
                    ts_max=T0 + 60,
                    distinct_destinations=1,
                    distinct_destination_ports=1,
                    bytes_in=0,
                    bytes_out=0,
                    packets_in=0,
                    packets_out=0,
                )
            )
    return units


def _strata(units: list[EvalUnit]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for unit in units:
        counts[unit.attack_type] = counts.get(unit.attack_type, 0) + 1
    return counts


def test_sampling_is_deterministic_and_order_independent() -> None:
    units = _synthetic_units()
    first = stratified_sample(units, 40, seed=7)
    assert first == stratified_sample(units, 40, seed=7)
    assert first == stratified_sample(list(reversed(units)), 40, seed=7)
    assert [u.key for u in first] != [
        u.key for u in stratified_sample(units, 40, seed=8)
    ]
    assert len({unit.unit_id for unit in first}) == 40


def test_sampling_balances_strata_and_refills_short_ones() -> None:
    units = _synthetic_units()
    assert _strata(stratified_sample(units, 10, seed=0)) == dict.fromkeys(
        socbench.STRATA, 2
    )
    counts = _strata(stratified_sample(units, 40, seed=0))
    # DDoS has 2 units and C&C 9; the other strata absorb the rest evenly.
    assert counts["DDoS"] == 2
    assert counts["C&C"] == 9
    assert sum(counts.values()) == 40
    assert {counts["benign"], counts["Attack"]} <= {9, 10}
    assert max(counts.values()) - counts["C&C"] <= 1


def test_sample_is_a_prefix_of_a_larger_sample() -> None:
    units = _synthetic_units()
    assert stratified_sample(units, 40, seed=3)[:15] == stratified_sample(
        units, 15, seed=3
    )
    assert stratified_sample(units, 0, seed=3) == []
    assert len(stratified_sample(units, 10_000, seed=3)) == len(units)


def test_sampling_mixes_unit_types_and_captures() -> None:
    sample = stratified_sample(_synthetic_units(), 40, seed=0)
    benign = [unit for unit in sample if unit.attack_type == "benign"]
    assert {unit.unit_type for unit in benign} == {"host_egress", "pair_timeline"}
    assert len({unit.sources for unit in benign}) == 3


def test_local_path_must_match_the_pinned_checksum(
    corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(DatasetError, match="sha256"):
        fetch_corpus(tmp_path, corpus)
    with pytest.raises(DatasetError, match="does not exist"):
        fetch_corpus(tmp_path, tmp_path / "missing.parquet")
    monkeypatch.setattr(socbench, "SOCBENCH_SHA256", socbench._sha256(corpus))
    socbench.verify_checksum(corpus, socbench.SOCBENCH_SHA256)


def test_download_url_is_pinned_to_a_commit() -> None:
    assert len(socbench.SOCBENCH_COMMIT) == 40
    assert f"/{socbench.SOCBENCH_COMMIT}/data/" in socbench.SOCBENCH_URL
    assert len(socbench.SOCBENCH_SHA256) == 64


def _truth(key: str, label: str) -> GroundTruth:
    expected, acceptable = map_verdict(label)
    return GroundTruth(
        key=key,
        scenario_id=key,
        archetype=label,
        label=label,
        expected_verdict=expected,
        acceptable_verdicts=acceptable,
    )


def _result(key: str, posterior_bps: int | None, evidence: bool = True) -> CaseResult:
    return CaseResult(
        key=key,
        case_id=key,
        verdict=verdict_for(
            posterior_bps, malicious_evidence=evidence, benign_evidence=evidence
        )
        if posterior_bps is not None
        else None,
        confidence_bps=5_000,
        posterior_bps=posterior_bps,
        status=TriageStatus.COMPLETED,
        malicious_evidence=evidence,
        benign_evidence=evidence,
    )


POSTERIORS: dict[str, tuple[str, int | None]] = {
    "a": ("benign", 0),
    "b": ("benign", 99),
    "c": ("malicious", 100),
    "d": ("benign", 300),
    "e": ("benign", 500),
    "f": ("malicious", 6_000),
    "g": ("benign", 6_500),
    "h": ("malicious", 9_950),
    "i": ("malicious", 10_000),
    "j": ("malicious", None),
}


@pytest.fixture
def scored() -> tuple[list[GroundTruth], dict[str, CaseResult]]:
    truths = [_truth(key, label) for key, (label, _) in POSTERIORS.items()]
    results = {key: _result(key, bps) for key, (_, bps) in POSTERIORS.items()}
    results["j"] = CaseResult(key="j", case_id="j", status=TriageStatus.FAILED)
    return truths, results


def test_calibration_buckets(
    scored: tuple[list[GroundTruth], dict[str, CaseResult]],
) -> None:
    buckets = {
        (bucket.low_bps, bucket.high_bps): bucket for bucket in calibration(*scored)
    }
    assert sum(bucket.count for bucket in buckets.values()) == 9
    low = buckets[(0, 100)]
    assert (low.count, low.malicious, low.malicious_fraction_bps) == (2, 0, 0)
    assert low.mean_posterior_bps == 50
    # Lower edge is inclusive: 100 bps lands in [100, 500), 500 in [500, 1000).
    mid = buckets[(100, 500)]
    assert (mid.count, mid.malicious, mid.malicious_fraction_bps) == (2, 1, 5_000)
    assert mid.mean_posterior_bps == 200
    assert buckets[(500, 1_000)].count == 1
    half = buckets[(5_000, 7_500)]
    assert (half.count, half.malicious_fraction_bps) == (2, 5_000)
    # The top bucket includes 10000.
    top = buckets[(9_900, 10_000)]
    assert (top.count, top.malicious_fraction_bps) == (2, 10_000)
    empty = buckets[(1_000, 2_500)]
    assert (empty.count, empty.malicious_fraction_bps, empty.mean_posterior_bps) == (
        0,
        None,
        None,
    )
    text = format_calibration(calibration(*scored))
    assert "[99.0%, 100.0%]" in text
    assert "[1.0%, 5.0%)" in text


def test_calibration_skips_untriaged_and_inconclusive() -> None:
    truths = [_truth("a", "benign"), _truth("b", "inconclusive")]
    results = {"b": _result("b", 4_000)}
    assert sum(bucket.count for bucket in calibration(truths, results)) == 0


@pytest.mark.parametrize("posterior_bps", [0, 100, 500, 501, 4_999, 5_000, 9_000])
@pytest.mark.parametrize("malicious_evidence", [True, False])
@pytest.mark.parametrize("benign_evidence", [True, False])
@pytest.mark.parametrize("benign_covered", [True, False])
def test_verdict_at_matches_the_engine(
    posterior_bps: int,
    malicious_evidence: bool,
    benign_evidence: bool,
    benign_covered: bool,
) -> None:
    evidence = {
        "malicious_evidence": malicious_evidence,
        "benign_evidence": benign_evidence,
        "benign_covered": benign_covered,
    }
    assert verdict_at(posterior_bps, BENIGN_THRESHOLD_BPS, **evidence) == verdict_for(
        posterior_bps, **evidence
    )


def test_re_derived_benign_verdict_needs_benign_evidence() -> None:
    """A wider benign threshold cannot call a case with no benign fact benign."""
    truths = [_truth("a", "benign"), _truth("b", "benign")]
    results = {"a": _result("a", 300), "b": _result("b", 300, evidence=False)}
    report = evaluate(truths, results, benign_threshold_bps=500)
    assert [row.verdict for row in report.rows] == [
        CaseVerdict.BENIGN,
        CaseVerdict.UNKNOWN,
    ]
    assert [row.confidence_bps for row in report.rows] == [9_700, None]
    assert (report.benign_cases, report.benign_unknown) == (2, 1)
    assert report.benign_unknown_bps == 5_000


def test_benign_threshold_is_re_derived_from_posteriors(
    scored: tuple[list[GroundTruth], dict[str, CaseResult]],
) -> None:
    truths, results = scored
    stored = evaluate(truths, results)
    at_500 = evaluate(truths, results, benign_threshold_bps=500)
    at_100 = evaluate(truths, results, benign_threshold_bps=100)
    at_engine = evaluate(truths, results, benign_threshold_bps=BENIGN_THRESHOLD_BPS)
    assert [row.correct for row in at_engine.rows] == [
        row.correct for row in stored.rows
    ]
    # a, b, c, d, e are called benign at 500 bps; c is malicious.
    assert (at_500.benign_calls, at_500.benign_misses) == (5, 1)
    assert (at_100.benign_calls, at_100.benign_misses) == (3, 1)
    assert at_500.correct == 6
    assert at_100.correct == 4
    # The malicious threshold does not move, so precision and recall hold.
    assert at_100.precision_bps == at_500.precision_bps == 10_000
    assert at_100.recall_bps == at_500.recall_bps == 4_000
    assert at_100.rows[3].verdict == CaseVerdict.UNKNOWN
    # Confidence follows the re-derived verdict, not the stored value.
    for report, threshold_bps in ((at_500, 500), (at_100, 100)):
        for row in report.rows:
            posterior_bps = row.result.posterior_bps
            assert row.confidence_bps == (
                None
                if posterior_bps is None
                else confidence_for(
                    posterior_bps,
                    verdict_at(
                        posterior_bps,
                        threshold_bps,
                        malicious_evidence=True,
                        benign_evidence=True,
                    ),
                )
            )
            assert (row.confidence_bps is None) == (
                row.verdict not in (CaseVerdict.BENIGN, CaseVerdict.TRUE_POSITIVE)
            )
    assert at_100.rows[3].confidence_bps is None
    assert at_500.rows[3].confidence_bps == 9_700
    assert [row.confidence_bps for row in stored.rows] == [
        row.result.confidence_bps for row in stored.rows
    ]
    text = format_thresholds({500: at_500, 100: at_100})
    assert text.index("100 bps") < text.index("500 bps")
