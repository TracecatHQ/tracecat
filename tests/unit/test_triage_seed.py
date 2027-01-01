"""Scenario-to-case mapping, answer-key isolation and metric maths for the dev seed."""

import json
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import orjson
import pytest

from scripts.triage_seed import lookalike, socbench, telemetry
from scripts.triage_seed.client import (
    ApiSettings,
    SeedEnvironmentError,
    TracecatClient,
    ensure_not_production,
)
from scripts.triage_seed.metrics import (
    CaseResult,
    RunUsage,
    evaluate,
    format_report,
    format_thresholds,
    format_usage,
    ratio_bps,
)
from scripts.triage_seed.scenarios import (
    Entity,
    GroundTruth,
    SeedScenario,
    build_case_create,
    load_ground_truth,
    load_scenarios,
    map_severity,
    map_verdict,
    scenario_key,
    technique_parent,
)
from tracecat.cases.enums import CaseSeverity, CaseVerdict
from tracecat.cases.schemas import CaseCreate
from tracecat.triage.enums import TriageStatus

BASE_URL = "http://minio:9000/tracecat-triage-seed/nano-bench"


@pytest.fixture
def scenario() -> SeedScenario:
    return SeedScenario(
        key=scenario_key("synthetic_scheduled_task"),
        title="Scheduled task created on host-01",
        rule_name="Suspicious Scheduled Task",
        severity=CaseSeverity.HIGH,
        trigger_summary="schtasks.exe created a task running from a temp path.",
        entities=[
            Entity(type="host", value="host-01"),
            Entity(type="user", value="alice"),
            Entity(type="mailbox", value="alice@example.com"),
        ],
        log_sources=["edr"],
        tables=["events", "asset_inventory"],
        alert_time=datetime(2027, 1, 1, tzinfo=UTC),
    )


def _truth(key: str, label: str) -> GroundTruth:
    expected, acceptable = map_verdict(label)
    return GroundTruth(
        key=key,
        scenario_id=f"synthetic_{key}",
        archetype="synthetic",
        label=label,
        expected_verdict=expected,
        acceptable_verdicts=acceptable,
        tactic_id="TA0003",
    )


def _result(
    key: str,
    verdict: CaseVerdict | None,
    confidence_bps: int | None = 9_000,
    status: TriageStatus = TriageStatus.COMPLETED,
) -> CaseResult:
    return CaseResult(
        key=key,
        case_id=f"id-{key}",
        short_id=f"CASE-{key}",
        verdict=verdict,
        confidence_bps=confidence_bps,
        status=status,
    )


@pytest.mark.parametrize(
    ("label", "expected", "acceptable"),
    [
        ("malicious", CaseVerdict.TRUE_POSITIVE, [CaseVerdict.TRUE_POSITIVE]),
        ("true_positive", CaseVerdict.TRUE_POSITIVE, [CaseVerdict.TRUE_POSITIVE]),
        ("Benign", CaseVerdict.BENIGN, [CaseVerdict.BENIGN]),
        (
            "inconclusive",
            CaseVerdict.UNKNOWN,
            [CaseVerdict.SUSPICIOUS, CaseVerdict.UNKNOWN],
        ),
        (
            "needs_investigation",
            CaseVerdict.UNKNOWN,
            [CaseVerdict.SUSPICIOUS, CaseVerdict.UNKNOWN],
        ),
    ],
)
def test_map_verdict(
    label: str, expected: CaseVerdict, acceptable: list[CaseVerdict]
) -> None:
    assert map_verdict(label) == (expected, acceptable)


def test_map_severity_falls_back_to_unknown() -> None:
    assert map_severity(" High ") == CaseSeverity.HIGH
    assert map_severity("sev1") == CaseSeverity.UNKNOWN


def test_technique_parent_drops_sub_technique() -> None:
    assert technique_parent("T1053.005") == "T1053"
    assert technique_parent("T1059") == "T1059"


def test_scenario_key_is_stable_and_opaque() -> None:
    key = scenario_key("benign_admin_script")
    assert key == scenario_key("benign_admin_script")
    assert key.startswith("nb-")
    assert "benign" not in key


