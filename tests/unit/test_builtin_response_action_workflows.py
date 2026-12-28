from pathlib import Path
from typing import Any

import pytest
import yaml

from tracecat.expressions.common import ExprContext
from tracecat.expressions.eval import eval_templated_object
from tracecat.response_actions.calls import build_call_inputs
from tracecat.response_actions.enums import ResponseActionCallKind

BUILTIN_DIR = Path(__file__).resolve().parents[2] / "content" / "builtin"
AZURE_WAF_WRITE_WORKFLOWS = (
    "tc_azure_waf_add_rate_limit_rule",
    "tc_azure_waf_add_rule_log_mode",
    "tc_azure_waf_block_ip",
    "tc_azure_waf_enforce_rule",
    "tc_azure_waf_remove_rule",
    "tc_azure_waf_return_rule_to_log",
    "tc_azure_waf_unblock_ip",
)


def load_workflow(alias: str) -> dict[str, Any]:
    path = BUILTIN_DIR / "workflows" / f"{alias}.yml"
    workflow = yaml.safe_load(path.read_text())
    assert isinstance(workflow, dict)
    return workflow


def test_fleet_unlock_returns_the_pin_without_creating_a_case_comment() -> None:
    definition = load_workflow("tc_fleetdm_unlock_host")["definition"]

    assert all(
        action["action"] != "core.cases.create_comment"
        for action in definition["actions"]
    )
    assert "unlock_pin" in definition["returns"]


def _check_target_conditions(alias: str, trigger: dict[str, Any]) -> list[bool]:
    definition = load_workflow(alias)["definition"]
    check_target = next(
        action for action in definition["actions"] if action["ref"] == "check_target"
    )
    return [
        eval_templated_object(condition, operand={ExprContext.TRIGGER: trigger})
        for condition in check_target["args"]["conditions"]
    ]


@pytest.mark.parametrize(
    "address",
    [
        "2606:4700::1111",
        "2606:4700::1111".upper(),
        "2606:4700:4700::1111",
        "2606:4700:4700::1111".upper(),
    ],
)
def test_falcon_ipv6_indicators_pass_every_check_target_condition(
    address: str,
) -> None:
    assert all(
        _check_target_conditions(
            "tc_crowdstrike_detect_ip_address",
            {"indicator_type": "ipv6", "indicator_value": address},
        )
    )


@pytest.mark.parametrize(
    "address",
    [
        "::1",
        "0:0:0:0:0:0:0:1",
        "0::1",
        "0:0:0:0:0:0:0:0",
        "::",
        "fe80::1",
        "fd00::1",
        "ff02::1",
        "not-an-ip",
    ],
)
def test_falcon_rejects_private_or_invalid_ipv6_indicators(address: str) -> None:
    assert not all(
        _check_target_conditions(
            "tc_crowdstrike_detect_ip_address",
            {"indicator_type": "ipv6", "indicator_value": address},
        )
    )


@pytest.mark.parametrize(
    ("address", "accepted"),
    [("8.8.8.8", True), ("10.0.0.1", False)],
)
def test_falcon_ipv4_indicator_conditions(address: str, accepted: bool) -> None:
    assert (
        all(
            _check_target_conditions(
                "tc_crowdstrike_detect_ip_address",
                {"indicator_type": "ipv4", "indicator_value": address},
            )
        )
        is accepted
    )


@pytest.mark.parametrize("alias", AZURE_WAF_WRITE_WORKFLOWS)
def test_azure_waf_poll_deadline_is_a_timestamp_and_steps_are_chained(
    alias: str,
) -> None:
    actions = {
        action["ref"]: action
        for action in load_workflow(alias)["definition"]["actions"]
    }
    poll_deadline = actions["poll_deadline"]
    verify_state = actions["verify_state"]
    now = eval_templated_object("${{ FN.to_timestamp(FN.utcnow()) }}")
    deadline = eval_templated_object(poll_deadline["args"]["value"])

    assert isinstance(now, int)
    assert isinstance(deadline, int)
    assert 300 <= deadline - now <= 302
    assert poll_deadline["depends_on"] == ["apply_change"]
    assert verify_state["depends_on"] == ["poll_deadline"]
    assert verify_state["start_delay"] == 5.0


