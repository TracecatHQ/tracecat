"""Release checks for the built-in content pack.

1. Each workflow's declared ``requires`` matches the connections its actions
   actually use, in both directions.
2. Released identities and table columns survive: compared against
   ``tests/data/content_pack_released.yml``, the last released pack.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from tracecat.common import UNSET
from tracecat.content_pack.dependencies import (
    analyze_content_pack_workflows,
    validate_content_pack_workflow_dependencies,
)
from tracecat.content_pack.manifest import (
    load_manifest,
    load_response_action_spec,
    load_workflow_spec,
)

RELEASED_PATH = Path(__file__).parents[1] / "data" / "content_pack_released.yml"


def test_workflow_requires_match_derived_dependencies() -> None:
    manifest = load_manifest()
    validate_content_pack_workflow_dependencies(manifest)
    reports = analyze_content_pack_workflows(manifest)
    for workflow in manifest.workflows:
        if not workflow.alias.startswith("tc_gcp_cloud_armor_"):
            continue
        expected = (
            ["google_cloud_armor", "google_cloud_logging"]
            if workflow.alias == "tc_gcp_cloud_armor_rule_hits"
            else ["google_cloud_armor"]
        )
        assert workflow.requires == expected
        assert reports[workflow.alias].derived_all == set(expected)


def test_released_identities_and_table_columns_are_kept() -> None:
    released = yaml.safe_load(RELEASED_PATH.read_text(encoding="utf-8"))
    manifest = load_manifest()
    current: dict[str, set[str]] = {
        "categories": {item.id for item in manifest.categories},
        "connections": {item.id for item in manifest.connections},
        "skills": {item.slug for item in manifest.skills},
        "agents": {item.slug for item in manifest.agents},
        "workflows": {item.alias for item in manifest.workflows},
        "response_actions": {str(item.ref) for item in manifest.response_actions},
        "tables": {item.name for item in manifest.tables},
    }
    missing = {
        kind: sorted(set(released.get(kind, set())) - ids)
        for kind, ids in current.items()
        if set(released.get(kind, set())) - ids
    }
    assert not missing, f"Released identities were removed or renamed: {missing}"

    tables = {table.name: table for table in manifest.tables}
    for name, released_columns in released["tables"].items():
        columns = {
            column.name: {
                "name": column.name,
                "type": column.type.value,
                "unique": column.unique,
            }
            for column in tables[name].columns
        }
        for released_column in released_columns:
            assert columns.get(released_column["name"]) == released_column, (
                f"Released column {released_column['name']!r} on table {name!r} "
                "was removed or changed"
            )


def test_response_action_reverts_read_saved_state_from_the_run_result() -> None:
    """A revert that reads RUN.result.undo_state gets it from the target's
    returns, built by a non-case step, and reads only required TRIGGER inputs, so
    the revert of a completed run never misses a path. The action itself takes no
    undo_state input: each run saves only its own entry."""
    manifest = load_manifest()
    by_alias = {wf.alias: load_workflow_spec(wf) for wf in manifest.workflows}
    checked = 0
    for item in manifest.response_actions:
        spec = load_response_action_spec(item)
        if spec.revert is None or spec.workflow_alias is None:
            continue
        args = spec.revert.args or {}
        if not any("RUN.result.undo_state" in str(v) for v in args.values()):
            continue
        target = by_alias[spec.workflow_alias].definition
        expects = target.entrypoint.expects or {}
        assert "undo_state" not in expects, spec.ref
        for value in args.values():
            if not isinstance(value, str) or "${{" not in value:
                continue
            if "RUN.result.undo_state" in value:
                checked += 1
                returns = cast(dict[str, Any], target.returns)
                assert "undo_state" in returns, spec.ref
                saved_by = returns["undo_state"].split("ACTIONS.")[1].split(".")[0]
                step = next(a for a in target.actions if a.ref == saved_by)
                assert step.action == "core.transform.reshape", spec.ref
            elif value.startswith("${{ TRIGGER."):
                name = value.removeprefix("${{ TRIGGER.").removesuffix(" }}")
                if name in ("case_id", "task_id"):
                    # A case task always sends these
                    continue
                field = expects[name]
                assert field.default is UNSET and not field.optional, (
                    f"{spec.ref}: revert reads optional input {name}"
                )
        assert not any(a.action == "core.cases.update_case" for a in target.actions), (
            f"{spec.ref}: writes a case field that a fresh install does not have"
        )
    assert checked > 0


def _undo_state_expr(alias: str) -> tuple[str, str]:
    definition = load_workflow_spec(
        next(wf for wf in load_manifest().workflows if wf.alias == alias)
    ).definition
    step = next(a for a in definition.actions if a.ref.endswith("_for_undo"))
    return step.ref, step.args["value"]


def test_second_run_on_a_changed_target_saves_no_undo_entry() -> None:
    """Run 2 on a user that run 1 already suspended saves nothing, so its revert
    stops at the undo's "nothing saved" check instead of reporting a restore."""
    from tracecat.expressions.eval import eval_templated_object

    _, expr = _undo_state_expr("tc_okta_user_suspend")
    key = "okta_ir_user_suspend:00u1"

    def state(status: str) -> dict[str, Any]:
        operand = {
            "TRIGGER": {"okta_user_id": "00u1"},
            "ACTIONS": {"read_user_status": {"result": {"status": status}}},
        }
        return cast(dict[str, Any], eval_templated_object(expr, operand=operand))

    assert state("ACTIVE")[key]["before"] == {"status": "ACTIVE"}
    assert key not in state("SUSPENDED")