def test_build_case_create_is_title_and_alert_payload_only(
    scenario: SeedScenario,
) -> None:
    body = build_case_create(scenario, BASE_URL)
    case = CaseCreate.model_validate(body)

    assert case.summary == scenario.title
    assert case.description == ""
    assert case.severity == CaseSeverity.HIGH
    assert case.verdict is None
    assert set(body) == {
        "summary",
        "description",
        "status",
        "priority",
        "severity",
        "payload",
    }
    payload = body["payload"]
    assert payload["class_uid"] == 2004
    assert payload["severity_id"] == 4
    assert payload["finding_info"]["uid"] == scenario.key
    assert payload["finding_info"]["analytic"]["name"] == scenario.rule_name
    assert [o["type_id"] for o in payload["observables"]] == [1, 4, 99]
    telemetry = payload["unmapped"]["telemetry"]
    assert telemetry["tables"] == {
        "events": f"{BASE_URL}/{scenario.key}/events.parquet",
        "asset_inventory": f"{BASE_URL}/{scenario.key}/asset_inventory.parquet",
    }
    assert f"{BASE_URL}/{scenario.key}/events.parquet" in telemetry["example_query"]


def test_checked_in_cases_do_not_leak_the_answer_key() -> None:
    scenarios = load_scenarios()
    truths = load_ground_truth()
    assert {s.key for s in scenarios} == set(truths)
    assert not set(SeedScenario.model_fields) & {
        "label",
        "expected_verdict",
        "acceptable_verdicts",
        "scenario_id",
        "archetype",
        "technique_ids",
    }
    for seed in scenarios:
        truth = truths[seed.key]
        body = orjson.dumps(build_case_create(seed, BASE_URL)).decode()
        assert truth.scenario_id not in body
        assert truth.archetype not in body
        assert "ground_truth" not in body
        assert '"verdict"' not in body


def test_ratio_bps() -> None:
    assert ratio_bps(1, 3) == 3_333
    assert ratio_bps(2, 2) == 10_000
    assert ratio_bps(0, 0) is None


def test_evaluate_metrics() -> None:
    truths = [
        _truth("tp-hit", "true_positive"),
        _truth("tp-miss", "true_positive"),
        _truth("benign-hit", "benign"),
        _truth("benign-fp", "benign"),
        _truth("unsure-hit", "inconclusive"),
        _truth("tp-untriaged", "true_positive"),
        _truth("tp-unseeded", "true_positive"),
    ]
    results = {
        "tp-hit": _result("tp-hit", CaseVerdict.TRUE_POSITIVE, 9_000),
        "tp-miss": _result("tp-miss", CaseVerdict.SUSPICIOUS, 6_000),
        "benign-hit": _result("benign-hit", CaseVerdict.BENIGN, 8_000),
        "benign-fp": _result("benign-fp", CaseVerdict.TRUE_POSITIVE, 7_000),
        "unsure-hit": _result("unsure-hit", CaseVerdict.SUSPICIOUS, 5_000),
        # A verdict set before triage finished must not count.
        "tp-untriaged": _result(
            "tp-untriaged", CaseVerdict.TRUE_POSITIVE, None, TriageStatus.RUNNING
        ),
    }

    report = evaluate(truths, results)

    assert report.total == 7
    assert report.triaged == 5
    assert report.correct == 3
    assert (report.true_positives, report.false_positives) == (1, 1)
    assert report.false_negatives == 3
    assert report.accuracy_bps == ratio_bps(3, 7)
    assert report.precision_bps == 5_000
    assert report.recall_bps == 2_500
    assert report.mean_confidence_bps == 7_000
    # Four cases are not malicious (one inconclusive); one was called malicious.
    assert report.false_positive_rate_bps == ratio_bps(1, 3)
    # Calling everything a true positive is right for the four malicious cases.
    assert report.always_escalate_accuracy_bps == ratio_bps(4, 7)
    assert (report.benign_cases, report.benign_unknown) == (2, 0)
    assert report.benign_unknown_bps == 0
    # Only a malicious verdict escalates: tp-hit and benign-fp.
    assert (report.malicious_cases, report.escalated) == (4, 2)
    assert (report.escalated_malicious, report.escalated_benign) == (1, 1)
    assert report.escalation_recall_bps == 2_500
    assert report.escalation_precision_bps == 5_000
    assert report.escalated_benign_bps == 5_000
    assert (
        "escalated (true positive): 2  "
        "escalation recall: 1/4 (25.0%)  escalation precision: 50.0%  "
        "benign escalated: 1/2 (50.0%)"
    ) in format_report(report)
    assert [row.correct for row in report.rows] == [
        True,
        False,
        True,
        False,
        True,
        False,
        False,
    ]