@pytest.mark.parametrize("alias", AZURE_WAF_WRITE_WORKFLOWS)
@pytest.mark.parametrize(
    ("state", "deadline_offset", "expected"),
    [
        ("Creating", 300, False),
        ("Updating", 300, False),
        ("Accepted", 300, False),
        ("Creating", -1, True),
        ("Updating", -1, True),
        ("Accepted", -1, True),
        ("Succeeded", 300, True),
        ("Failed", 300, True),
        (None, 300, True),
    ],
)
def test_azure_waf_polling_stops_after_terminal_state_or_deadline(
    alias: str, state: str | None, deadline_offset: int, expected: bool
) -> None:
    verify_state = next(
        action
        for action in load_workflow(alias)["definition"]["actions"]
        if action["ref"] == "verify_state"
    )
    now = eval_templated_object("${{ FN.to_timestamp(FN.utcnow()) }}")
    properties = {} if state is None else {"provisioningState": state}
    context = {
        ExprContext.ACTIONS: {
            "verify_state": {"result": {"data": {"properties": properties}}},
            "poll_deadline": {"result": now + deadline_offset},
        }
    }

    assert (
        eval_templated_object(
            verify_state["retry_policy"]["retry_until"], operand=context
        )
        is expected
    )


def _azure_waf_status(alias: str, provisioning_state: str) -> str:
    definition = load_workflow(alias)["definition"]
    rule_name = "TracecatExample"
    ip_address = "203.0.113.10"
    match_conditions = [
        {
            "matchVariable": "RequestUri",
            "selector": None,
            "operator": "Contains",
            "negateCondition": False,
            "matchValue": ["/admin"],
            "transforms": [],
        }
    ]
    original_rule = {
        "name": rule_name,
        "priority": 100,
        "enabledState": "Enabled",
        "ruleType": "MatchRule",
        "action": "Block",
        "matchConditions": [
            {
                "matchVariable": "SocketAddr",
                "selector": None,
                "operator": "IPMatch",
                "negateCondition": False,
                "matchValue": [ip_address],
                "transforms": [],
            }
        ],
    }
    trigger = {
        "rule_name": rule_name,
        "priority": 100,
        "match_conditions": match_conditions,
        "rate_limit_threshold": 10,
        "rate_limit_duration_minutes": 1,
        "group_by": "SocketAddr",
        "ip_address": ip_address,
        "original_rule": original_rule,
    }

    if alias == "tc_azure_waf_add_rate_limit_rule":
        before_rules = []
        after_rules = [
            {
                "name": rule_name,
                "priority": 100,
                "enabledState": "Enabled",
                "ruleType": "RateLimitRule",
                "action": "Log",
                "rateLimitThreshold": 10,
                "rateLimitDurationInMinutes": 1,
                "groupBy": [{"variableName": "SocketAddr"}],
                "matchConditions": match_conditions,
            }
        ]
    elif alias == "tc_azure_waf_add_rule_log_mode":
        before_rules = []
        after_rules = [
            {
                "name": rule_name,
                "priority": 100,
                "enabledState": "Enabled",
                "ruleType": "MatchRule",
                "action": "Log",
                "matchConditions": match_conditions,
            }
        ]
    elif alias == "tc_azure_waf_block_ip":
        rule_name = f"TracecatBlockIP{ip_address.replace('.', 'x')}"
        trigger["ip_address"] = ip_address
        after_rules = [
            {
                "name": rule_name,
                "priority": 100,
                "enabledState": "Enabled",
                "ruleType": "MatchRule",
                "action": "Block",
                "matchConditions": [
                    {
                        "matchVariable": "SocketAddr",
                        "selector": None,
                        "operator": "IPMatch",
                        "negateCondition": False,
                        "matchValue": [ip_address],
                        "transforms": [],
                    }
                ],
            }
        ]
        before_rules = []
    elif alias == "tc_azure_waf_enforce_rule":
        before_rules = [{**original_rule, "action": "Log"}]
        after_rules = [original_rule]
    elif alias == "tc_azure_waf_return_rule_to_log":
        before_rules = [original_rule]
        after_rules = [{**original_rule, "action": "Log"}]
    else:
        before_rules = [original_rule]
        after_rules = []

    policy_settings = {"enabledState": "Enabled", "mode": "Prevention"}
    managed_rules = {"managedRuleSets": []}
    before_properties = {
        "customRules": {"rules": before_rules},
        "policySettings": policy_settings,
        "managedRules": managed_rules,
    }
    after_properties = {
        "customRules": {"rules": after_rules},
        "policySettings": policy_settings,
        "managedRules": managed_rules,
        "provisioningState": provisioning_state,
    }
    context = {
        ExprContext.TRIGGER: trigger,
        ExprContext.ACTIONS: {
            "read_before": {"result": {"data": {"properties": before_properties}}},
            "apply_change": {"result": {"data": {}}},
            "verify_state": {"result": {"data": {"properties": after_properties}}},
        },
    }
    return str(eval_templated_object(definition["returns"]["status"], operand=context))