def test_revert_refuses_a_run_that_returned_no_saved_state() -> None:
    from tracecat.exceptions import TracecatValidationError
    from tracecat.response_actions.calls import build_call_inputs
    from tracecat.response_actions.enums import ResponseActionCallKind

    item = next(
        ra
        for ra in load_manifest().response_actions
        if ra.ref == "tc_okta_user_suspend"
    )
    revert = load_response_action_spec(item).revert
    assert revert is not None
    inputs = {"okta_user_id": "00u1", "case_id": "c1"}
    saved = {"okta_ir_user_suspend:00u1": {"before": {"status": "ACTIVE"}}}
    payload = build_call_inputs(
        revert.args,
        call=ResponseActionCallKind.REVERT,
        inputs=inputs,
        result={"undo_state": saved},
    )
    assert payload == {"okta_user_id": "00u1", "undo_state": saved}
    with pytest.raises(TracecatValidationError):
        build_call_inputs(
            revert.args,
            call=ResponseActionCallKind.REVERT,
            inputs=inputs,
            result={"before": "ACTIVE"},
        )


_CHECK_READ_VERBS = ("get", "list", "describe", "read", "resolve", "search")


def test_response_action_checks_are_read_only_lookups_fed_from_trigger() -> None:
    """Each check runs a read-only lookup: a lookup workflow in the manifest, or one
    registry action that reads. Its inputs come from TRIGGER (or RUN.result with a
    TRIGGER fallback), so it works before a run and after one, and it needs no
    connection that the action itself does not need."""
    import re

    from tracecat.content_pack.dependencies import derive_action_connections
    from tracecat.response_actions.calls import build_call_inputs
    from tracecat.response_actions.enums import ResponseActionCallKind

    manifest = load_manifest()
    workflows = {wf.alias: wf for wf in manifest.workflows}
    checked = 0
    for item in manifest.response_actions:
        spec = load_response_action_spec(item)
        if spec.check is None:
            continue
        checked += 1
        assert spec.workflow_alias is not None, spec.ref
        requires = set(workflows[spec.workflow_alias].requires)
        action = load_workflow_spec(workflows[spec.workflow_alias])
        action_expects = action.definition.entrypoint.expects or {}
        args = spec.check.args or {}
        if spec.check.action is not None:
            name = spec.check.action
            errors: list[str] = []
            connections = derive_action_connections(name, manifest, errors=errors)
            assert not errors, f"{spec.ref}: {errors}"
            assert connections <= requires, (
                f"{spec.ref}: check {name!r} needs a connection the action does not"
            )
            if not connections:
                namespace = name.rsplit(".", 1)[0] + "."
                assert any(
                    step.action.startswith(namespace)
                    for step in action.definition.actions
                ), f"{spec.ref}: check {name!r} uses a vendor the action does not"
            method = str(args.get("method_name") or args.get("paginator_name") or "")
            verbs = re.findall(r"'([a-z][a-z0-9]*(?:_[a-z0-9]+)+)'", method) or [method]
            for verb in [name.rsplit(".", 1)[1]] if not method else verbs:
                assert verb.startswith(_CHECK_READ_VERBS) or verb.startswith(
                    "admin_get"
                ), f"{spec.ref}: check {name!r} {verb!r} is not a read"
            text = yaml.safe_dump(args)
            assert "SECRETS." not in text and "ACTIONS." not in text, spec.ref
            for field in re.findall(r"TRIGGER\.([a-z0-9_]+)", text):
                assert field in action_expects or field == "case_id", (
                    f"{spec.ref}: check reads unknown input {field!r}"
                )
            for match in re.finditer(r"RUN\.result\.([a-z0-9_]+)(.{0,4}\|\|)?", text):
                assert match.group(2), (
                    f"{spec.ref}: RUN.result needs a TRIGGER fallback"
                )
            continue
        alias = spec.check.workflow_alias
        assert alias in workflows, f"{spec.ref}: check {alias!r} not in manifest"
        assert "_lookup_" in alias, f"{spec.ref}: check {alias!r} is not a lookup"
        assert set(workflows[alias].requires) <= requires, (
            f"{spec.ref}: check needs a connection that the action does not"
        )
        for value in args.values():
            assert isinstance(value, str) and value.startswith("${{ TRIGGER."), (
                f"{spec.ref}: check arg {value!r} does not read TRIGGER"
            )
        expects = load_workflow_spec(workflows[alias]).definition.entrypoint.expects
        for name, field in (expects or {}).items():
            if field.default is UNSET and not field.optional:
                assert name in args, f"{spec.ref}: check misses input {name!r}"
        inputs = {
            name.removeprefix("${{ TRIGGER.").removesuffix(" }}"): "x"
            for name in args.values()
        }
        assert set(inputs) <= set(action_expects), spec.ref
        for result in (None, {"undo_state": {}}):
            payload = build_call_inputs(
                args, call=ResponseActionCallKind.CHECK, inputs=inputs, result=result
            )
            assert payload == dict.fromkeys(args, "x"), spec.ref
    assert checked > 0