def test_evaluate_without_positives_reports_undefined_metrics() -> None:
    report = evaluate(
        [_truth("b", "benign")], {"b": _result("b", CaseVerdict.BENIGN, 8_000)}
    )
    assert report.accuracy_bps == 10_000
    assert report.precision_bps is None
    assert report.recall_bps is None


def test_escalation_view_follows_rederived_verdicts() -> None:
    truths = [_truth("tp", "true_positive"), _truth("b", "benign")]
    results = {
        "tp": replace(_result("tp", CaseVerdict.BENIGN, 6_000), p_malicious_bps=4_000),
        "b": replace(_result("b", CaseVerdict.BENIGN, 9_950), p_malicious_bps=50),
    }

    stored = evaluate(truths, results)
    assert (stored.escalated, stored.escalation_recall_bps) == (0, 0)
    assert stored.escalation_precision_bps is None
    assert stored.escalated_benign_bps == 0

    # A lower cut-off turns the 40% case malicious without re-running triage.
    rederived = evaluate(truths, results, malicious_threshold_bps=2_500)
    assert rederived.recall_bps == 10_000
    assert rederived.escalation_recall_bps == 10_000
    assert rederived.escalation_precision_bps == 10_000
    assert rederived.escalated_benign == 0
    assert rederived.mean_confidence_bps == round((4_000 + 9_950) / 2)
    table = format_thresholds({2_500: rederived})
    assert "escalation recall" in table and "benign escalated" in table

    empty = evaluate([], {})
    assert empty.escalation_recall_bps is None
    assert empty.escalated_benign_bps is None


def test_brier_score_and_benign_cases_left_unknown() -> None:
    truths = [
        _truth("tp", "true_positive"),
        _truth("benign-unknown", "benign"),
        _truth("benign-hit", "benign"),
        _truth("unsure", "inconclusive"),
        _truth("failed", "true_positive"),
    ]
    results = {
        "tp": replace(_result("tp", CaseVerdict.TRUE_POSITIVE), p_malicious_bps=9_000),
        "benign-unknown": replace(
            _result("benign-unknown", CaseVerdict.UNKNOWN, None), p_malicious_bps=100
        ),
        "benign-hit": replace(
            _result("benign-hit", CaseVerdict.BENIGN), p_malicious_bps=0
        ),
        # Neither inconclusive answers nor failed runs enter the Brier score.
        "unsure": replace(
            _result("unsure", CaseVerdict.SUSPICIOUS, None), p_malicious_bps=6_000
        ),
        "failed": replace(
            _result("failed", None, None, TriageStatus.FAILED),
            p_malicious_bps=5_000,
            answer_rejected=True,
            correction_turns=1,
        ),
    }

    report = evaluate(truths, results)

    # ((1 - 0.9)^2 + 0.01^2 + 0^2) / 3
    assert report.brier_bps == round((0.01 + 0.0001) / 3 * 10_000)
    assert (report.benign_cases, report.benign_unknown) == (2, 1)
    assert report.benign_unknown_bps == 5_000
    assert report.false_positive_rate_bps == 0
    assert report.always_escalate_accuracy_bps == ratio_bps(2, 5)
    text = format_report(report)
    assert "always-escalate baseline accuracy: 40.0%" in text
    assert "false-positive rate: 0.0%" in text
    assert "Brier score: 0.0034" in text
    # Brier counts answered cases only, so the report says how many those are.
    assert "invalid answers: 1 (20.0%)  correction turns: 1 (20.0%)" in text
    assert f"coverage: {report.triaged}/5" in text
    assert "benign cases left unknown: 1/2 (50.0%)" in text
    assert evaluate([], {}).brier_bps is None