@pytest.mark.parametrize("alias", AZURE_WAF_WRITE_WORKFLOWS)
def test_azure_waf_status_is_unverified_while_policy_is_updating(alias: str) -> None:
    assert _azure_waf_status(alias, "Succeeded") == "verified"
    assert _azure_waf_status(alias, "Updating") == "unverified"


def _vercel_remove_rule_conditions(
    rules: list[dict[str, Any]] | None, original_rule: dict[str, Any]
) -> list[bool]:
    definition = load_workflow("tc_vercel_waf_remove_rule")["definition"]
    check_unchanged = next(
        action for action in definition["actions"] if action["ref"] == "check_unchanged"
    )
    context = {
        ExprContext.ACTIONS: {"read_before": {"result": {"data": {"rules": rules}}}},
        ExprContext.TRIGGER: {"original_rule": original_rule},
    }
    return [
        bool(eval_templated_object(condition, operand=context))
        for condition in check_unchanged["args"]["conditions"]
    ]


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        (None, False),
        ([], True),
        (
            [{"id": "rule-1", "action": {"mitigate": {"action": "log"}}}],
            True,
        ),
        (
            [{"id": "rule-1", "action": {"mitigate": {"action": "deny"}}}],
            False,
        ),
    ],
)
def test_vercel_remove_rule_requires_firewall_read_and_unchanged_rule(
    rules: list[dict[str, Any]] | None, expected: bool
) -> None:
    original_rule = {
        "id": "rule-1",
        "action": {"mitigate": {"action": "log"}},
    }

    assert all(_vercel_remove_rule_conditions(rules, original_rule)) is expected


def test_vercel_revert_uses_result_team_id_when_input_omits_it() -> None:
    path = BUILTIN_DIR / "response_actions" / "tc_vercel_block_ip.yml"
    response_action = yaml.safe_load(path.read_text())
    inputs = {"vercel_project_id": "prj_example"}
    result = {
        "entry": {"id": "entry-1"},
        "vercel_team_id": None,
        "changed": True,
    }

    revert_inputs = build_call_inputs(
        response_action["revert"]["args"],
        call=ResponseActionCallKind.REVERT,
        inputs=inputs,
        result=result,
    )

    assert "vercel_team_id" not in inputs
    assert revert_inputs["vercel_team_id"] is None


def _cloud_armor_block_ip_results(
    rules: list[dict[str, Any]], ip_address: str
) -> tuple[bool, str]:
    definition = load_workflow("tc_gcp_cloud_armor_block_ip")["definition"]
    apply_change = next(
        action for action in definition["actions"] if action["ref"] == "apply_change"
    )
    context = {
        ExprContext.TRIGGER: {"ip_address": ip_address, "priority": 100},
        ExprContext.ACTIONS: {
            "read_before": {"result": {"rules": rules}},
            "apply_change": {"result": None},
        },
    }

    run_if = eval_templated_object(apply_change["run_if"], operand=context)
    status = eval_templated_object(definition["returns"]["status"], operand=context)
    return bool(run_if), str(status)


@pytest.mark.parametrize(
    ("preview", "expected_run_if", "expected_status"),
    [
        (True, True, "refused"),
        (False, False, "already_in_state"),
        (None, False, "already_in_state"),
    ],
)
def test_cloud_armor_ignores_only_preview_deny_rules(
    preview: bool | None, expected_run_if: bool, expected_status: str
) -> None:
    ip_address = "203.0.113.10"
    rule: dict[str, Any] = {
        "action": "deny(403)",
        "priority": 200,
        "match": {"config": {"srcIpRanges": [f"{ip_address}/32"]}},
    }
    if preview is not None:
        rule["preview"] = preview

    run_if, status = _cloud_armor_block_ip_results([rule], ip_address)

    assert run_if is expected_run_if
    assert status == expected_status


def test_cloud_armor_allows_a_rule_when_no_deny_matches_the_address() -> None:
    run_if, status = _cloud_armor_block_ip_results(
        [
            {
                "action": "deny(403)",
                "preview": False,
                "priority": 200,
                "match": {"config": {"srcIpRanges": ["198.51.100.4/32"]}},
            }
        ],
        "203.0.113.10",
    )

    assert run_if
    assert status == "refused"


def test_cloud_armor_preview_rules_with_default_and_enforced_rules() -> None:
    ip_address = "203.0.113.10"
    default_rule = {
        "action": "allow",
        "preview": False,
        "priority": 2147483647,
        "match": {"config": {"srcIpRanges": ["*"]}},
    }
    preview_rule = {
        "action": "deny(403)",
        "preview": True,
        "priority": 200,
        "match": {"config": {"srcIpRanges": [f"{ip_address}/32"]}},
    }

    run_if, status = _cloud_armor_block_ip_results(
        [default_rule, preview_rule], ip_address
    )
    assert run_if
    assert status == "refused"

    enforced_rule = {
        "action": "deny(403)",
        "preview": False,
        "priority": 300,
        "match": {"config": {"srcIpRanges": [f"{ip_address}/32"]}},
    }
    run_if, status = _cloud_armor_block_ip_results(
        [default_rule, preview_rule, enforced_rule], ip_address
    )
    assert not run_if
    assert status == "already_in_state"

    second_preview_rule = {
        "action": "deny(403)",
        "preview": True,
        "priority": 400,
        "match": {"config": {"srcIpRanges": ["198.51.100.4/32"]}},
    }
    run_if, status = _cloud_armor_block_ip_results(
        [default_rule, preview_rule, second_preview_rule], ip_address
    )
    assert run_if
    assert status == "refused"


def _action(definition: dict[str, Any], ref: str) -> dict[str, Any]:
    return next(action for action in definition["actions"] if action["ref"] == ref)


def _upstream(definition: dict[str, Any], ref: str) -> set[str]:
    """Every step that runs before ``ref``, following ``depends_on``."""
    seen: set[str] = set()
    pending = list(_action(definition, ref)["depends_on"])
    while pending:
        current = pending.pop()
        if current not in seen:
            seen.add(current)
            pending.extend(_action(definition, current)["depends_on"])
    return seen


AWS_IAM_ACCOUNT_GUARD = (
    "stop_if_principal_is_in_another_account_fix_the_arn_or_the_connection"
)
AWS_IAM_PRINCIPAL_WORKFLOWS = sorted(
    path.stem
    for pattern in ("tc_aws_iam_role_*.yml", "tc_aws_iam_user_*.yml")
    for path in (BUILTIN_DIR / "workflows").glob(pattern)
    if "TRIGGER.aws_principal_arn" in path.read_text()
)


def test_aws_iam_principal_workflows_are_found() -> None:
    assert len(AWS_IAM_PRINCIPAL_WORKFLOWS) == 29