def test_format_report_lists_every_scenario() -> None:
    truths = [_truth("a", "true_positive"), _truth("b", "benign")]
    report = evaluate(truths, {"a": _result("a", CaseVerdict.TRUE_POSITIVE)})
    text = format_report(report)
    assert "accuracy: 50.0%  precision: 100.0%  recall: 100.0%" in text
    assert "synthetic_a" in text
    assert "synthetic_b" in text
    assert text.splitlines()[-1].endswith("no")


def test_refuses_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACECAT__APP_ENV", "Production")
    with pytest.raises(SeedEnvironmentError):
        ensure_not_production()
    monkeypatch.setenv("TRACECAT__APP_ENV", "development")
    ensure_not_production()


def test_client_finds_seeded_cases_across_pages() -> None:
    pages = {
        None: {
            "items": [
                {
                    "id": "1",
                    "short_id": "CASE-0001",
                    "payload": {"finding_info": {"uid": "nb-a"}},
                },
                {"id": "2", "short_id": "CASE-0002", "payload": None},
            ],
            "next_cursor": "c1",
        },
        "c1": {
            "items": [
                {
                    "id": "3",
                    "short_id": "CASE-0003",
                    "verdict": "benign",
                    "payload": {"finding_info": {"uid": "nb-b"}},
                }
            ],
            "next_cursor": None,
        },
    }
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[request.url.params.get("cursor")])

    settings = ApiSettings(
        api_url="http://test/api",
        workspace_id="ws-1",
        api_key="key",
        email="",
        password="",
    )
    http = httpx.Client(
        base_url=settings.api_url, transport=httpx.MockTransport(handler)
    )
    with TracecatClient(settings, http) as client:
        client.login()
        seeded = client.seeded_cases()

    assert set(seeded) == {"nb-a", "nb-b"}
    assert seeded["nb-b"].verdict == CaseVerdict.BENIGN
    assert all(r.url.params["workspace_id"] == "ws-1" for r in seen)
    assert seen[0].url.params["payload_paths"] == '[["finding_info","uid"]]'
    assert seen[0].headers["Authorization"] == "Bearer key"


def test_client_reads_triage_or_none() -> None:
    case_id = "11111111-1111-4111-8111-111111111111"
    triage = {
        "case_id": case_id,
        "status": "completed",
        "trigger": "case_created",
        "run_count": 1,
        "agent_preset_id": None,
        "agent_session_id": None,
        "answer_session_id": None,
        "triage_verdict": "true_positive",
        "p_malicious_bps": 9000,
        "confidence_bps": 9000,
        "summary": "Confirmed.",
        "auto_closed": False,
        "error": None,
        "started_at": None,
        "completed_at": None,
        "time_to_verdict_seconds": None,
        "hypotheses": [],
        "tool_calls": [],
    }
    responses = {
        "/api/cases/never-queued/triage": httpx.Response(200, content=b"null"),
        "/api/cases/missing/triage": httpx.Response(404, json={"detail": "x"}),
        f"/api/cases/{case_id}/triage": httpx.Response(200, json=triage),
    }
    settings = ApiSettings(
        api_url="http://test/api",
        workspace_id="ws-1",
        api_key="key",
        email="",
        password="",
    )
    http = httpx.Client(
        base_url=settings.api_url,
        transport=httpx.MockTransport(lambda request: responses[request.url.path]),
    )
    with TracecatClient(settings, http) as client:
        assert client.get_triage("never-queued") is None
        assert client.get_triage("missing") is None
        read = client.get_triage(case_id)

    assert read is not None
    assert read.status == TriageStatus.COMPLETED
    assert read.confidence_bps == 9000


def test_client_turns_off_past_case_search() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    settings = ApiSettings(
        api_url="http://test/api",
        workspace_id="ws-1",
        api_key="key",
        email="",
        password="",
    )
    http = httpx.Client(
        base_url=settings.api_url, transport=httpx.MockTransport(handler)
    )
    with TracecatClient(settings, http) as client:
        client.disable_past_case_search()

    [request] = seen
    assert (request.method, request.url.path) == ("PATCH", "/api/case-triage/settings")
    assert json.loads(request.content) == {"search_past_cases": False}
    assert request.url.params["workspace_id"] == "ws-1"


def test_usage_report_averages_what_each_case_has() -> None:
    results = {
        "a": CaseResult(
            key="a",
            status=TriageStatus.COMPLETED,
            usage=RunUsage(
                tool_calls=4,
                cited_tool_calls=2,
                hypotheses=2,
                input_tokens=1000,
                output_tokens=400,
                final_answer_output_tokens=300,
                cost_usd=0.1,
            ),
        ),
        "b": CaseResult(
            key="b",
            status=TriageStatus.COMPLETED,
            usage=RunUsage(tool_calls=6, cited_tool_calls=2, hypotheses=2),
        ),
        "failed": CaseResult(
            key="failed", status=TriageStatus.FAILED, usage=RunUsage(tool_calls=90)
        ),
    }

    report = format_usage(results)

    assert "mean over 2 triaged cases" in report
    assert "tool calls: 5.0 (n=2)" in report
    assert "final answer output tokens: 300.0 (n=1)" in report
    assert "cached input tokens: -" in report
    assert "cost (USD): 0.1000 (n=1)" in report


def test_disable_hypothesis_card_search_patches_triage_settings() -> None:
    seen: list[tuple[str, str, dict[str, object]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"search_hypothesis_cards": False})

    with TracecatClient(
        ApiSettings(
            api_url="http://localhost:8000",
            workspace_id="ws-1",
            api_key="tok",
            email="dev@tracecat.com",
            password="password1234",
        ),
        http=httpx.Client(
            base_url="http://localhost:8000",
            transport=httpx.MockTransport(_handler),
        ),
    ) as client:
        client.disable_hypothesis_card_search()

    assert seen == [
        ("PATCH", "/case-triage/settings", {"search_hypothesis_cards": False})
    ]


def test_lookalike_dataset_is_consistent() -> None:
    from scripts.triage_seed import lookalike
    from scripts.triage_seed.lookalike_cases import all_scenarios

    scenarios = load_scenarios(lookalike.DATA_DIR)
    truths = load_ground_truth(lookalike.DATA_DIR)
    assert {s.key for s in scenarios} == set(truths)
    assert {lookalike.lookalike_key(s.sid) for s in all_scenarios()} == set(truths)
    labels = [truth.label for truth in truths.values()]
    assert labels.count("benign") == 20
    assert labels.count("true_positive") == 7
    for scenario in scenarios:
        # The agent-visible half never names the scenario or its label.
        visible = scenario.model_dump_json()
        assert truths[scenario.key].scenario_id not in visible
        for table in scenario.tables:
            path = lookalike.DATA_DIR / "telemetry" / scenario.key / f"{table}.parquet"
            assert path.is_file()


def test_lookalike_ticket_does_not_decide_label() -> None:
    from scripts.triage_seed import lookalike

    rows = orjson.loads((lookalike.DATA_DIR / "ground_truth.json").read_bytes())
    benign_without = [
        r for r in rows if r["label"] == "benign" and not r["has_change_ticket"]
    ]
    malicious_with = [
        r for r in rows if r["label"] != "benign" and r["has_change_ticket"]
    ]
    assert len(benign_without) >= 8
    assert len(malicious_with) >= 2


def test_bucket_policy_keeps_every_dataset_readable() -> None:
    assert set(telemetry.DATASET_PREFIXES) == {
        telemetry.DEFAULT_PREFIX,
        socbench.PREFIX,
        lookalike.PREFIX,
    }
    policy = orjson.loads(
        telemetry._public_read_policy("bucket", list(telemetry.DATASET_PREFIXES))
    )
    assert policy["Statement"][0]["Resource"] == [
        f"arn:aws:s3:::bucket/{prefix}/*" for prefix in telemetry.DATASET_PREFIXES
    ]