@pytest.mark.parametrize("alias", AWS_IAM_PRINCIPAL_WORKFLOWS)
def test_aws_iam_workflows_stop_when_the_arn_is_in_another_account(alias: str) -> None:
    """IAM calls take only the role or user name, so the account ID in the ARN
    must equal the connected account before any other step runs."""
    definition = load_workflow(alias)["definition"]
    read_account = _action(definition, "read_connected_aws_account")
    assert read_account["args"]["method_name"] == "get_caller_identity"
    for action in definition["actions"]:
        if action["ref"] in ("read_connected_aws_account", AWS_IAM_ACCOUNT_GUARD):
            continue
        assert AWS_IAM_ACCOUNT_GUARD in _upstream(definition, action["ref"]), (
            f"{alias}: {action['ref']} can run before the account check"
        )

    (condition,) = _action(definition, AWS_IAM_ACCOUNT_GUARD)["args"]["conditions"]
    for arn, connected, expected in [
        ("arn:aws:iam::111111111111:role/app-role", "111111111111", True),
        ("arn:aws:iam::111111111111:role/app-role", "222222222222", False),
        ("arn:aws:iam::111111111111:user/team/alice", "111111111111", True),
        ("arn:aws:iam::111111111111:user/team/alice", "222222222222", False),
        ("arn:aws:sts::111111111111:assumed-role/app-role/s1", "111111111111", True),
        ("arn:aws:sts::111111111111:assumed-role/app-role/s1", "222222222222", False),
        ("arn:aws-us-gov:iam::111111111111:role/app-role", "111111111111", True),
    ]:
        result = eval_templated_object(
            condition,
            operand={
                ExprContext.TRIGGER: {"aws_principal_arn": arn},
                ExprContext.ACTIONS: {
                    "read_connected_aws_account": {"result": {"Account": connected}}
                },
            },
        )
        assert result is expected, f"{alias}: {arn} with account {connected}"


@pytest.mark.parametrize(
    ("versioning", "allowed"),
    [
        ({"Status": "Enabled"}, True),
        ({"Status": "Suspended"}, False),
        ({}, False),
    ],
)
def test_s3_restore_copies_only_on_a_bucket_with_versioning_enabled(
    versioning: dict[str, Any], allowed: bool
) -> None:
    """A copy on a bucket without versioning replaces the current version."""
    definition = load_workflow("tc_aws_s3_restore_overwritten_objects_in_time_window")[
        "definition"
    ]
    guard = "stop_if_bucket_versioning_is_not_enabled"
    assert guard in _upstream(definition, "copy_earlier_version_on_top")
    assert (
        _action(definition, "read_bucket_versioning")["args"]["method_name"]
        == "get_bucket_versioning"
    )
    (condition,) = _action(definition, guard)["args"]["conditions"]
    result = eval_templated_object(
        condition,
        operand={
            ExprContext.ACTIONS: {"read_bucket_versioning": {"result": versioning}}
        },
    )
    assert result is allowed


def test_ec2_isolation_revokes_only_outbound_rules_the_group_has() -> None:
    """EC2 fails a revoke for a rule that is not there, so a group that is
    already empty gets no revoke call."""
    definition = load_workflow("tc_aws_ec2_block_all_network_traffic")["definition"]
    scatter = _action(definition, "for_isolation_group_with_outbound_rules")
    revoke = _action(definition, "remove_outbound_rules_of_isolation_group")
    assert revoke["depends_on"] == ["for_isolation_group_with_outbound_rules"]
    assert "collect_removed_outbound_rules" in _upstream(
        definition, "replace_security_groups_with_isolation_group"
    )

    def streams(egress: list[dict[str, Any]]) -> list[Any]:
        return list(
            eval_templated_object(
                scatter["args"]["collection"],
                operand={
                    ExprContext.ACTIONS: {
                        "read_outbound_rules_of_isolation_group": {
                            "result": {
                                "SecurityGroups": [
                                    {"GroupId": "sg-1", "IpPermissionsEgress": egress}
                                ]
                            }
                        }
                    }
                },
            )
        )

    assert streams([]) == []
    allow_all = [{"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]
    assert streams(allow_all) == [{"GroupId": "sg-1", "IpPermissions": allow_all}]
    assert revoke["args"]["params"] == {
        "GroupId": "${{ ACTIONS.for_isolation_group_with_outbound_rules.result.GroupId }}",
        "IpPermissions": "${{ ACTIONS.for_isolation_group_with_outbound_rules.result.IpPermissions }}",
    }


def test_google_backup_code_action_has_no_check_that_returns_live_codes() -> None:
    """``list_verification_codes`` returns the user's valid backup codes."""
    for path in (BUILTIN_DIR / "response_actions").glob("*.yml"):
        spec = yaml.safe_load(path.read_text())
        check = spec.get("check") or {}
        assert "list_verification_codes" not in str(check), path.name
